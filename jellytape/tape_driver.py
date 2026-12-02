"""mtx/ltfs driver and an on-disk dry-run library.

The simulator stores each cartridge as a directory. Mounting a drive returns
that directory, so archive code can use the same copy path it would use with
a real LTFS mount. ``parse_mtx_status`` is shared by the real driver and tests.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from jellytape.config import AppConfig, resolved_changer_mode
from jellytape.errors import DriveError, TapeNotInLibrary, TapeNotInserted

logger = logging.getLogger(__name__)


def ltfs_serial(barcode: str) -> str:
    """mkltfs ``-s`` is exactly 6 alphanumeric characters. ``000162L6`` uses ``000162``."""
    serial = "".join(char for char in barcode if char.isalnum())[:6]
    if len(serial) < 6:
        raise DriveError("barcode needs 6 alphanumeric characters for the LTFS serial")
    return serial


@dataclass
class DriveInfo:
    index: int
    barcode: str | None = None
    source_slot: int | None = None


@dataclass
class SlotInfo:
    slot: int
    barcode: str | None = None
    import_export: bool = False


@dataclass
class LibrarySnapshot:
    drives: list[DriveInfo] = field(default_factory=list)
    slots: list[SlotInfo] = field(default_factory=list)

    def barcodes(self) -> set[str]:
        found: set[str] = set()
        for drive in self.drives:
            if drive.barcode:
                found.add(drive.barcode)
        for slot in self.slots:
            if slot.barcode:
                found.add(slot.barcode)
        return found


_DRIVE_RE_PARTS = (
    r"^\s*Data Transfer Element\s+(\d+)\s*:\s*(Full|Empty)"
    r"(?:\s*\(Storage Element\s+(\d+)\s+Loaded\))?"
    r"(?:\s*:\s*VolumeTag\s*=\s*(\S+))?"
)
_SLOT_RE_PARTS = (
    r"^\s*Storage Element\s+(\d+)\s*(IMPORT/EXPORT)?\s*:\s*(Full|Empty)"
    r"(?:\s*:\s*VolumeTag\s*=\s*(\S+))?"
)


def parse_mtx_status(text: str) -> LibrarySnapshot:
    """Parse ``mtx status`` output into drives and slots."""
    import re

    drive_re = re.compile(_DRIVE_RE_PARTS, re.IGNORECASE | re.MULTILINE)
    slot_re = re.compile(_SLOT_RE_PARTS, re.IGNORECASE | re.MULTILINE)
    snapshot = LibrarySnapshot()
    for match in drive_re.finditer(text):
        barcode = match.group(4)
        snapshot.drives.append(
            DriveInfo(
                index=int(match.group(1)),
                barcode=barcode if match.group(2).lower() == "full" else None,
                source_slot=int(match.group(3)) if match.group(3) else None,
            )
        )
    for match in slot_re.finditer(text):
        barcode = match.group(4)
        snapshot.slots.append(
            SlotInfo(
                slot=int(match.group(1)),
                barcode=barcode if match.group(3).lower() == "full" else None,
                import_export=bool(match.group(2)),
            )
        )
    snapshot.drives.sort(key=lambda drive: drive.index)
    snapshot.slots.sort(key=lambda slot: slot.slot)
    return snapshot


def _run(command: list[str], timeout: int) -> str:
    logger.info("exec %s", " ".join(command))
    try:
        completed = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise DriveError(f"command not found: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise DriveError(f"{command[0]} failed ({exc.returncode}): {detail}") from exc
    except subprocess.TimeoutExpired as exc:
        raise DriveError(f"{command[0]} timed out after {timeout}s") from exc
    return completed.stdout


class RealTapeDriver:
    """Talks to a physical changer via mtx and mounts LTFS filesystems."""

    def __init__(self, config: AppConfig):
        self.config = config
        self._lock = threading.RLock()
        self._mounted: dict[int, str] = {}

    def refresh_status(self) -> LibrarySnapshot:
        with self._lock:
            text = _run(
                [self.config.tape.mtx_bin, "-f", self.config.tape.changer_device, "status"],
                timeout=120,
            )
            return parse_mtx_status(text)

    def loaded_barcode(self, drive_index: int) -> str | None:
        with self._lock:
            snapshot = self.refresh_status()
            for drive in snapshot.drives:
                if drive.index == drive_index:
                    return drive.barcode
            return None

    def _drive(self, snapshot: LibrarySnapshot, drive_index: int) -> DriveInfo | None:
        for drive in snapshot.drives:
            if drive.index == drive_index:
                return drive
        return None

    def _slot_for(self, snapshot: LibrarySnapshot, barcode: str) -> SlotInfo | None:
        for slot in snapshot.slots:
            if slot.barcode == barcode and not slot.import_export:
                return slot
        return None

    def load(self, barcode: str, drive_index: int) -> None:
        with self._lock:
            snapshot = self.refresh_status()
            current = self._drive(snapshot, drive_index)
            if current and current.barcode == barcode:
                return
            if current and current.barcode:
                raise DriveError(
                    f"drive {drive_index} already holds {current.barcode}; unload it before loading {barcode}"
                )
            for drive in snapshot.drives:
                if drive.barcode == barcode:
                    raise DriveError(f"{barcode} is already loaded in drive {drive.index}")
            slot = self._slot_for(snapshot, barcode)
            if slot is None:
                ie = [s for s in snapshot.slots if s.barcode == barcode and s.import_export]
                if ie:
                    raise TapeNotInLibrary(
                        f"{barcode} is in an import/export slot; move it to a storage slot before loading"
                    )
                raise TapeNotInLibrary(f"{barcode} is not in the library")
            _run(
                [
                    self.config.tape.mtx_bin,
                    "-f",
                    self.config.tape.changer_device,
                    "load",
                    str(slot.slot),
                    str(drive_index),
                ],
                timeout=300,
            )

    def unload(self, drive_index: int) -> None:
        with self._lock:
            if drive_index in self._mounted:
                self.unmount(drive_index)
            snapshot = self.refresh_status()
            current = self._drive(snapshot, drive_index)
            if current is None or not current.barcode:
                return
            slot = current.source_slot
            if slot is None:
                empty = next((s.slot for s in snapshot.slots if not s.barcode and not s.import_export), None)
                if empty is None:
                    raise DriveError(f"no empty slot to unload drive {drive_index}")
                slot = empty
            _run(
                [
                    self.config.tape.mtx_bin,
                    "-f",
                    self.config.tape.changer_device,
                    "unload",
                    str(slot),
                    str(drive_index),
                ],
                timeout=300,
            )

    def mount(self, drive_index: int) -> Path:
        with self._lock:
            if drive_index < 0 or drive_index >= len(self.config.tape.drives):
                raise DriveError(f"drive {drive_index} is not configured")
            drive = self.config.tape.drives[drive_index]
            mount_point = Path(drive.mount_point)
            mount_point.mkdir(parents=True, exist_ok=True)
            if drive_index not in self._mounted:
                _run(
                    [self.config.tape.ltfs_bin, "-o", f"devname={drive.device}", str(mount_point)],
                    timeout=600,
                )
                barcode = self.loaded_barcode(drive_index) or ""
                self._mounted[drive_index] = barcode
            return mount_point

    def unmount(self, drive_index: int) -> None:
        with self._lock:
            if drive_index >= len(self.config.tape.drives):
                return
            mount_point = self.config.tape.drives[drive_index].mount_point
            if drive_index not in self._mounted:
                return
            try:
                _run([self.config.tape.umount_bin, mount_point], timeout=180)
            except DriveError:
                _run(["fusermount", "-u", mount_point], timeout=180)
            self._mounted.pop(drive_index, None)

    def tape_dir(self, barcode: str) -> Path:
        raise DriveError("tape_dir is only available on the dry-run simulator")


@dataclass
class _SimSlot:
    slot: int
    barcode: str | None = None


@dataclass
class _SimDrive:
    index: int
    barcode: str | None = None
    home_slot: int | None = None
    mounted: bool = False


class SimulatedTapeDriver:
    """In-process library used when ``tape.dry_run`` is true.

    Cartridge bytes live in ``simulator_root/tapes/<barcode>`` whether or not
    the cartridge is mounted, which matches a real tape: unmounting does not
    delete data. ``peak_concurrent_mounts`` records whether two drives were
    mounted at once (dual-drive copies).
    """

    def __init__(self, config: AppConfig):
        self.config = config
        self.root = Path(config.tape.simulator_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.peak_concurrent_mounts = 0
        self._state_path = self.root / "state.json"
        slot_count = max([10, *(tape.slot for tape in config.tape.simulated_tapes), config.tape.drive_count])
        self.slots: list[_SimSlot] = [_SimSlot(slot=i) for i in range(1, slot_count + 1)]
        self.drives: list[_SimDrive] = [_SimDrive(index=i) for i in range(len(config.tape.drives))]
        if self._state_path.exists():
            self._load_state()
        else:
            for tape in config.tape.simulated_tapes:
                self._place_new(tape.barcode, tape.slot)
            self._save_state()

    def _place_new(self, barcode: str, slot: int | None) -> None:
        if any(item.barcode == barcode for item in self.slots) or any(drive.barcode == barcode for drive in self.drives):
            return
        target = None
        if slot is not None:
            target = next((item for item in self.slots if item.slot == slot), None)
            if target is None:
                target = _SimSlot(slot=slot)
                self.slots.append(target)
                self.slots.sort(key=lambda item: item.slot)
        if target is None or target.barcode:
            target = next((item for item in self.slots if item.barcode is None), None)
        if target is None:
            new_slot = (self.slots[-1].slot + 1) if self.slots else 1
            target = _SimSlot(slot=new_slot)
            self.slots.append(target)
        target.barcode = barcode
        (self.root / "tapes" / barcode).mkdir(parents=True, exist_ok=True)

    def _save_state(self) -> None:
        payload = {
            "slots": [{"slot": slot.slot, "barcode": slot.barcode} for slot in self.slots],
            "drives": [
                {
                    "index": drive.index,
                    "barcode": drive.barcode,
                    "home_slot": drive.home_slot,
                    "mounted": drive.mounted,
                }
                for drive in self.drives
            ],
        }
        self._state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _load_state(self) -> None:
        payload = json.loads(self._state_path.read_text(encoding="utf-8"))
        self.slots = [_SimSlot(slot=item["slot"], barcode=item.get("barcode")) for item in payload.get("slots", [])]
        saved = {item["index"]: item for item in payload.get("drives", [])}
        for drive in self.drives:
            item = saved.get(drive.index)
            if not item:
                continue
            drive.barcode = item.get("barcode")
            drive.home_slot = item.get("home_slot")
            drive.mounted = bool(item.get("mounted"))

    def refresh_status(self) -> LibrarySnapshot:
        with self._lock:
            snapshot = LibrarySnapshot()
            for drive in self.drives:
                snapshot.drives.append(
                    DriveInfo(index=drive.index, barcode=drive.barcode, source_slot=drive.home_slot)
                )
            for slot in self.slots:
                snapshot.slots.append(SlotInfo(slot=slot.slot, barcode=slot.barcode))
            return snapshot

    def loaded_barcode(self, drive_index: int) -> str | None:
        with self._lock:
            return self.drives[drive_index].barcode

    def tape_dir(self, barcode: str) -> Path:
        return self.root / "tapes" / barcode

    def insert_tape(self, barcode: str, slot: int | None = None) -> None:
        with self._lock:
            self._place_new(barcode, slot)
            self._save_state()

    def remove_tape(self, barcode: str) -> None:
        """Take a cartridge out of the library. Bytes stay in the tape directory."""
        with self._lock:
            for slot in self.slots:
                if slot.barcode == barcode:
                    slot.barcode = None
            for drive in self.drives:
                if drive.barcode == barcode:
                    drive.barcode = None
                    drive.home_slot = None
                    drive.mounted = False
            self._note_peak()
            self._save_state()

    def _note_peak(self) -> None:
        current = sum(1 for drive in self.drives if drive.mounted)
        self.peak_concurrent_mounts = max(self.peak_concurrent_mounts, current)

    def load(self, barcode: str, drive_index: int) -> None:
        with self._lock:
            drive = self.drives[drive_index]
            if drive.barcode == barcode:
                return
            if drive.barcode:
                raise DriveError(f"drive {drive_index} already holds {drive.barcode}")
            for other in self.drives:
                if other.barcode == barcode:
                    raise DriveError(f"{barcode} is already loaded in drive {other.index}")
            slot = next((item for item in self.slots if item.barcode == barcode), None)
            if slot is None:
                raise TapeNotInLibrary(f"{barcode} is not in the library")
            slot.barcode = None
            drive.barcode = barcode
            drive.home_slot = slot.slot
            self._save_state()

    def unload(self, drive_index: int) -> None:
        with self._lock:
            drive = self.drives[drive_index]
            if drive.mounted:
                drive.mounted = False
            if not drive.barcode:
                self._save_state()
                return
            home = next((slot for slot in self.slots if slot.slot == drive.home_slot), None)
            if home is None or home.barcode:
                home = next((slot for slot in self.slots if slot.barcode is None), None)
            if home is None:
                raise DriveError("no empty slot to unload the simulated drive")
            home.barcode = drive.barcode
            drive.barcode = None
            drive.home_slot = None
            drive.mounted = False
            self._note_peak()
            self._save_state()

    def mount(self, drive_index: int) -> Path:
        with self._lock:
            drive = self.drives[drive_index]
            if not drive.barcode:
                raise DriveError(f"drive {drive_index} is empty")
            path = self.tape_dir(drive.barcode)
            path.mkdir(parents=True, exist_ok=True)
            drive.mounted = True
            self._note_peak()
            self._save_state()
            return path

    def unmount(self, drive_index: int) -> None:
        with self._lock:
            self.drives[drive_index].mounted = False
            self._note_peak()
            self._save_state()


class LibrarySession:
    """Keeps drives loaded and mounted across several files, then releases them."""

    def __init__(self, driver: RealTapeDriver | SimulatedTapeDriver):
        self.driver = driver
        self.mounted: dict[int, str] = {}
        self.paths: dict[int, Path] = {}

    def ensure(self, drive_index: int, barcode: str) -> Path:
        if self.mounted.get(drive_index) == barcode and drive_index in self.paths:
            return self.paths[drive_index]
        for other, loaded in list(self.mounted.items()):
            if loaded == barcode and other != drive_index:
                self.release(other)
        already = self._loaded(drive_index)
        if already == barcode:
            path = self.driver.mount(drive_index)
            self.mounted[drive_index] = barcode
            self.paths[drive_index] = path
            return path
        self.release(drive_index)
        self.driver.load(barcode, drive_index)
        path = self.driver.mount(drive_index)
        self.mounted[drive_index] = barcode
        self.paths[drive_index] = path
        return path

    def release(self, drive_index: int | None = None) -> None:
        indexes = list(self.mounted) if drive_index is None else [drive_index]
        for index in indexes:
            try:
                self.driver.unmount(index)
            except Exception:
                logger.exception("unmount drive %s failed", index)
            try:
                if self.driver.loaded_barcode(index):
                    self.driver.unload(index)
            except Exception:
                logger.exception("unload drive %s failed", index)
            self.mounted.pop(index, None)
            self.paths.pop(index, None)

    def close(self) -> None:
        self.release(None)

    def _loaded(self, drive_index: int) -> str | None:
        try:
            return self.driver.loaded_barcode(drive_index)
        except Exception:
            logger.exception("could not read the cartridge in drive %s", drive_index)
            return None


class StandaloneTapeDriver:
    """One external drive and no robotic changer.

    ``mtx`` is never called. The cartridge in ``drive_device`` is the whole
    library. When the mounted LTFS volume name is not the barcode a job needs,
    ``load`` raises ``TapeNotInserted`` and the worker waits. With no device
    node (Windows, tests), the same rules run against directories under
    ``simulator_root/standalone``.
    """

    def __init__(self, config: AppConfig):
        self.config = config
        self._lock = threading.RLock()
        self.root = Path(config.tape.simulator_root) / "standalone"
        self.root.mkdir(parents=True, exist_ok=True)
        device = (config.tape.drive_device or "").strip()
        if not device and config.tape.drives:
            device = config.tape.drives[0].device
        self.device = device or "/dev/nst0"
        mount = config.tape.drives[0].mount_point if config.tape.drives else "/mnt/ltfs0"
        self.mount_point = Path(mount)
        self.hardware = Path(self.device).exists()
        self._label: str | None = None
        self._mounted = False
        self.alert: str | None = None
        self.expected_barcode: str | None = None

    def _known_label(self) -> str | None:
        """Keep a confirmed barcode when a busy volume cannot be read for a moment."""
        if not self._label:
            return None
        if not self.hardware:
            return self._label if self._mounted else None
        try:
            still_mounted = self.mount_point.is_mount()
        except OSError:
            still_mounted = False
        if self._mounted or still_mounted:
            return self._label
        return None

    def current_label(self) -> str | None:
        with self._lock:
            if self.hardware:
                found = self._barcode_from_mount()
                if found is None and self.expected_barcode and not self._mounted:
                    try:
                        self._mount_hardware()
                        found = self._barcode_from_mount()
                    except DriveError:
                        logger.info("standalone drive has no mounted LTFS volume yet")
                        found = None
                if found:
                    self._label = found
                    self._mounted = True
                    if self.expected_barcode == found:
                        self.alert = None
                else:
                    known = self._known_label()
                    if known is None:
                        self._label = None
            return self._label

    def request_tape(self, barcode: str) -> None:
        with self._lock:
            self.expected_barcode = barcode
            if self._label == barcode:
                self.alert = None
                return
            self.alert = f"Insert tape {barcode}"

    def confirm_inserted(self, barcode: str | None = None) -> str:
        with self._lock:
            if self.hardware:
                probed = self._barcode_from_mount()
                if probed is None:
                    try:
                        self._mount_hardware()
                        probed = self._barcode_from_mount()
                    except DriveError:
                        probed = None
                if probed:
                    if barcode and probed != barcode:
                        raise DriveError(f"mounted volume is {probed}, expected {barcode}")
                    self._label = probed
                    self._mounted = True
                    self.alert = None
                    self.expected_barcode = None
                    return probed
                if not barcode:
                    raise DriveError("LTFS volume label was not detected; enter the barcode to confirm")
            label = (barcode or self.expected_barcode or "").strip()
            if not label:
                raise DriveError("barcode is required")
            (self.root / "tapes" / label).mkdir(parents=True, exist_ok=True)
            self._label = label
            self.alert = None
            self.expected_barcode = None
            return label

    def format_blank(self, barcode: str) -> None:
        barcode = barcode.strip()
        if not barcode:
            raise DriveError("barcode is required")
        serial = ltfs_serial(barcode)
        manifest = f"JellyTape LTFS volume\nBarcode: {barcode}\nRole: blank\n"
        with self._lock:
            if self.hardware:
                self.unmount(0)
                _run(
                    [self.config.tape.mkltfs_bin, "-d", self.device, "-s", serial, "-n", barcode, "-f"],
                    timeout=3600,
                )
                self._label = barcode
                self._mounted = False
                self._mount_hardware()
                (self.mount_point / "TAPE_MANIFEST.txt").write_text(manifest, encoding="utf-8")
            else:
                dest = self.root / "tapes" / barcode
                if dest.exists():
                    shutil.rmtree(dest)
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "TAPE_MANIFEST.txt").write_text(manifest, encoding="utf-8")
            self._label = barcode
            self.alert = None
            self.expected_barcode = None

    def eject(self) -> None:
        with self._lock:
            self.unmount(0)
            if self.hardware:
                self._eject_cartridge()
            self._label = None
            self._mounted = False
            self.alert = None
            self.expected_barcode = None

    def refresh_status(self) -> LibrarySnapshot:
        with self._lock:
            label = self.current_label()
            snapshot = LibrarySnapshot()
            snapshot.drives.append(DriveInfo(index=0, barcode=label))
            if label:
                snapshot.slots.append(SlotInfo(slot=1, barcode=label))
            return snapshot

    def loaded_barcode(self, drive_index: int) -> str | None:
        del drive_index
        with self._lock:
            if self.hardware:
                found = self._barcode_from_mount()
                if found:
                    self._label = found
                    self._mounted = True
                    return found
                return self._known_label()
            return self._label if self._mounted else None

    def load(self, barcode: str, drive_index: int) -> None:
        del drive_index
        with self._lock:
            if self.current_label() == barcode:
                self.alert = None
                self.expected_barcode = None
                return
            self.request_tape(barcode)
            raise TapeNotInserted(barcode)

    def unload(self, drive_index: int) -> None:
        del drive_index
        with self._lock:
            self.unmount(0)
            self._label = None
            self._mounted = False

    def mount(self, drive_index: int) -> Path:
        del drive_index
        with self._lock:
            if not self._label:
                raise DriveError("drive is empty")
            if self.hardware:
                if not self._mounted:
                    self._mount_hardware()
                return self.mount_point
            path = self.root / "tapes" / self._label
            path.mkdir(parents=True, exist_ok=True)
            self._mounted = True
            return path

    def unmount(self, drive_index: int) -> None:
        del drive_index
        with self._lock:
            if self.hardware and (self._mounted or self.mount_point.is_mount()):
                try:
                    _run([self.config.tape.umount_bin, str(self.mount_point)], timeout=180)
                except DriveError:
                    _run(["fusermount", "-u", str(self.mount_point)], timeout=180)
            self._mounted = False

    def _eject_cartridge(self) -> None:
        name = Path(self.device).name
        if name.startswith(("st", "nst")):
            _run(["mt", "-f", self.device, "eject"], timeout=180)
            return
        try:
            _run(["sg_start", "--eject", self.device], timeout=180)
        except DriveError as exc:
            nst = Path("/dev/nst0")
            if name.startswith("sg") and nst.exists():
                _run(["mt", "-f", str(nst), "eject"], timeout=180)
                return
            raise DriveError(f"could not eject {self.device}: {exc}") from exc

    def tape_dir(self, barcode: str) -> Path:
        with self._lock:
            if self.hardware and self._mounted and self._label == barcode:
                return self.mount_point
            return self.root / "tapes" / barcode

    def _mount_hardware(self) -> None:
        self.mount_point.mkdir(parents=True, exist_ok=True)
        command = [self.config.tape.ltfs_bin, "-o", f"devname={self.device}", str(self.mount_point)]
        last: DriveError | None = None
        for attempt in range(6):
            try:
                _run(command, timeout=600)
                self._mounted = True
                return
            except DriveError as exc:
                last = exc
                text = str(exc)
                busy = "(16)" in text or "Device or resource busy" in text or "Cannot open device" in text
                if not busy or attempt == 5:
                    raise
                delay = min(2**attempt, 8)
                logger.info("tape device busy, retrying mount in %ss", delay)
                time.sleep(delay)
        if last is not None:
            raise last

    def _barcode_from_mount(self) -> str | None:
        manifest = self.mount_point / "TAPE_MANIFEST.txt"
        try:
            if not manifest.is_file():
                return None
            text = manifest.read_text(encoding="utf-8", errors="replace")
        except OSError:
            logger.info("tape manifest is busy at %s", manifest)
            return None
        for line in text.splitlines():
            if line.lower().startswith("barcode:"):
                value = line.split(":", 1)[1].strip()
                return value or None
        return None


def build_driver(config: AppConfig) -> RealTapeDriver | SimulatedTapeDriver | StandaloneTapeDriver:
    mode = resolved_changer_mode(config)
    if mode == "dry_run":
        return SimulatedTapeDriver(config)
    if mode == "standalone":
        return StandaloneTapeDriver(config)
    return RealTapeDriver(config)
