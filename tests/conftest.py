"""Shared fixtures for the dry-run library."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from jellytape.config import (
    AppConfig,
    CacheConfig,
    DatabaseConfig,
    DriveConfig,
    JellyfinConfig,
    SimulatedTapeConfig,
    TapeConfig,
    WorkerConfig,
    ensure_dirs,
    validate_config,
)
from jellytape.db import init_db, reset_db
from jellytape.jellyfin_client import JellyfinClient
from jellytape.tape_driver import SimulatedTapeDriver
from jellytape.worker import Worker


def make_config(tmp_path: Path, **overrides) -> AppConfig:
    library = tmp_path / "library"
    tv = library / "TV Shows"
    movies = library / "Movies"
    tv.mkdir(parents=True)
    movies.mkdir(parents=True)
    data = tmp_path / "data"
    data.mkdir()
    drive_count = int(overrides.get("drive_count", 1))
    tapes = overrides.get(
        "tapes",
        [
            SimulatedTapeConfig("P00001L8", 1, "primary"),
            SimulatedTapeConfig("M00001L8", 2, "mirror"),
            SimulatedTapeConfig("M00002L8", 3, "mirror"),
        ],
    )
    cfg = AppConfig(
        database=DatabaseConfig(
            path=str(tmp_path / "jellytape.db"),
            url="sqlite:///" + (tmp_path / "jellytape.db").as_posix(),
        ),
        jellyfin=JellyfinConfig(library_paths=[str(tv), str(movies)]),
        tape=TapeConfig(
            dry_run=True,
            redundancy_count=int(overrides.get("redundancy_count", 2)),
            drive_count=drive_count,
            capacity_bytes=int(overrides.get("capacity_bytes", 5_000_000)),
            safety_buffer_bytes=int(overrides.get("safety_buffer_bytes", 1_000)),
            staging_dir=str(tmp_path / "staging"),
            staging_batch_bytes=int(overrides.get("staging_batch_bytes", 5_000_000)),
            simulator_root=str(tmp_path / "sim"),
            drives=[
                DriveConfig("/dev/nst0", str(tmp_path / "mnt0")),
                DriveConfig("/dev/nst1", str(tmp_path / "mnt1")),
            ],
            simulated_tapes=tapes,
        ),
        cache=CacheConfig(
            high_water_mark=float(overrides.get("high_water_mark", 85)),
            disk_path=str(library),
            progress_threshold=50,
        ),
        worker=WorkerConfig(enabled=False),
        data_dir=str(data),
    )
    validate_config(cfg)
    ensure_dirs(cfg)
    return cfg


def write_bytes(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def write_poster(path: Path, color=(0, 0, 180)) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (80, 120), color).save(path, quality=95)
    return path.read_bytes()


class LibraryEnv:
    def __init__(self, tmp_path: Path, **overrides):
        self.tmp_path = tmp_path
        self.cfg = make_config(tmp_path, **overrides)
        self.tv = tmp_path / "library" / "TV Shows"
        self.movies = tmp_path / "library" / "Movies"
        init_db(self.cfg.database.url)
        self.driver = SimulatedTapeDriver(self.cfg)
        self.worker = Worker(self.cfg, self.driver, JellyfinClient(self.cfg.jellyfin))

    def close(self) -> None:
        self.worker.mounts.close()
        reset_db()


@pytest.fixture(autouse=True)
def stub_shared_placeholders(monkeypatch: pytest.MonkeyPatch) -> None:
    """Eviction tests link to a tiny stand-in instead of encoding a five-minute video."""

    def build(target: Path, suffix: str, duration: int = 300) -> None:
        del suffix, duration
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"JELLYTAPE-PLACEHOLDER")

    monkeypatch.setattr("jellytape.placeholders.build_shared_placeholder", build)


@pytest.fixture
def env(tmp_path: Path) -> LibraryEnv:
    library = LibraryEnv(tmp_path)
    try:
        yield library
    finally:
        library.close()
