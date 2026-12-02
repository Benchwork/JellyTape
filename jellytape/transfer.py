"""Copy files to and from LTFS without spanning a file across cartridges."""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from jellytape.catalog import (
    choose_restore_locations,
    destination_for,
    has_active_copy,
    load_item,
    mark_online_if_backed_up,
    relative_for,
    role_for_copy,
    select_write_tape,
    touch_mounted,
    write_export_indexes,
    write_tape_indexes,
)
from jellytape.config import AppConfig
from jellytape.db import session_scope
from jellytape.errors import ChecksumMismatch, FileTooLarge, JellyTapeError, NoTapeAvailable, TapeNotInserted
from jellytape.jellyfin_client import JellyfinClient
from jellytape.manifest import ManifestEntry
from jellytape.models import (
    CopyRole,
    FileCategory,
    InventoryStatus,
    Job,
    JobStatus,
    JobType,
    MediaInventory,
    MediaTapeLocation,
    Tape,
    TapeStatus,
)
from jellytape.placeholders import restore_poster
from jellytape.tape_driver import LibrarySession
from jellytape.util import copy_with_hash, sha256_file, utcnow

logger = logging.getLogger(__name__)


@dataclass
class RebuildTask:
    job_id: int
    inventory_id: int
    local_path: str
    relative_path: str
    source_barcode: str | None
    source_ltfs_path: str | None
    file_size: int
    checksum: str | None


def _hash_copy(src: Path, dest: Path) -> str:
    try:
        return copy_with_hash(src, dest)
    except OSError as exc:
        if "checksum" in str(exc).lower():
            raise ChecksumMismatch(str(exc)) from exc
        raise


