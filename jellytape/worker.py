"""Single-threaded tape worker. One process owns the changer."""

from __future__ import annotations

import logging
import threading
import time

from sqlalchemy import select

from jellytape.catalog import recover_stuck_jobs
from jellytape.config import AppConfig
from jellytape.db import session_scope
from jellytape.errors import TapeNotInserted
from jellytape.eviction import evict_until_safe, offload_unwatched
from jellytape.ingest import queue_missing_backups
from jellytape.jellyfin_client import JellyfinClient
from jellytape.models import InventoryStatus, Job, JobStatus, JobType
from jellytape.notify import notify_tape_needed
from jellytape.tape_driver import LibrarySession
from jellytape.transfer import Transfer

logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, config: AppConfig, driver, jellyfin: JellyfinClient | None = None, library_lock=None):
        self.config = config
        self.driver = driver
        self.jellyfin = jellyfin or JellyfinClient(config.jellyfin)
        self.library_lock = library_lock or threading.Lock()
        self.mounts = LibrarySession(driver)
        self.transfer = Transfer(config, self.mounts, self.jellyfin)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sticky_on = False
        self._sticky_source: str | None = None

    @property
    def stats(self) -> dict:
        return self.transfer.stats

    def start(self) -> None:
        if not self.config.worker.enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="jellytape-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        with self.library_lock:
            self.mounts.close()

    def recover_interrupted(self) -> int:
        """Return jobs left in ``processing`` by a dead worker to the queue."""
        with session_scope() as session:
            recovered = recover_stuck_jobs(session)
        if recovered:
            logger.info("returned %s interrupted job(s) to the queue", recovered)
        return recovered

    def _loop(self) -> None:
        try:
            self.recover_interrupted()
        except Exception:
            logger.exception("could not recover interrupted jobs")
        last_evict = 0.0
        while not self._stop.is_set():
            worked = False
            try:
                worked = self.process_one()
            except Exception:
                logger.exception("tape worker iteration failed")
            now = time.monotonic()
            if now - last_evict >= self.config.worker.eviction_interval_seconds:
                try:
                    with session_scope() as session:
                        queue_missing_backups(session, self.config, limit=40)
                        evict_until_safe(session, self.config, self.jellyfin)
                        offload_unwatched(session, self.config, self.jellyfin)
                except Exception:
                    logger.exception("eviction pass failed")
                last_evict = now
            if not worked:
                self._stop.wait(self.config.worker.poll_interval_seconds)

    def process_available(self, max_steps: int | None = None) -> int:
        with session_scope() as session:
            recover_stuck_jobs(session)
        steps = 0
        while max_steps is None or steps < max_steps:
            if self._stop.is_set():
                break
            if not self.process_one():
                break
            steps += 1
        return steps

    def attach_driver(self, driver) -> None:
        with self.library_lock:
            self.mounts.close()
            self.driver = driver
            self.mounts = LibrarySession(driver)
            self.transfer.mounts = self.mounts

    def process_one(self) -> bool:
        if not self._tape_is_ready():
            return False
        with session_scope() as session:
            job = self._select_job(session)
            if job is None:
                self._sticky_on = False
                return False
            job_id = job.id
            job_type = job.job_type
            if job_type == JobType.mirror_rebuild:
                self._sticky_on = True
                self._sticky_source = job.source_tape_barcode
            else:
                job.status = JobStatus.processing
        try:
            with self.library_lock:
                if job_type == JobType.restore:
                    self.transfer.restore(job_id)
                elif job_type == JobType.archive_write:
                    self.transfer.archive(job_id)
                else:
                    drained = self.transfer.rebuild_batch(job_id)
                    if drained:
                        self._sticky_on = False
        except TapeNotInserted as exc:
            logger.info("job %s waiting for tape %s", job_id, exc.barcode)
            self._mark_waiting(job_id, exc.barcode)
            return True
        except Exception:
            logger.exception("job %s (%s) failed", job_id, job_type.value)
            if job_type == JobType.mirror_rebuild:
                self._fail_processing(JobType.mirror_rebuild)
            else:
                self._fail_job(job_id)
        return True

    def _tape_is_ready(self) -> bool:
        """Hold the single drive while a cartridge is still out of the drive."""
        with session_scope() as session:
            waiting = session.scalars(
                select(Job)
                .where(Job.status == JobStatus.waiting_for_tape)
                .order_by(Job.priority, Job.created_at, Job.id)
            ).first()
            if waiting is None:
                return True
            expected = waiting.expected_barcode
            job_id = waiting.id
        label = None
        if hasattr(self.driver, "current_label"):
            try:
                label = self.driver.current_label()
            except Exception:
                logger.exception("tape label probe failed")
        if not expected or label != expected:
            return False
        with session_scope() as session:
            job = session.get(Job, job_id)
            if job is not None and job.status == JobStatus.waiting_for_tape:
                job.status = JobStatus.pending
                job.detail = None
        if hasattr(self.driver, "alert"):
            self.driver.alert = None
        return True

    def _mark_waiting(self, job_id: int, barcode: str) -> None:
        notify = False
        with session_scope() as session:
            job = session.get(Job, job_id)
            if job is None or job.status == JobStatus.completed:
                return
            notify = not (job.status == JobStatus.waiting_for_tape and job.expected_barcode == barcode)
            job.status = JobStatus.waiting_for_tape
            job.expected_barcode = barcode
            job.detail = f"Insert tape {barcode}"
        if hasattr(self.driver, "request_tape"):
            self.driver.request_tape(barcode)
        if notify:
            notify_tape_needed(self.config, barcode)

    def _select_job(self, session) -> Job | None:
        job = session.scalars(
            select(Job)
            .where(Job.status == JobStatus.pending)
            .order_by(Job.priority, Job.created_at, Job.id)
        ).first()
        if job is None or job.job_type != JobType.mirror_rebuild or job.priority < 4:
            return job
        if not self._sticky_on:
            return job
        query = select(Job).where(
            Job.status == JobStatus.pending,
            Job.job_type == JobType.mirror_rebuild,
            Job.priority == job.priority,
        )
        if self._sticky_source is None:
            query = query.where(Job.source_tape_barcode.is_(None))
        else:
            query = query.where(Job.source_tape_barcode == self._sticky_source)
        sticky = session.scalars(query.order_by(Job.created_at, Job.id)).first()
        if sticky is not None:
            return sticky
        self._sticky_on = False
        return job

    def _fail_job(self, job_id: int) -> None:
        with session_scope() as session:
            job = session.get(Job, job_id)
            if job is None or job.status == JobStatus.completed:
                return
            job.status = JobStatus.failed
            item = job.inventory
            if job.job_type == JobType.restore and item.status in (
                InventoryStatus.restoring,
                InventoryStatus.queued_restore,
            ):
                item.status = InventoryStatus.archived

    def _fail_processing(self, job_type: JobType) -> None:
        with session_scope() as session:
            jobs = session.scalars(
                select(Job).where(Job.status == JobStatus.processing, Job.job_type == job_type)
            ).all()
            for job in jobs:
                job.status = JobStatus.failed

    def export(self, *, series_name: str | None, inventory_ids: list[int] | None, target_barcodes: list[str]) -> dict:
        with self.library_lock:
            return self.transfer.export(
                series_name=series_name,
                inventory_ids=inventory_ids,
                target_barcodes=target_barcodes,
            )
