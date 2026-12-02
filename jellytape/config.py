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


_ONE_GIB = 1024 * 1024 * 1024
CHANGER_MODES = ("dry_run", "standalone", "library")
RESTORE_SCOPES = ("episode", "season", "series")


@dataclass
class TapeConfig:
    dry_run: bool = True
    changer_mode: str = ""
    changer_device: str = "/dev/sg0"
    drive_device: str = "/dev/nst0"
    mtx_bin: str = "mtx"
    ltfs_bin: str = "ltfs"
    umount_bin: str = "umount"
    mkltfs_bin: str = "mkltfs"
    redundancy_count: int = 2
    drive_count: int = 1
    capacity_bytes: int = 12_000_000_000_000
    safety_buffer_bytes: int = _ONE_GIB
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
    idle_offload_months: int = 0
    restore_scope: str = "season"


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
    ntfy_webhook_url: str = ""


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
            drive_device=str(tape_raw.get("drive_device", "/dev/nst0")),
            mtx_bin=str(tape_raw.get("mtx_bin", "mtx")),
            ltfs_bin=str(tape_raw.get("ltfs_bin", "ltfs")),
            umount_bin=str(tape_raw.get("umount_bin", "umount")),
            mkltfs_bin=str(tape_raw.get("mkltfs_bin", "mkltfs")),
            redundancy_count=int(tape_raw.get("redundancy_count", raw.get("redundancy_count", 2))),
            drive_count=int(tape_raw.get("drive_count", raw.get("drive_count", 1))),
            capacity_bytes=int(tape_raw.get("capacity_bytes", 12_000_000_000_000)),
            safety_buffer_bytes=int(tape_raw.get("safety_buffer_bytes", raw.get("safety_buffer_bytes", _ONE_GIB))),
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
            idle_offload_months=int(cache_raw.get("idle_offload_months", 0)),
            restore_scope=str(cache_raw.get("restore_scope", "season")),
        ),
        worker=WorkerConfig(
            enabled=bool(worker_raw.get("enabled", True)),
            poll_interval_seconds=float(worker_raw.get("poll_interval_seconds", 5)),
            eviction_interval_seconds=float(worker_raw.get("eviction_interval_seconds", 60)),
        ),
        data_dir=data_dir,
        ntfy_webhook_url=str(raw.get("ntfy_webhook_url", "")),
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
    if "ntfy_webhook_url" in raw:
        cfg.ntfy_webhook_url = str(raw["ntfy_webhook_url"] or "")
    explicit_mode = None
    if "changer_mode" in raw:
        explicit_mode = str(raw["changer_mode"])
    elif "changer_mode" in tape_raw:
        explicit_mode = str(tape_raw["changer_mode"])
    _apply_changer_mode(cfg, explicit_mode)

    db_path = Path(cfg.database.path)
    if not db_path.is_absolute():
        db_path = (base / db_path).resolve()
    cfg.database.path = str(db_path)
    cfg.database.url = "sqlite:///" + db_path.as_posix()
    validate_config(cfg)
    return cfg


def resolved_changer_mode(cfg: AppConfig) -> str:
    """``changer_mode`` wins. Older configs that only set ``dry_run`` still load."""
    mode = (cfg.tape.changer_mode or "").strip().lower()
    if mode in CHANGER_MODES:
        return mode
    return "dry_run" if cfg.tape.dry_run else "library"


def _apply_changer_mode(cfg: AppConfig, explicit: str | None) -> None:
    mode = (explicit or "").strip().lower()
    if mode not in CHANGER_MODES:
        mode = "dry_run" if cfg.tape.dry_run else "library"
    cfg.tape.changer_mode = mode
    cfg.tape.dry_run = mode == "dry_run"


def validate_config(cfg: AppConfig) -> None:
    if resolved_changer_mode(cfg) not in CHANGER_MODES:
        raise ValueError("changer_mode must be dry_run, standalone, or library")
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
    if cfg.cache.idle_offload_months < 0:
        raise ValueError("idle_offload_months must be 0 or more")
    if cfg.cache.restore_scope not in RESTORE_SCOPES:
        raise ValueError("restore_scope must be episode, season, or series")


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path).resolve()
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    cfg = config_from_dict(raw, base_dir=config_path.parent)
    cfg.config_path = str(config_path)
    return cfg


def save_config(cfg: AppConfig) -> None:
    """Write the editable knobs back to ``config.yaml``.

    Comments in the file are not preserved. Unknown keys already in the file
    are left in place.
    """
    path = Path(cfg.config_path) if cfg.config_path else Path(cfg.data_dir) / "config.yaml"
    raw: dict = {}
    if path.exists():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = loaded
    mode = resolved_changer_mode(cfg)
    cfg.tape.changer_mode = mode
    cfg.tape.dry_run = mode == "dry_run"
    raw["changer_mode"] = mode
    raw["redundancy_count"] = cfg.tape.redundancy_count
    raw["drive_count"] = cfg.tape.drive_count
    raw["high_water_mark"] = cfg.cache.high_water_mark
    raw["safety_buffer_bytes"] = cfg.tape.safety_buffer_bytes
    raw["ntfy_webhook_url"] = cfg.ntfy_webhook_url
    tape = raw.get("tape")
    if not isinstance(tape, dict):
        tape = {}
        raw["tape"] = tape
    tape["changer_mode"] = mode
    tape["dry_run"] = cfg.tape.dry_run
    tape["drive_device"] = cfg.tape.drive_device
    tape["changer_device"] = cfg.tape.changer_device
    tape["mkltfs_bin"] = cfg.tape.mkltfs_bin
    drives_raw = tape.get("drives")
    if not isinstance(drives_raw, list):
        drives_raw = []
        tape["drives"] = drives_raw
    for index, drive in enumerate(cfg.tape.drives):
        while len(drives_raw) <= index:
            drives_raw.append({})
        entry = drives_raw[index]
        if not isinstance(entry, dict):
            entry = {}
            drives_raw[index] = entry
        entry["device"] = drive.device
        entry["mount_point"] = drive.mount_point
    jellyfin = raw.get("jellyfin")
    if not isinstance(jellyfin, dict):
        jellyfin = {}
        raw["jellyfin"] = jellyfin
    jellyfin["base_url"] = cfg.jellyfin.base_url
    jellyfin["api_key"] = cfg.jellyfin.api_key
    jellyfin["library_paths"] = list(cfg.jellyfin.library_paths)
    cache = raw.get("cache")
    if not isinstance(cache, dict):
        cache = {}
        raw["cache"] = cache
    cache["high_water_mark"] = cfg.cache.high_water_mark
    cache["idle_offload_months"] = cfg.cache.idle_offload_months
    cache["restore_scope"] = cfg.cache.restore_scope
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    cfg.config_path = str(path.resolve())


def ensure_dirs(cfg: AppConfig) -> None:
    Path(cfg.data_dir).mkdir(parents=True, exist_ok=True)
    Path(cfg.tape.staging_dir).mkdir(parents=True, exist_ok=True)
    Path(cfg.database.path).parent.mkdir(parents=True, exist_ok=True)
    if cfg.tape.dry_run or resolved_changer_mode(cfg) == "standalone":
        Path(cfg.tape.simulator_root).mkdir(parents=True, exist_ok=True)