class Transfer:
    def __init__(self, config: AppConfig, mounts: LibrarySession, client: JellyfinClient | None = None):
        self.config = config
        self.mounts = mounts
        self.client = client
        self.stats = {"staged_files": 0, "direct_copies": 0, "archived": 0, "restored": 0, "rebuilt": 0}

    def preferred_barcode(self, drive_index: int = 0) -> str | None:
        mounted = self.mounts.mounted.get(drive_index)
        if mounted:
            return mounted
        current = getattr(self.mounts.driver, "current_label", None)
        if current is None:
            return None
        try:
            return current()
        except Exception:
            logger.exception("could not read the loaded tape barcode")
            return None

    def archive(self, job_id: int) -> None:
        with session_scope() as session:
            job = session.get(Job, job_id)
            if job is None:
                return
            item = load_item(session, job.inventory_id)
            copy_number = job.target_copy_number or 1
            if has_active_copy(item, copy_number):
                job.status = JobStatus.completed
                mark_online_if_backed_up(item, self.config.tape.redundancy_count)
                return
            if item.status == InventoryStatus.archived:
                raise JellyTapeError(f"{item.local_path} is an archived placeholder; not writing it to tape")
            source = Path(item.local_path)
            if source.is_symlink():
                raise JellyTapeError(f"{item.local_path} is a placeholder link; not writing it to tape")
            if not source.exists():
                raise FileNotFoundError(item.local_path)
            size = source.stat().st_size
            role = role_for_copy(copy_number)
            pinned = (job.target_tape_barcode or "").strip() or None
            if pinned and self.preferred_barcode() != pinned:
                raise TapeNotInserted(pinned)
            tape = select_write_tape(
                session,
                role=role,
                file_size=size,
                buffer=self.config.tape.safety_buffer_bytes,
                capacity=self.config.tape.capacity_bytes,
                preferred_barcode=pinned or self.preferred_barcode(),
                only_barcode=pinned is not None,
            )
            barcode = tape.barcode
            relative = relative_for(item, self.config)
            checksum = item.checksum_sha256
            inventory_id = item.id

        mount = self.mounts.ensure(0, barcode)
        with session_scope() as session:
            touch_mounted(session, barcode)
        dest = destination_for(mount, relative)
        digest = _hash_copy(source, dest)
        if checksum and digest != checksum:
            dest.unlink(missing_ok=True)
            raise ChecksumMismatch(f"{source} does not match the recorded checksum")
        with session_scope() as session:
            record_verified_copy(
                session,
                self.config,
                inventory_id=inventory_id,
                barcode=barcode,
                copy_number=copy_number,
                relative=relative,
                digest=digest,
                size=size,
            )
            job = session.get(Job, job_id)
            if job is not None:
                job.status = JobStatus.completed
                job.target_tape_barcode = barcode
            write_tape_indexes(session, mount, barcode)
        self.stats["archived"] += 1
        logger.info("wrote copy %s of %s to %s:%s", copy_number, relative, barcode, relative)

    def restore(self, job_id: int) -> None:
        with session_scope() as session:
            job = session.get(Job, job_id)
            if job is None:
                return
            item = load_item(session, job.inventory_id)
            candidates = choose_restore_locations(item)
            if not candidates:
                job.status = JobStatus.failed
                if item.status in (InventoryStatus.queued_restore, InventoryStatus.restoring):
                    item.status = InventoryStatus.archived
                logger.error("no in-library copy for inventory %s", item.id)
                return
            item.status = InventoryStatus.restoring
            plan = [
                (location.tape_barcode, location.ltfs_path, location.copy_number)
                for location in candidates
            ]
            local_path = item.local_path
            checksum = item.checksum_sha256
            inventory_id = item.id
            jellyfin_id = item.jellyfin_item_id
            pin_was = item.pin_until

        last_error: Exception | None = None
        for barcode, ltfs_path, copy_number in plan:
            try:
                mount = self.mounts.ensure(0, barcode)
                digest = _hash_copy(destination_for(mount, ltfs_path), Path(local_path))
                if checksum and digest != checksum:
                    raise ChecksumMismatch(f"{barcode}:{ltfs_path} checksum mismatch")
                with session_scope() as session:
                    item = load_item(session, inventory_id)
                    job = session.get(Job, job_id)
                    item.status = InventoryStatus.online_backed_up
                    item.last_accessed = utcnow()
                    if pin_was is None and item.pin_until is None:
                        from jellytape.catalog import pin_for

                        item.pin_until = pin_for(self.config.cache.user_restore_pin_hours)
                    if job is not None:
                        job.status = JobStatus.completed
                        job.source_tape_barcode = barcode
                        job.target_copy_number = copy_number
                try:
                    restore_poster(item, self.config)
                except OSError:
                    logger.warning("restored inventory %s but could not restore its poster", inventory_id)
                if self.client is not None and jellyfin_id:
                    try:
                        self.client.refresh_item(jellyfin_id)
                    except Exception:
                        logger.exception("jellyfin refresh failed for %s", jellyfin_id)
                self.stats["restored"] += 1
                logger.info("restored inventory %s from %s copy %s", inventory_id, barcode, copy_number)
                return
            except TapeNotInserted:
                raise
            except Exception as exc:
                last_error = exc
                logger.warning("restore of inventory %s from %s failed: %s", inventory_id, barcode, exc)
                if isinstance(exc, ChecksumMismatch):
                    with session_scope() as session:
                        tape = session.get(Tape, barcode)
                        if tape is not None:
                            tape.status = TapeStatus.degraded
        with session_scope() as session:
            job = session.get(Job, job_id)
            item = load_item(session, inventory_id)
            if job is not None and job.status != JobStatus.completed:
                job.status = JobStatus.failed
            if item.status in (InventoryStatus.restoring, InventoryStatus.queued_restore):
                item.status = InventoryStatus.archived
        if last_error:
            logger.error("restore %s exhausted in-library copies: %s", job_id, last_error)

    def rebuild_batch(self, seed_job_id: int) -> bool:
        """Rebuild one source group. Returns True when that source is drained."""
        with session_scope() as session:
            seed = session.get(Job, seed_job_id)
            if seed is None or seed.status not in (JobStatus.pending, JobStatus.processing):
                return True
            source = seed.source_tape_barcode
            tasks = collect_rebuild_tasks(session, self.config, source)
        if tasks:
            try:
                if source is None:
                    self._rebuild_from_disk(tasks)
                elif self.config.tape.drive_count >= 2:
                    self._rebuild_direct(tasks)
                else:
                    self._rebuild_staged(tasks)
            except TapeNotInserted:
                raise
            except Exception:
                logger.exception("mirror rebuild batch failed for source %s", source)
                for task in tasks:
                    self._fail(task.job_id)
        with session_scope() as session:
            query = select(Job).where(
                Job.status == JobStatus.pending,
                Job.job_type == JobType.mirror_rebuild,
            )
            if source is None:
                query = query.where(Job.source_tape_barcode.is_(None))
            else:
                query = query.where(Job.source_tape_barcode == source)
            return session.scalars(query).first() is None

    def _higher_priority(self) -> bool:
        with session_scope() as session:
            job = session.scalars(
                select(Job).where(Job.status == JobStatus.pending, Job.priority < 4)
            ).first()
            return job is not None

    def _claim(self, job_id: int) -> bool:
        with session_scope() as session:
            job = session.get(Job, job_id)
            if job is None or job.status != JobStatus.pending:
                return False
            item = load_item(session, job.inventory_id)
            if has_active_copy(item, 2):
                job.status = JobStatus.completed
                return False
            job.status = JobStatus.processing
            return True

    def _complete_rebuild(self, task: RebuildTask, barcode: str, digest: str, size: int, mount: Path) -> None:
        with session_scope() as session:
            record_verified_copy(
                session,
                self.config,
                inventory_id=task.inventory_id,
                barcode=barcode,
                copy_number=2,
                relative=task.relative_path,
                digest=digest,
                size=size,
            )
            job = session.get(Job, task.job_id)
            if job is not None:
                job.status = JobStatus.completed
                job.target_tape_barcode = barcode
            write_tape_indexes(session, mount, barcode)
        self.stats["rebuilt"] += 1

    def _fail(self, job_id: int) -> None:
        with session_scope() as session:
            job = session.get(Job, job_id)
            if job is not None and job.status != JobStatus.completed:
                job.status = JobStatus.failed

    def _rebuild_from_disk(self, tasks: list[RebuildTask]) -> None:
        for task in tasks:
            if self._higher_priority():
                break
            if not self._claim(task.job_id):
                continue
            try:
                source = Path(task.local_path)
                digest = sha256_file(source)
                if task.checksum and digest != task.checksum:
                    raise ChecksumMismatch(f"disk checksum mismatch for {task.local_path}")
                size = source.stat().st_size
                barcode = self._choose_mirror(size)
                mount = self.mounts.ensure(0, barcode)
                written = _hash_copy(source, destination_for(mount, task.relative_path))
                if written != digest:
                    raise ChecksumMismatch(task.relative_path)
                self._complete_rebuild(task, barcode, written, size, mount)
            except Exception:
                logger.exception("mirror rebuild from disk failed for job %s", task.job_id)
                self._fail(task.job_id)

    def _rebuild_direct(self, tasks: list[RebuildTask]) -> None:
        for task in tasks:
            if self._higher_priority():
                break
            if not task.source_barcode or not task.source_ltfs_path:
                self._fail(task.job_id)
                continue
            if not self._claim(task.job_id):
                continue
            try:
                source_mount = self.mounts.ensure(0, task.source_barcode)
                barcode = self._choose_mirror(task.file_size)
                target = self.mounts.ensure(1, barcode)
                digest = _hash_copy(
                    destination_for(source_mount, task.source_ltfs_path),
                    destination_for(target, task.relative_path),
                )
                if task.checksum and digest != task.checksum:
                    raise ChecksumMismatch(task.relative_path)
                self._complete_rebuild(task, barcode, digest, task.file_size, target)
                self.stats["direct_copies"] += 1
            except Exception:
                logger.exception("direct mirror copy failed for job %s", task.job_id)
                self._fail(task.job_id)

    def _rebuild_staged(self, tasks: list[RebuildTask]) -> None:
        staging = Path(self.config.tape.staging_dir) / "rebuild"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)
        staged: list[tuple[RebuildTask, Path, str]] = []
        source = tasks[0].source_barcode
        if not source:
            self._rebuild_from_disk(tasks)
            return
        try:
            mount = self.mounts.ensure(0, source)
            for task in tasks:
                if self._higher_priority():
                    break
                if not task.source_ltfs_path:
                    self._fail(task.job_id)
                    continue
                if not self._claim(task.job_id):
                    continue
                dest = staging / task.relative_path
                try:
                    digest = _hash_copy(destination_for(mount, task.source_ltfs_path), dest)
                    if task.checksum and digest != task.checksum:
                        raise ChecksumMismatch(task.relative_path)
                    staged.append((task, dest, digest))
                    self.stats["staged_files"] += 1
                except Exception:
                    logger.exception("staging failed for job %s", task.job_id)
                    self._fail(task.job_id)
            for task, dest, digest in staged:
                try:
                    size = dest.stat().st_size
                    barcode = self._choose_mirror(size)
                    target = self.mounts.ensure(0, barcode)
                    written = _hash_copy(dest, destination_for(target, task.relative_path))
                    if written != digest:
                        raise ChecksumMismatch(task.relative_path)
                    self._complete_rebuild(task, barcode, written, size, target)
                except Exception:
                    logger.exception("mirror write from staging failed for job %s", task.job_id)
                    self._fail(task.job_id)
                finally:
                    dest.unlink(missing_ok=True)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _choose_mirror(self, size: int) -> str:
        with session_scope() as session:
            tape = select_write_tape(
                session,
                role=CopyRole.mirror,
                file_size=size,
                buffer=self.config.tape.safety_buffer_bytes,
                capacity=self.config.tape.capacity_bytes,
                preferred_barcode=self.preferred_barcode(0 if self.config.tape.drive_count == 1 else 1),
            )
            return tape.barcode

    def export(
        self,
        *,
        series_name: str | None,
        inventory_ids: list[int] | None,
        target_barcodes: list[str],
    ) -> dict:
        if not target_barcodes:
            raise JellyTapeError("target_barcodes is required")
        if not series_name and not inventory_ids:
            raise JellyTapeError("series_name or inventory_ids is required")
        with session_scope() as session:
            items = resolve_export_items(session, series_name, inventory_ids or [])
            before_locations = session.scalars(select(MediaTapeLocation)).all()
            location_count = len(before_locations)
            plan = []
            for item in items:
                source = None
                source_path = None
                disk_path = Path(item.local_path)
                disk_ok = item.status != InventoryStatus.archived and disk_path.exists()
                if disk_ok and item.checksum_sha256:
                    disk_ok = sha256_file(disk_path) == item.checksum_sha256
                if disk_ok:
                    mode = "disk"
                else:
                    locations = choose_restore_locations(item)
                    if not locations:
                        raise NoTapeAvailable(f"no in-library copy to export inventory {item.id}")
                    mode = "tape"
                    source = locations[0].tape_barcode
                    source_path = locations[0].ltfs_path
                plan.append(
                    {
                        "inventory_id": item.id,
                        "local_path": item.local_path,
                        "relative": relative_for(item, self.config),
                        "size": item.file_size_bytes,
                        "checksum": item.checksum_sha256,
                        "mode": mode,
                        "source": source,
                        "source_path": source_path,
                        "media_type": item.media_type.value,
                        "series_name": item.series_name,
                        "season_number": item.season_number,
                        "episode_number": item.episode_number,
                        "file_category": item.file_category.value,
                        "status": item.status.value,
                    }
                )
            free = {}
            for barcode in target_barcodes:
                tape = session.get(Tape, barcode)
                free[barcode] = tape.free_space_bytes if tape is not None else self.config.tape.capacity_bytes

        buffer = self.config.tape.safety_buffer_bytes
        written_counts = {barcode: 0 for barcode in target_barcodes}
        entries: dict[str, list[ManifestEntry]] = {barcode: [] for barcode in target_barcodes}
        current: str | None = None
        exported = 0
        staging = Path(self.config.tape.staging_dir) / "export"
        staging.mkdir(parents=True, exist_ok=True)

        def flush_index(barcode: str | None) -> None:
            if barcode is None or self.mounts.mounted.get(0) != barcode:
                return
            mount = self.mounts.paths.get(0)
            if mount is not None:
                write_export_indexes(mount, barcode, entries[barcode])

        try:
            for item in plan:
                size = Path(item["local_path"]).stat().st_size if item["mode"] == "disk" else item["size"]
                if size + buffer > self.config.tape.capacity_bytes:
                    raise FileTooLarge(item["relative"])
                barcode = _pick_export_tape(target_barcodes, free, size, buffer)
                if current != barcode:
                    flush_index(current)
                    current = barcode
                readable, cleanup = self._export_source(item, staging)
                try:
                    mount = self.mounts.ensure(0, barcode)
                    digest = _hash_copy(readable, destination_for(mount, item["relative"]))
                    if item["checksum"] and digest != item["checksum"]:
                        raise ChecksumMismatch(item["relative"])
                finally:
                    if cleanup:
                        readable.unlink(missing_ok=True)
                free[barcode] -= size
                written_counts[barcode] += size
                entries[barcode].append(
                    ManifestEntry(
                        relative_path=item["relative"],
                        size=size,
                        sha256=digest,
                        media_type=item["media_type"],
                        series_name=item["series_name"],
                        season_number=item["season_number"],
                        episode_number=item["episode_number"],
                        file_category=item["file_category"],
                    )
                )
                exported += 1
        finally:
            try:
                flush_index(current)
            except Exception:
                logger.exception("export manifest write failed")
            shutil.rmtree(staging, ignore_errors=True)

        with session_scope() as session:
            for barcode, amount in written_counts.items():
                if amount <= 0 and not entries[barcode]:
                    continue
                tape = session.get(Tape, barcode)
                if tape is None:
                    tape = Tape(
                        barcode=barcode,
                        copy_role=CopyRole.mirror,
                        status=TapeStatus.full,
                        in_library=True,
                        free_space_bytes=max(0, self.config.tape.capacity_bytes - amount),
                    )
                    session.add(tape)
                else:
                    tape.free_space_bytes = max(0, tape.free_space_bytes - amount)
                    tape.status = TapeStatus.full
            after = len(session.scalars(select(MediaTapeLocation)).all())
            statuses = {
                row.id: row.status.value
                for row in session.scalars(select(MediaInventory)).all()
            }
        return {
            "exported": exported,
            "tapes": [barcode for barcode, amount in written_counts.items() if amount > 0],
            "location_count": after,
            "location_count_before": location_count,
            "statuses": statuses,
        }

    def _export_source(self, item: dict, staging: Path) -> tuple[Path, bool]:
        if item["mode"] == "disk":
            return Path(item["local_path"]), False
        mount = self.mounts.ensure(0, item["source"])
        dest = staging / item["relative"]
        digest = _hash_copy(destination_for(mount, item["source_path"]), dest)
        if item["checksum"] and digest != item["checksum"]:
            raise ChecksumMismatch(item["relative"])
        self.stats["staged_files"] += 1
        return dest, True


