"""Catalog rules: tape selection, vault, sync, restore choice, mirror planning."""

from __future__ import annotations

import math
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from jellytape.config import AppConfig
from jellytape.errors import FileTooLarge, NoTapeAvailable, TapeNotInserted
from jellytape.manifest import INDEX_NAMES, ManifestEntry, render_checksums, render_manifest
from jellytape.models import (
    CopyRole,
    InventoryStatus,
    FileCategory,
    Job,
    JobStatus,
    JobType,
    MediaInventory,
    MediaTapeLocation,
    MediaType,
    Tape,
    TapeStatus,
)
from jellytape.tape_driver import LibrarySnapshot
from jellytape.util import safe_join, utcnow

logger = logging.getLogger(__name__)

READABLE_STATUSES = (TapeStatus.active, TapeStatus.full)
OFF_LIMITS = (TapeStatus.degraded, TapeStatus.retired, TapeStatus.vaulted_offsite)


def role_for_copy(copy_number: int) -> CopyRole:
    return CopyRole.primary if copy_number == 1 else CopyRole.mirror


def recover_stuck_jobs(session: Session) -> int:
    jobs = session.scalars(select(Job).where(Job.status == JobStatus.processing)).all()
    for job in jobs:
        job.status = JobStatus.pending
        if job.job_type == JobType.restore:
            item = job.inventory
            if item.status == InventoryStatus.restoring:
                item.status = InventoryStatus.queued_restore
    return len(jobs)


def active_copies(item: MediaInventory, copy_number: int | None = None) -> list[MediaTapeLocation]:
    found = []
    for location in item.locations:
        if not location.verified:
            continue
        if copy_number is not None and location.copy_number != copy_number:
            continue
        tape = location.tape
        if tape is None or not tape.in_library:
            continue
        if tape.status not in READABLE_STATUSES:
            continue
        found.append(location)
    return found


def has_active_copy(item: MediaInventory, copy_number: int) -> bool:
    return bool(active_copies(item, copy_number))


def verified_copy_numbers(item: MediaInventory) -> set[int]:
    return {location.copy_number for location in item.locations if location.verified}


def has_in_library_verified_copy(item: MediaInventory) -> bool:
    for location in item.locations:
        if not location.verified or location.tape is None:
            continue
        tape = location.tape
        if tape.in_library and tape.status not in OFF_LIMITS:
            return True
    return False


def mark_online_if_backed_up(item: MediaInventory, redundancy: int) -> None:
    if item.status in (
        InventoryStatus.archived,
        InventoryStatus.queued_restore,
        InventoryStatus.restoring,
    ):
        return
    needed = set(range(1, redundancy + 1))
    if needed <= verified_copy_numbers(item):
        item.status = InventoryStatus.online_backed_up


def select_write_tape(
    session: Session,
    *,
    role: CopyRole,
    file_size: int,
    buffer: int,
    capacity: int,
    preferred_barcode: str | None = None,
    only_barcode: bool = False,
) -> Tape:
    """Pick an in-library active cartridge that can hold the whole file.

    If the current cartridge cannot fit the file, it is marked ``full`` and
    the file starts on the next cartridge. A file larger than one cartridge
    is rejected instead of being spanned.
    """
    if file_size + buffer > capacity:
        raise FileTooLarge(
            f"file of {file_size} bytes plus {buffer} byte buffer exceeds cartridge capacity {capacity}"
        )
    tapes = session.scalars(
        select(Tape).where(
            Tape.copy_role == role,
            Tape.in_library.is_(True),
            Tape.status == TapeStatus.active,
        )
    ).all()

    def sort_key(tape: Tape) -> tuple:
        mounted = tape.last_mounted.timestamp() if tape.last_mounted else 0
        return (
            0 if preferred_barcode and tape.barcode == preferred_barcode else 1,
            0 if tape.last_mounted is not None else 1,
            -mounted,
            tape.barcode,
        )

    ordered = sorted(tapes, key=sort_key)
    if only_barcode:
        match = session.get(Tape, preferred_barcode) if preferred_barcode else None
        if match is None or not match.in_library or match.status != TapeStatus.active:
            raise TapeNotInserted(preferred_barcode or "")
        if match.free_space_bytes < file_size + buffer:
            match.status = TapeStatus.full
            logger.info(
                "marked tape %s full; %s bytes free, file needs %s",
                match.barcode,
                match.free_space_bytes,
                file_size,
            )
            session.commit()
            raise NoTapeAvailable(f"{preferred_barcode} has no room for {file_size} bytes")
        return match
    if not ordered:
        raise NoTapeAvailable(f"no active in-library {role.value} tape")

    current = ordered[0]
    if current.free_space_bytes >= file_size + buffer:
        return current
    current.status = TapeStatus.full
    logger.info(
        "marked tape %s full; %s bytes free, file needs %s",
        current.barcode,
        current.free_space_bytes,
        file_size,
    )
    for tape in ordered[1:]:
        if tape.free_space_bytes >= file_size + buffer:
            return tape
    # Persist the full mark before the caller's transaction rolls back on the error.
    session.commit()
    raise NoTapeAvailable(f"no {role.value} tape has room for {file_size} bytes")


