"""Scan Jellyfin library folders, link sidecars, and queue oldest-first writes."""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from jellytape.config import AppConfig
from jellytape.jellyfin_client import JellyfinClient
from jellytape.models import (
    FileCategory,
    InventoryStatus,
    Job,
    JobStatus,
    JobType,
    MediaInventory,
    MediaType,
)
from jellytape.placeholders import is_ignored_library_file
from jellytape.util import file_created_at, parse_datetime, utcnow

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".ts"}
SIDECAR_EXTENSIONS = {".srt", ".ass", ".vtt", ".nfo", ".jpg", ".png", ".jpeg"}
GENERIC_ART = {
    "poster",
    "folder",
    "cover",
    "fanart",
    "banner",
    "landscape",
    "backdrop",
    "thumb",
    "season",
    "tvshow",
    "show",
}

_SEASON_EP = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,3})")
_X_EP = re.compile(r"(?:^|[^0-9])(\d{1,2})x(\d{2,3})(?:[^0-9]|$)")
_SEASON_DIR = re.compile(r"[Ss]eason\s*(\d{1,2})")
_YEAR = re.compile(r"\(\d{4}\)")


@dataclass
class _Group:
    video: MediaInventory
    sidecars: list[MediaInventory] = field(default_factory=list)

    @property
    def sort_key(self) -> tuple:
        return (self.video.created_at, self.video.local_path)


def scan_files(library_roots: list[str], problems: list[str] | None = None) -> list[Path]:
    found: list[Path] = []
    for root_text in library_roots:
        root = Path(root_text)
        if not root.exists():
            message = f"{root} does not exist"
            logger.warning("library path does not exist: %s", root)
            if problems is not None:
                problems.append(message)
            continue

        def remember(exc: OSError, folder: Path = root) -> None:
            message = f"{exc.filename or folder} could not be read: {exc.strerror or exc}"
            logger.warning("library scan skipped %s", message)
            if problems is not None:
                problems.append(message)

        try:
            for dirpath, dirnames, filenames in os.walk(root, onerror=remember):
                dirnames[:] = [name for name in dirnames if not name.startswith(".")]
                for filename in filenames:
                    path = Path(dirpath) / filename
                    if is_ignored_library_file(path):
                        continue
                    if path.suffix.lower() in VIDEO_EXTENSIONS or path.suffix.lower() in SIDECAR_EXTENSIONS:
                        found.append(path)
        except OSError as exc:
            remember(exc)
    return found


def _stem_match(video: Path, sidecar: Path) -> bool:
    video_stem = video.stem.lower()
    sidecar_stem = sidecar.stem.lower()
    if sidecar_stem == video_stem:
        return True
    return any(sidecar_stem.startswith(video_stem + sep) for sep in (".", "-", "_", " "))


def _guess(path: Path) -> tuple[MediaType, str | None, int | None, int | None]:
    season = None
    episode = None
    match = _SEASON_EP.search(path.stem) or _X_EP.search(path.stem)
    if match:
        season = int(match.group(1))
        episode = int(match.group(2))
    season_dir = _SEASON_DIR.search(path.parent.name)
    if season_dir and season is None:
        season = int(season_dir.group(1))
    if season is not None or episode is not None:
        series = path.parent.parent.name if season_dir else path.parent.name
        return MediaType.episode, series, season, episode
    if _YEAR.search(path.stem) or _YEAR.search(path.parent.name):
        return MediaType.movie, None, None, None
    return MediaType.other, None, None, None


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _jellyfin_index(items: list[dict], client: JellyfinClient | None) -> dict[str, dict]:
    indexed: dict[str, dict] = {}
    for item in items:
        raw_path = item.get("Path") or ""
        if client is not None:
            raw_path = client.rewrite_path(raw_path)
        if raw_path:
            indexed[_norm(raw_path)] = item
    return indexed


def _apply_jellyfin(row: MediaInventory, item: dict | None) -> None:
    if not item:
        return
    row.jellyfin_item_id = item.get("Id") or row.jellyfin_item_id
    kind = (item.get("Type") or "").lower()
    if kind == "movie":
        row.media_type = MediaType.movie
    elif kind == "episode":
        row.media_type = MediaType.episode
    if item.get("SeriesName"):
        row.series_name = item.get("SeriesName")
    if item.get("ParentIndexNumber") is not None:
        row.season_number = int(item["ParentIndexNumber"])
    if item.get("IndexNumber") is not None:
        row.episode_number = int(item["IndexNumber"])
    created = parse_datetime(item.get("DateCreated"))
    if created is not None:
        row.created_at = created
    user = item.get("UserData") or {}
    played = parse_datetime(user.get("LastPlayedDate"))
    if played is not None:
        row.last_accessed = played