def record_verified_copy(
    session: Session,
    config: AppConfig,
    *,
    inventory_id: int,
    barcode: str,
    copy_number: int,
    relative: str,
    digest: str,
    size: int,
) -> None:
    item = load_item(session, inventory_id)
    tape = session.get(Tape, barcode)
    if tape is None:
        raise NoTapeAvailable(barcode)
    existing = next(
        (
            location
            for location in item.locations
            if location.tape_barcode == barcode and location.copy_number == copy_number
        ),
        None,
    )
    if existing is None:
        session.add(
            MediaTapeLocation(
                inventory_id=item.id,
                tape_barcode=barcode,
                copy_number=copy_number,
                ltfs_path=relative,
                verified=True,
            )
        )
        tape.free_space_bytes = max(0, int(tape.free_space_bytes) - int(size))
    else:
        existing.verified = True
        existing.ltfs_path = relative
    if tape.free_space_bytes <= config.tape.safety_buffer_bytes:
        tape.status = TapeStatus.full
    tape.last_mounted = utcnow()
    if item.status != InventoryStatus.archived:
        item.file_size_bytes = size
    if not item.checksum_sha256:
        item.checksum_sha256 = digest
    elif digest != item.checksum_sha256:
        raise ChecksumMismatch(
            f"inventory {inventory_id} checksum {item.checksum_sha256} != written {digest}"
        )
    session.flush()
    session.expire(item, ["locations"])
    mark_online_if_backed_up(item, config.tape.redundancy_count)