def choose_restore_locations(item: MediaInventory) -> list[MediaTapeLocation]:
    """In-library, non-degraded copies. Primary first, then Mirror."""
    candidates = []
    for location in item.locations:
        if not location.verified or location.tape is None:
            continue
        tape = location.tape
        if not tape.in_library or tape.status in OFF_LIMITS:
            continue
        candidates.append(location)
    candidates.sort(key=lambda location: (location.copy_number, location.id))
    return candidates


def write_tape_indexes(session: Session, mount, barcode: str, *, standalone: bool = False) -> None:
    tape = session.get(Tape, barcode)
    role = tape.copy_role.value if tape is not None else "export"
    rows = session.scalars(
        select(MediaTapeLocation)
        .where(MediaTapeLocation.tape_barcode == barcode)
        .options(selectinload(MediaTapeLocation.inventory))
    ).all()
    entries: list[ManifestEntry] = []
    for location in rows:
        item = location.inventory
        if item is None:
            continue
        entries.append(
            ManifestEntry(
                relative_path=location.ltfs_path,
                size=item.file_size_bytes,
                sha256=item.checksum_sha256 or "",
                media_type=item.media_type.value,
                series_name=item.series_name,
                season_number=item.season_number,
                episode_number=item.episode_number,
                file_category=item.file_category.value,
            )
        )
    text = render_manifest(barcode, role, entries, standalone=standalone)
    sums = render_checksums([(entry.sha256, entry.relative_path) for entry in entries if entry.sha256])
    mount_path = mount
    (mount_path / "TAPE_MANIFEST.txt").write_text(text, encoding="utf-8")
    (mount_path / "SHA256SUMS.txt").write_text(sums, encoding="utf-8")


def write_export_indexes(mount, barcode: str, entries: list[ManifestEntry]) -> None:
    text = render_manifest(barcode, "export", entries, standalone=True)
    sums = render_checksums([(entry.sha256, entry.relative_path) for entry in entries if entry.sha256])
    (mount / "TAPE_MANIFEST.txt").write_text(text, encoding="utf-8")
    (mount / "SHA256SUMS.txt").write_text(sums, encoding="utf-8")


def vault_tapes(session: Session, barcodes: list[str]) -> dict:
    updated = []
    missing = []
    for barcode in barcodes:
        tape = session.get(Tape, barcode)
        if tape is None:
            missing.append(barcode)
            continue
        tape.status = TapeStatus.vaulted_offsite
        tape.in_library = False
        updated.append(barcode)
        logger.info("vaulted tape %s; locations kept as the offline manifest", barcode)
    return {"vaulted": updated, "missing": missing}


def _choose_role(session: Session, forced: str | None, configured: dict[str, str], barcode: str) -> CopyRole:
    if forced in (CopyRole.primary.value, CopyRole.mirror.value):
        return CopyRole(forced)
    if barcode in configured:
        return CopyRole(configured[barcode])
    primaries = session.scalars(
        select(Tape).where(
            Tape.copy_role == CopyRole.primary,
            Tape.in_library.is_(True),
            Tape.status.in_(READABLE_STATUSES),
        )
    ).all()
    mirrors = session.scalars(
        select(Tape).where(
            Tape.copy_role == CopyRole.mirror,
            Tape.in_library.is_(True),
            Tape.status.in_(READABLE_STATUSES),
        )
    ).all()
    # Fewer in-library mirrors than primaries means a vault just opened a hole.
    if len(mirrors) < len(primaries):
        return CopyRole.mirror
    if len(primaries) < len(mirrors):
        return CopyRole.primary
    return CopyRole.primary if len(primaries) <= len(mirrors) else CopyRole.mirror


