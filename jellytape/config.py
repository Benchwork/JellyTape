"""YAML configuration for the JellyTape daemon."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8787
    admin_token: str = ""


@dataclass
class DatabaseConfig:
    path: str = "./data/jellytape.db"
    url: str = ""


@dataclass
class PathRewrite:
    source: str
    dest: str


@dataclass
class JellyfinConfig:
    base_url: str = "http://127.0.0.1:8096"
    api_key: str = ""
    webhook_token: str = ""
    library_paths: list[str] = field(default_factory=list)
    path_rewrites: list[PathRewrite] = field(default_factory=list)


@dataclass
class DriveConfig:
    device: str = "/dev/nst0"
    mount_point: str = "/mnt/ltfs0"


@dataclass
class SimulatedTapeConfig:
    barcode: str
    slot: int
    copy_role: str = "primary"


@dataclass
class TapeConfig:
    dry_run: bool = True
    changer_device: str = "/dev/sg0"
    mtx_bin: str = "mtx"
    ltfs_bin: str = "ltfs"
    umount_bin: str = "umount"
    redundancy_count: int = 2
    drive_count: int = 1
    capacity_bytes: int = 12_000_000_000_000
    safety_buffer_bytes: int = 500 * 1024 * 1024
    staging_dir: str = "./data/staging"
    staging_batch_bytes: int = 8 * 1024 * 1024 * 1024
    simulator_root: str = "./data/sim-library"
    drives: list[DriveConfig] = field(default_factory=lambda: [
        DriveConfig("/dev/nst0", "/mnt/ltfs0"),
        DriveConfig("/dev/nst1", "/mnt/ltfs1"),
    ])
    simulated_tapes: list[SimulatedTapeConfig] = field(default_factory=list)


@dataclass
class CacheConfig:
    high_water_mark: float = 85.0
    disk_path: str = "."
    user_restore_pin_hours: int = 48
    lookahead_pin_hours: int = 48
    extend_online_pin_hours: int = 24
    prefetch_pin_hours: int = 24
    progress_threshold: float = 50.0


@dataclass
class WorkerConfig:
    enabled: bool = True
    poll_interval_seconds: float = 5.0
    eviction_interval_seconds: float = 60.0


@dataclass
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    jellyfin: JellyfinConfig = field(default_factory=JellyfinConfig)
    tape: TapeConfig = field(default_factory=TapeConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    worker: WorkerConfig = field(default_factory=WorkerConfig)
    data_dir: str = "./data"
    config_path: str = ""


def _section(raw: dict, name: str) -> dict:
    value = raw.get(name) or {}
    if not isinstance(value, dict):
        raise ValueError(f"config section '{name}' must be a mapping")
    return value


def _resolve(base: Path, value: str) -> str:
    path = Path(value)
    if path.is_absolute():
        return str(path)
    return str((base / path).resolve())


def config_from_dict(raw: dict, base_dir: Path | None = None) -> AppConfig:
    base = (base_dir or Path.cwd()).resolve()
    server_raw = _section(raw, "server")
    db_raw = _section(raw, "database")
    jf_raw = _section(raw, "jellyfin")
    tape_raw = _section(raw, "tape")
    cache_raw = _section(raw, "cache")
    worker_raw = _section(raw, "worker")

    rewrites = []
    for item in jf_raw.get("path_rewrites") or []:
        rewrites.append(PathRewrite(source=str(item["from"]), dest=str(item["to"])))

    drives = []
    for item in tape_raw.get("drives") or []:
        drives.append(DriveConfig(device=item.get("device", "/dev/nst0"), mount_point=item.get("mount_point", "/mnt/ltfs0")))
    if not drives:
        drives = [DriveConfig(), DriveConfig(device="/dev/nst1", mount_point="/mnt/ltfs1")]

    simulated = []
    for item in tape_raw.get("simulated_tapes") or []:
        simulated.append(
            SimulatedTapeConfig(
                barcode=str(item["barcode"]),
                slot=int(item["slot"]),
                copy_role=str(item.get("copy_role", "primary")),
            )
        )

    data_dir = _resolve(base, str(raw.get("data_dir", "./data")))
    cfg = AppConfig(
        server=ServerConfig(
            host=str(server_raw.get("host", "127.0.0.1")),
            port=int(server_raw.get("port", 8787)),
            admin_token=str(server_raw.get("admin_token", "")),
        ),
        database=DatabaseConfig(path=str(db_raw.get("path", "./data/jellytape.db"))),
        jellyfin=JellyfinConfig(
            base_url=str(jf_raw.get("base_url", "http://127.0.0.1:8096")).rstrip("/"),
            api_key=str(jf_raw.get("api_key", "")),
            webhook_token=str(jf_raw.get("webhook_token", "")),
            library_paths=[_resolve(base, str(path)) for path in (jf_raw.get("library_paths") or [])],
            path_rewrites=rewrites,
        ),
        tape=TapeConfig(
            dry_run=bool(tape_raw.get("dry_run", True)),
            changer_device=str(tape_raw.get("changer_device", "/dev/sg0")),
            mtx_bin=str(tape_raw.get("mtx_bin", "mtx")),
            ltfs_bin=str(tape_raw.get("ltfs_bin", "ltfs")),
            umount_bin=str(tape_raw.get("umount_bin", "umount")),
            redundancy_count=int(tape_raw.get("redundancy_count", raw.get("redundancy_count", 2))),
            drive_count=int(tape_raw.get("drive_count", raw.get("drive_count", 1))),
            capacity_bytes=int(tape_raw.get("capacity_bytes", 12_000_000_000_000)),
            safety_buffer_bytes=int(tape_raw.get("safety_buffer_bytes", raw.get("safety_buffer_bytes", 500 * 1024 * 1024))),
            staging_dir=_resolve(base, str(raw.get("staging_dir", tape_raw.get("staging_dir", "./data/staging")))),
            staging_batch_bytes=int(tape_raw.get("staging_batch_bytes", 8 * 1024 * 1024 * 1024)),
            simulator_root=_resolve(base, str(tape_raw.get("simulator_root", "./data/sim-library"))),
            drives=drives,
            simulated_tapes=simulated,
        ),
        cache=CacheConfig(
            high_water_mark=float(raw.get("high_water_mark", cache_raw.get("high_water_mark", 85))),
            disk_path=_resolve(base, str(cache_raw.get("disk_path", "."))),
            user_restore_pin_hours=int(cache_raw.get("user_restore_pin_hours", 48)),
            lookahead_pin_hours=int(cache_raw.get("lookahead_pin_hours", 48)),
            extend_online_pin_hours=int(cache_raw.get("extend_online_pin_hours", 24)),
            prefetch_pin_hours=int(cache_raw.get("prefetch_pin_hours", 24)),
            progress_threshold=float(cache_raw.get("progress_threshold", 50)),
        ),
        worker=WorkerConfig(
            enabled=bool(worker_raw.get("enabled", True)),
            poll_interval_seconds=float(worker_raw.get("poll_interval_seconds", 5)),
            eviction_interval_seconds=float(worker_raw.get("eviction_interval_seconds", 60)),
        ),
        data_dir=data_dir,
    )

    # Top-level keys from the project brief override the nested copies.
    if "redundancy_count" in raw:
        cfg.tape.redundancy_count = int(raw["redundancy_count"])
    if "drive_count" in raw:
        cfg.tape.drive_count = int(raw["drive_count"])
    if "high_water_mark" in raw:
        cfg.cache.high_water_mark = float(raw["high_water_mark"])
    if "staging_dir" in raw:
        cfg.tape.staging_dir = _resolve(base, str(raw["staging_dir"]))
    if "safety_buffer_bytes" in raw:
        cfg.tape.safety_buffer_bytes = int(raw["safety_buffer_bytes"])

    db_path = Path(cfg.database.path)
    if not db_path.is_absolute():
        db_path = (base / db_path).resolve()
    cfg.database.path = str(db_path)
    cfg.database.url = "sqlite:///" + db_path.as_posix()
    validate_config(cfg)
    return cfg


def validate_config(cfg: AppConfig) -> None:
    if cfg.tape.drive_count not in (1, 2):
        raise ValueError("drive_count must be 1 or 2")
    if cfg.tape.redundancy_count < 1:
        raise ValueError("redundancy_count must be >= 1")
    if cfg.tape.drive_count > len(cfg.tape.drives):
        raise ValueError(
            f"drive_count is {cfg.tape.drive_count} but only {len(cfg.tape.drives)} drive(s) are configured"
        )
    if cfg.tape.capacity_bytes <= cfg.tape.safety_buffer_bytes:
        raise ValueError("capacity_bytes must be larger than safety_buffer_bytes")
    if not 0 < cfg.cache.high_water_mark <= 100:
        raise ValueError("high_water_mark must be between 0 and 100")


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path).resolve()
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    cfg = config_from_dict(raw, base_dir=config_path.parent)
    cfg.config_path = str(config_path)
    return cfg


def ensure_dirs(cfg: AppConfig) -> None:
    Path(cfg.data_dir).mkdir(parents=True, exist_ok=True)
    Path(cfg.tape.staging_dir).mkdir(parents=True, exist_ok=True)
    Path(cfg.database.path).parent.mkdir(parents=True, exist_ok=True)
    if cfg.tape.dry_run:
        Path(cfg.tape.simulator_root).mkdir(parents=True, exist_ok=True)