def _has_pending_archive(session: Session, inventory_id: int, copy_number: int) -> bool:
    job = session.scalars(
        select(Job).where(
            Job.inventory_id == inventory_id,
            Job.job_type == JobType.archive_write,
            Job.target_copy_number == copy_number,
            Job.status.in_((JobStatus.pending, JobStatus.processing)),
        )
    ).first()
    return job is not None


def _has_verified_copy(session: Session, inventory_id: int, copy_number: int) -> bool:
    from jellytape.models import MediaTapeLocation

    row = session.scalars(
        select(MediaTapeLocation).where(
            MediaTapeLocation.inventory_id == inventory_id,
            MediaTapeLocation.copy_number == copy_number,
            MediaTapeLocation.verified.is_(True),
        )
    ).first()
    return row is not None


def ingest_library(
    session: Session,
    config: AppConfig,
    jellyfin_items: list[dict] | None = None,
    client: JellyfinClient | None = None,
    paths: list[Path] | None = None,
    problems: list[str] | None = None,
) -> dict:
    """Scan library folders and queue Primary then Mirror writes, oldest title first.

    ``paths`` lets the caller walk the disks before opening the database, so a
    large library does not hold the database lock during the walk.
    """
    noted = list(problems or [])
    if paths is None:
        paths = scan_files(config.jellyfin.library_paths, noted)
    if jellyfin_items is None and client is not None and client.enabled:
        try:
            jellyfin_items = client.list_media()
        except Exception:
            logger.exception("jellyfin library query failed; continuing with filesystem dates")
            jellyfin_items = []
    jellyfin_items = jellyfin_items or []
    by_path = _jellyfin_index(jellyfin_items, client)

    videos = [path for path in paths if path.suffix.lower() in VIDEO_EXTENSIONS]
    sidecars = [path for path in paths if path.suffix.lower() in SIDECAR_EXTENSIONS]
    videos_by_dir: dict[Path, list[Path]] = defaultdict(list)
    for video in videos:
        videos_by_dir[video.parent].append(video)

    sidecar_parent: dict[Path, Path | None] = {}
    for sidecar in sidecars:
        match: Path | None = None
        for video in videos_by_dir.get(sidecar.parent, []):
            if _stem_match(video, sidecar):
                match = video
                break
        if match is None and sidecar.stem.lower() in GENERIC_ART and videos_by_dir.get(sidecar.parent):
            match = min(videos_by_dir[sidecar.parent], key=lambda item: file_created_at(item))
        sidecar_parent[sidecar] = match

    existing = {
        _norm(row.local_path): row
        for row in session.scalars(select(MediaInventory)).all()
    }
    created = 0

    def upsert(path: Path, category: FileCategory) -> MediaInventory:
        nonlocal created
        key = _norm(str(path))
        row = existing.get(key)
        size = path.stat().st_size
        media_type, series, season, episode = _guess(path)
        if row is None:
            row = MediaInventory(
                local_path=str(path),
                file_category=category,
                never_evict=category == FileCategory.sidecar,
                media_type=media_type,
                series_name=series,
                season_number=season,
                episode_number=episode,
                file_size_bytes=size,
                created_at=file_created_at(path),
                last_accessed=file_created_at(path),
                status=InventoryStatus.unbacked,
            )
            session.add(row)
            existing[key] = row
            created += 1
        else:
            row.file_category = category
            if category == FileCategory.sidecar:
                row.never_evict = True
            if row.status != InventoryStatus.archived:
                row.file_size_bytes = size
            if row.media_type == MediaType.other:
                row.media_type = media_type
            if row.series_name is None:
                row.series_name = series
            if row.season_number is None:
                row.season_number = season
            if row.episode_number is None:
                row.episode_number = episode
        if category == FileCategory.video:
            _apply_jellyfin(row, by_path.get(key))
        return row

    video_rows = {path: upsert(path, FileCategory.video) for path in videos}
    sidecar_rows = {path: upsert(path, FileCategory.sidecar) for path in sidecars}
    session.flush()

    for path, row in sidecar_rows.items():
        parent_path = sidecar_parent.get(path)
        parent = video_rows.get(parent_path) if parent_path is not None else None
        row.parent_media_id = parent.id if parent is not None else None
        if parent is not None:
            row.media_type = parent.media_type
            row.series_name = parent.series_name
            row.season_number = parent.season_number
            row.episode_number = parent.episode_number

    groups: list[_Group] = []
    for path, row in video_rows.items():
        attached = [sidecar_rows[sc] for sc, parent in sidecar_parent.items() if parent == path]
        attached.sort(key=lambda item: item.local_path)
        groups.append(_Group(video=row, sidecars=attached))
    groups.sort(key=lambda group: group.sort_key)

    orphans = [row for path, row in sidecar_rows.items() if sidecar_parent.get(path) is None]
    orphans.sort(key=lambda row: (row.created_at, row.local_path))

    units: list[tuple[tuple, list[MediaInventory]]] = []
    for group in groups:
        units.append((group.sort_key, [group.video, *group.sidecars]))
    for orphan in orphans:
        units.append(((orphan.created_at, orphan.local_path), [orphan]))
    units.sort(key=lambda unit: unit[0])

    jobs_queued = 0
    redundancy = config.tape.redundancy_count
    for sort_key, members in units:
        for copy_number in range(1, redundancy + 1):
            for member in members:
                if _has_verified_copy(session, member.id, copy_number):
                    continue
                if _has_pending_archive(session, member.id, copy_number):
                    continue
                session.add(
                    Job(
                        job_type=JobType.archive_write,
                        inventory_id=member.id,
                        target_copy_number=copy_number,
                        priority=4,
                        status=JobStatus.pending,
                        created_at=sort_key[0],
                    )
                )
                jobs_queued += 1

    logger.info(
        "ingest scanned=%s created=%s jobs=%s",
        len(paths),
        created,
        jobs_queued,
    )
    return {"scanned": len(paths), "created": created, "jobs_queued": jobs_queued, "problems": noted}