def apply_sync(
    session: Session,
    snapshot: LibrarySnapshot,
    config: AppConfig,
    forced_role: str | None = None,
) -> dict:
    seen = snapshot.barcodes()
    configured = {tape.barcode: tape.copy_role for tape in config.tape.simulated_tapes}
    created = []
    updated = []
    for barcode in sorted(seen):
        tape = session.get(Tape, barcode)
        if tape is None:
            role = _choose_role(session, forced_role, configured, barcode)
            tape = Tape(
                barcode=barcode,
                copy_role=role,
                status=TapeStatus.active,
                in_library=True,
                free_space_bytes=config.tape.capacity_bytes,
            )
            session.add(tape)
            session.flush()
            created.append({"barcode": barcode, "copy_role": role.value})
        else:
            tape.in_library = True
            # A vaulted barcode stays vaulted until an operator marks it active
            # again. Presence only updates in_library.
            updated.append(barcode)
    absent = []
    for tape in session.scalars(select(Tape)).all():
        if tape.barcode not in seen:
            if tape.in_library:
                absent.append(tape.barcode)
            tape.in_library = False
    return {"created": created, "seen": sorted(seen), "marked_absent": absent}


def _pending_copy_job(session: Session, inventory_id: int, job_type: JobType, copy_number: int) -> Job | None:
    return session.scalars(
        select(Job).where(
            Job.inventory_id == inventory_id,
            Job.job_type == job_type,
            Job.target_copy_number == copy_number,
            Job.status.in_((JobStatus.pending, JobStatus.processing)),
        )
    ).first()


def plan_mirror_rebuilds(session: Session, config: AppConfig) -> dict:
    """Queue Priority-4 jobs for items missing an in-library verified Mirror copy."""
    items = session.scalars(select(MediaInventory).options(selectinload(MediaInventory.locations))).all()
    queued = 0
    skipped = 0
    for item in items:
        if has_active_copy(item, 2):
            continue
        if _pending_copy_job(session, item.id, JobType.archive_write, 2):
            continue
        if _pending_copy_job(session, item.id, JobType.mirror_rebuild, 2):
            continue
        source = None
        if item.status == InventoryStatus.archived:
            primaries = [
                location
                for location in item.locations
                if location.verified
                and location.copy_number == 1
                and location.tape is not None
                and location.tape.in_library
                and location.tape.status not in OFF_LIMITS
            ]
            if not primaries:
                skipped += 1
                continue
            source = primaries[0].tape_barcode
        elif item.status in (InventoryStatus.online_backed_up, InventoryStatus.unbacked):
            source = None
        else:
            skipped += 1
            continue
        session.add(
            Job(
                job_type=JobType.mirror_rebuild,
                inventory_id=item.id,
                source_tape_barcode=source,
                target_copy_number=2,
                priority=4,
                status=JobStatus.pending,
                created_at=item.created_at,
            )
        )
        queued += 1
    return {"queued": queued, "skipped_no_source": skipped}


def enqueue_restore(
    session: Session,
    item: MediaInventory,
    priority: int,
    pin_until: datetime | None,
) -> Job | None:
    existing = session.scalars(
        select(Job).where(
            Job.inventory_id == item.id,
            Job.job_type == JobType.restore,
            Job.status.in_((JobStatus.pending, JobStatus.processing)),
        )
    ).first()
    if pin_until is not None:
        if item.pin_until is None or item.pin_until < pin_until:
            item.pin_until = pin_until
    if existing is not None:
        if priority < existing.priority:
            existing.priority = priority
        return existing
    if item.status == InventoryStatus.restoring:
        return None
    job = Job(
        job_type=JobType.restore,
        inventory_id=item.id,
        priority=priority,
        status=JobStatus.pending,
        created_at=utcnow(),
    )
    session.add(job)
    session.flush()
    if item.status == InventoryStatus.archived:
        item.status = InventoryStatus.queued_restore
    return job