def collect_rebuild_tasks(session: Session, config: AppConfig, source: str | None) -> list[RebuildTask]:
    query = select(Job).where(
        Job.status == JobStatus.pending,
        Job.job_type == JobType.mirror_rebuild,
    )
    if source is None:
        query = query.where(Job.source_tape_barcode.is_(None))
    else:
        query = query.where(Job.source_tape_barcode == source)
    query = query.order_by(Job.created_at, Job.id)
    jobs = list(session.scalars(query).all())
    tasks: list[RebuildTask] = []
    total = 0
    limit = config.tape.staging_batch_bytes
    for job in jobs:
        item = load_item(session, job.inventory_id)
        if has_active_copy(item, 2):
            job.status = JobStatus.completed
            continue
        relative = relative_for(item, config)
        source_ltfs = None
        if job.source_tape_barcode:
            for location in item.locations:
                if location.copy_number == 1 and location.tape_barcode == job.source_tape_barcode:
                    source_ltfs = location.ltfs_path
                    relative = location.ltfs_path
                    break
        size = item.file_size_bytes
        if tasks and total + size > limit:
            break
        tasks.append(
            RebuildTask(
                job_id=job.id,
                inventory_id=item.id,
                local_path=item.local_path,
                relative_path=relative,
                source_barcode=job.source_tape_barcode,
                source_ltfs_path=source_ltfs,
                file_size=size,
                checksum=item.checksum_sha256,
            )
        )
        total += size
    return tasks