def queue_missing_backups(
    session: Session,
    config: AppConfig,
    inventory_ids: list[int] | None = None,
    limit: int | None = None,
) -> int:
    """Queue tape copies that are still missing, oldest playback first.

    Automatic passes use ``limit`` so a large library is written steadily.
    Files are copied before the unwatched offload can remove them.
    """
    query = (
        select(MediaInventory)
        .where(
            MediaInventory.file_category == FileCategory.video,
            MediaInventory.status.in_((InventoryStatus.unbacked, InventoryStatus.online_backed_up)),
        )
        .options(selectinload(MediaInventory.locations))
    )
    if inventory_ids is not None:
        if not inventory_ids:
            return 0
        query = query.where(MediaInventory.id.in_(inventory_ids))
    items = list(session.scalars(query).all())
    items.sort(key=lambda item: (item.last_accessed or item.created_at, item.created_at, item.id))
    queued = 0
    redundancy = config.tape.redundancy_count
    for item in items:
        for copy_number in range(1, redundancy + 1):
            if _has_verified_copy(session, item.id, copy_number):
                continue
            if _has_pending_archive(session, item.id, copy_number):
                continue
            session.add(
                Job(
                    job_type=JobType.archive_write,
                    inventory_id=item.id,
                    target_copy_number=copy_number,
                    priority=4,
                    status=JobStatus.pending,
                    created_at=item.created_at,
                )
            )
            queued += 1
            if limit is not None and queued >= limit:
                return queued
    return queued


def queue_planned_backup(session: Session, config: AppConfig, inventory_ids: list[int], barcode: str) -> int:
    """Queue one copy of each planned file onto a chosen cartridge.

    Pending backups that were not aimed at a tape are pointed at this cartridge
    and run ahead of the general queue. Files that already have a copy are skipped.
    """
    if not inventory_ids:
        return 0
    items = session.scalars(
        select(MediaInventory)
        .where(MediaInventory.id.in_(inventory_ids))
        .options(selectinload(MediaInventory.locations))
    ).all()
    queued = 0
    redundancy = max(1, config.tape.redundancy_count)
    for item in items:
        if item.status == InventoryStatus.archived:
            continue
        for copy_number in range(1, redundancy + 1):
            if _has_verified_copy(session, item.id, copy_number):
                continue
            inflight = session.scalars(
                select(Job).where(
                    Job.inventory_id == item.id,
                    Job.job_type == JobType.archive_write,
                    Job.target_copy_number == copy_number,
                    Job.status.in_(
                        (JobStatus.pending, JobStatus.processing, JobStatus.waiting_for_tape)
                    ),
                )
            ).all()
            if any((job.target_tape_barcode or "") == barcode for job in inflight):
                break
            untargeted = next(
                (
                    job
                    for job in inflight
                    if job.status == JobStatus.pending and not (job.target_tape_barcode or "").strip()
                ),
                None,
            )
            if untargeted is not None:
                untargeted.target_tape_barcode = barcode
                untargeted.expected_barcode = barcode
                untargeted.priority = 2
                untargeted.updated_at = utcnow()
                queued += 1
                break
            if inflight:
                break
            session.add(
                Job(
                    job_type=JobType.archive_write,
                    inventory_id=item.id,
                    target_copy_number=copy_number,
                    target_tape_barcode=barcode,
                    expected_barcode=barcode,
                    priority=2,
                    status=JobStatus.pending,
                    created_at=item.created_at,
                )
            )
            queued += 1
            break
    return queued