def retry_failed_jobs(session: Session) -> int:
    jobs = session.scalars(select(Job).where(Job.status == JobStatus.failed)).all()
    for job in jobs:
        job.status = JobStatus.pending
        job.detail = None
        job.expected_barcode = None
    return len(jobs)


def cancel_job(session: Session, job_id: int) -> str:
    job = session.get(Job, job_id)
    if job is None:
        raise KeyError(job_id)
    if job.status == JobStatus.processing:
        raise RuntimeError("job is already running")
    if job.status == JobStatus.completed:
        raise RuntimeError("job is already finished")
    job.status = JobStatus.failed
    job.detail = "cancelled"
    item = job.inventory
    if job.job_type == JobType.restore and item.status in (
        InventoryStatus.queued_restore,
        InventoryStatus.restoring,
    ):
        item.status = InventoryStatus.archived
    return "cancelled"


def retry_job(session: Session, job_id: int) -> str:
    job = session.get(Job, job_id)
    if job is None:
        raise KeyError(job_id)
    if job.status != JobStatus.failed:
        raise RuntimeError("only failed jobs can be retried")
    job.status = JobStatus.pending
    job.detail = None
    job.expected_barcode = None
    return "pending"


def release_waiting_jobs(session: Session, barcode: str) -> int:
    jobs = session.scalars(select(Job).where(Job.status == JobStatus.waiting_for_tape)).all()
    released = 0
    for job in jobs:
        if job.expected_barcode in (None, "", barcode):
            job.status = JobStatus.pending
            job.detail = None
            released += 1
    return released


def pin_for(hours: int, now: datetime | None = None) -> datetime:
    return (now or utcnow()) + timedelta(hours=hours)


def load_item(session: Session, inventory_id: int) -> MediaInventory:
    item = session.scalars(
        select(MediaInventory)
        .where(MediaInventory.id == inventory_id)
        .options(
            selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape),
            selectinload(MediaInventory.sidecars),
        )
    ).first()
    if item is None:
        raise KeyError(inventory_id)
    return item


def relative_for(item: MediaInventory, config: AppConfig) -> str:
    from jellytape.util import library_relative

    for location in item.locations:
        if location.ltfs_path:
            return location.ltfs_path
    return library_relative(item.local_path, config.jellyfin.library_paths)


def touch_mounted(session: Session, barcode: str) -> None:
    tape = session.get(Tape, barcode)
    if tape is not None:
        tape.last_mounted = utcnow()


def index_names() -> set[str]:
    return set(INDEX_NAMES)


def destination_for(mount, relative: str):
    return safe_join(mount, relative)


def estimate_tapes(session: Session, config: AppConfig) -> dict:
    """Estimate how many cartridges the catalog needs at the current redundancy.

    Existing free space is used first. New tapes are only the remainder, and
    each tape is assumed to be filled up to the safety buffer.
    """
    buffer = config.tape.safety_buffer_bytes
    capacity = config.tape.capacity_bytes
    usable = max(0, capacity - buffer)
    redundancy = max(1, config.tape.redundancy_count)
    items = session.scalars(
        select(MediaInventory).options(selectinload(MediaInventory.locations))
    ).all()
    library_bytes = 0
    stored_bytes = 0
    remaining_bytes = 0
    too_big = 0
    for item in items:
        size = int(item.file_size_bytes or 0)
        library_bytes += size
        have = min(len(verified_copy_numbers(item)), redundancy)
        stored_bytes += size * have
        remaining_bytes += size * (redundancy - have)
        if size and size + buffer > capacity:
            too_big += 1
    free_bytes = 0
    for tape in session.scalars(select(Tape)).all():
        if tape.in_library and tape.status == TapeStatus.active:
            free_bytes += max(0, int(tape.free_space_bytes) - buffer)
    extra_bytes = max(0, remaining_bytes - free_bytes)
    return {
        "library_bytes": library_bytes,
        "stored_bytes": stored_bytes,
        "remaining_bytes": remaining_bytes,
        "free_bytes": free_bytes,
        "usable_bytes": usable,
        "redundancy": redundancy,
        "extra_tapes": math.ceil(extra_bytes / usable) if usable and extra_bytes else 0,
        "total_tapes": math.ceil((library_bytes * redundancy) / usable) if usable and library_bytes else 0,
        "too_big": too_big,
    }