def resolve_export_items(
    session: Session,
    series_name: str | None,
    inventory_ids: list[int],
) -> list[MediaInventory]:
    chosen: dict[int, MediaInventory] = {}

    def add(item: MediaInventory | None) -> None:
        if item is None:
            return
        chosen[item.id] = item
        for sidecar in item.sidecars:
            chosen[sidecar.id] = sidecar

    if inventory_ids:
        rows = session.scalars(
            select(MediaInventory)
            .where(MediaInventory.id.in_(inventory_ids))
            .options(selectinload(MediaInventory.sidecars), selectinload(MediaInventory.locations))
        ).all()
        for row in rows:
            add(row)
    if series_name:
        rows = session.scalars(
            select(MediaInventory)
            .where(MediaInventory.series_name == series_name)
            .options(selectinload(MediaInventory.sidecars), selectinload(MediaInventory.parent))
        ).all()
        for row in rows:
            add(row)

    def sort_key(item: MediaInventory) -> tuple:
        anchor = item.parent.created_at if item.parent is not None else item.created_at
        group = item.parent_media_id or item.id
        rank = 0 if item.file_category == FileCategory.video else 1
        return (anchor, group, rank, item.local_path)

    return sorted(chosen.values(), key=sort_key)


def _pick_export_tape(barcodes: list[str], free: dict[str, int], size: int, buffer: int) -> str:
    for barcode in barcodes:
        if free.get(barcode, 0) >= size + buffer:
            return barcode
    raise NoTapeAvailable("none of the export tapes can hold the next file without splitting it")