def pack_tape_layout(
    shows: list[dict],
    movies: list[tuple[str, int]],
    usable: int,
    *,
    balanced: bool = False,
) -> dict:
    """Pack shows onto cartridges, then fill the gaps with movies.

    A show that fits on one cartridge stays on one cartridge. A show that is
    larger spans consecutive cartridges in episode order. Movies are placed
    after the shows, tightest gap first.

    Balanced packing spreads the library so every cartridge keeps spare file
    space. It will not fill a cartridge past 95 percent of ``usable`` unless
    one show is larger than that and has to stay together.
    """
    limit = usable
    preferred = usable
    planned = 0
    if balanced and usable > 1:
        reserve = max(usable // 20, 1)
        preferred = max(1, usable - reserve)
        total = _packable_bytes(shows, movies, usable)
        if total > 0:
            planned = math.ceil(total / preferred)
            limit = min(preferred, math.ceil(total / planned))
        else:
            limit = preferred

    if usable <= 0:
        return {
            "tapes": [],
            "too_big": [],
            "tape_count": 0,
            "usable": usable,
            "balanced": balanced,
            "target": limit,
        }

    tapes: list[dict] = []
    too_big: list[dict] = []

    def open_tape() -> dict:
        tape = {"used": 0, "entries": []}
        tapes.append(tape)
        return tape

    def best_fit(size: int, ceiling: int) -> dict | None:
        chosen = None
        tightest = None
        for tape in tapes:
            free = ceiling - tape["used"]
            if free >= size and (tightest is None or free < tightest):
                chosen = tape
                tightest = free
        return chosen

    def widest_fit(size: int, ceiling: int) -> dict | None:
        chosen = None
        widest = None
        for tape in tapes:
            free = ceiling - tape["used"]
            if free >= size and (widest is None or free > widest):
                chosen = tape
                widest = free
        return chosen

    def place(size: int, *, allow_spare: bool) -> dict:
        tape = best_fit(size, limit)
        if tape is not None:
            return tape
        if not balanced or len(tapes) < planned:
            return open_tape()
        if allow_spare:
            spare = widest_fit(size, preferred)
            if spare is not None:
                return spare
        return open_tape()

    def add(
        tape: dict,
        kind: str,
        name: str,
        size: int,
        detail: str | None = None,
        ids: list[int] | None = None,
    ) -> None:
        tape["used"] += size
        tape["entries"].append(
            {"kind": kind, "name": name, "size": size, "detail": detail, "ids": list(ids or [])}
        )

    fitting = []
    spanning = []
    for show in shows:
        kept = []
        for piece in show["pieces"]:
            label, size, ids = _named_size(piece)
            if size <= 0:
                continue
            if size > usable:
                too_big.append({"name": f"{show['name']} {label}".strip(), "size": size})
            else:
                kept.append((label, size, ids))
        if not kept:
            continue
        total = sum(size for _, size, _ids in kept)
        group = {"name": show["name"], "pieces": kept, "size": total}
        if total > usable:
            spanning.append(group)
        else:
            fitting.append(group)

    for show in sorted(spanning, key=lambda item: item["size"], reverse=True):
        tape = None
        for label, size, ids in show["pieces"]:
            if tape is None or preferred - tape["used"] < size:
                tape = open_tape()
            add(tape, "show", show["name"], size, label, ids)

    for show in sorted(fitting, key=lambda item: item["size"], reverse=True):
        if show["size"] <= limit:
            tape = place(show["size"], allow_spare=False)
        elif show["size"] <= preferred:
            tape = best_fit(show["size"], preferred) or open_tape()
        else:
            tape = best_fit(show["size"], usable) or open_tape()
        for label, size, ids in show["pieces"]:
            add(tape, "show", show["name"], size, label, ids)

    movie_rows = [_named_size(movie) for movie in movies]
    for name, size, ids in sorted(movie_rows, key=lambda item: item[1], reverse=True):
        if size <= 0:
            continue
        if size > usable:
            too_big.append({"name": name, "size": size})
            continue
        tape = place(size, allow_spare=True)
        add(tape, "movie", name, size, ids=ids)

    packed = []
    for index, tape in enumerate(tapes, start=1):
        packed.append({"number": index, "used": tape["used"], "entries": _collapse_tape_entries(tape["entries"])})
    return {
        "tapes": packed,
        "too_big": too_big,
        "tape_count": len(packed),
        "usable": usable,
        "balanced": balanced,
        "target": limit,
    }


def _named_size(item) -> tuple[str, int, list[int]]:
    size = int(item[1])
    ids = [int(value) for value in item[2]] if len(item) > 2 else []
    return str(item[0]), size, ids


def _packable_bytes(shows: list[dict], movies: list[tuple], usable: int) -> int:
    total = 0
    for show in shows:
        for piece in show["pieces"]:
            size = int(piece[1])
            if 0 < size <= usable:
                total += size
    for movie in movies:
        size = int(movie[1])
        if 0 < size <= usable:
            total += size
    return total


def _collapse_tape_entries(entries: list[dict]) -> list[dict]:
    collapsed: list[dict] = []
    for entry in entries:
        previous = collapsed[-1] if collapsed else None
        if (
            previous
            and previous["kind"] == "show"
            and entry["kind"] == "show"
            and previous["name"] == entry["name"]
        ):
            previous["size"] += entry["size"]
            previous["end"] = entry["detail"]
            previous["count"] += 1
            previous["ids"].extend(entry.get("ids") or [])
            continue
        collapsed.append(
            {
                "kind": entry["kind"],
                "name": entry["name"],
                "size": entry["size"],
                "count": 1,
                "start": entry.get("detail"),
                "end": entry.get("detail"),
                "ids": list(entry.get("ids") or []),
            }
        )
    return collapsed


def plan_tape_layout(session: Session, config: AppConfig, *, balanced: bool = False) -> dict:
    """Build a packing map for one copy of the catalog."""
    usable = max(0, config.tape.capacity_bytes - config.tape.safety_buffer_bytes)
    rows = session.execute(
        select(
            MediaInventory.id,
            MediaInventory.parent_media_id,
            MediaInventory.file_category,
            MediaInventory.media_type,
            MediaInventory.series_name,
            MediaInventory.season_number,
            MediaInventory.episode_number,
            MediaInventory.local_path,
            MediaInventory.file_size_bytes,
        )
    ).all()
    sidecar_bytes: dict[int, int] = defaultdict(int)
    sidecar_ids: dict[int, list[int]] = defaultdict(list)
    videos = []
    loose = []
    for row in rows:
        size = int(row.file_size_bytes or 0)
        if row.file_category == FileCategory.sidecar:
            if row.parent_media_id is not None:
                sidecar_bytes[row.parent_media_id] += size
                sidecar_ids[row.parent_media_id].append(row.id)
            elif size > 0:
                loose.append((Path(row.local_path).name, size, [row.id]))
            continue
        videos.append(row)

    shows: dict[str, list[tuple]] = defaultdict(list)
    movies: list[tuple] = list(loose)
    for row in videos:
        ids = [row.id, *sidecar_ids.get(row.id, [])]
        size = int(row.file_size_bytes or 0) + sidecar_bytes.get(row.id, 0)
        if row.media_type == MediaType.episode:
            name = (row.series_name or "").strip() or Path(row.local_path).parent.name or "Untitled show"
            if row.episode_number is not None:
                label = f"S{row.season_number or 0:02d}E{row.episode_number:02d}"
            else:
                label = Path(row.local_path).stem
            shows[name].append((row.season_number or 0, row.episode_number or 0, label, size, ids))
        else:
            title = (row.series_name or "").strip() or Path(row.local_path).stem
            movies.append((title, size, ids))

    show_groups = []
    for name, pieces in shows.items():
        ordered = sorted(pieces, key=lambda item: (item[0], item[1], item[2]))
        show_groups.append({"name": name, "pieces": [(label, size, ids) for _, _, label, size, ids in ordered]})
    plan = pack_tape_layout(show_groups, movies, usable, balanced=balanced)
    plan["buffer"] = config.tape.safety_buffer_bytes
    return plan
