"""FastAPI application."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request

from jellytape import __version__
from jellytape.catalog import (
    apply_sync,
    cancel_job,
    plan_mirror_rebuilds,
    release_waiting_jobs,
    retry_failed_jobs,
    retry_job,
    vault_tapes,
)
from jellytape.config import AppConfig, ensure_dirs, resolved_changer_mode, validate_config
from jellytape.db import init_db, session_scope
from jellytape.errors import DriveError
from jellytape.ingest import ingest_library
from jellytape.jellyfin_client import JellyfinClient
from jellytape.models import Job, JobStatus, MediaInventory, Tape
from jellytape.schemas import (
    ConfirmTapeRequest,
    ExportRequest,
    FormatTapeRequest,
    IngestRequest,
    SyncRequest,
    TapeMarkRequest,
    VaultRequest,
)
from jellytape.tape_driver import build_driver
from jellytape.ui import register_ui
from jellytape.webhooks import handle_webhook, parse_webhook_body
from jellytape.worker import Worker
from sqlalchemy import select

logger = logging.getLogger(__name__)


def setup_logging(data_dir: str) -> None:
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if any(isinstance(handler, logging.FileHandler) for handler in root.handlers):
        return
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    file_handler = logging.FileHandler(Path(data_dir) / "jellytape.log", encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.addHandler(stream)
    root.addHandler(file_handler)


def _enum(value) -> str:
    return value.value if hasattr(value, "value") else str(value)


def _tape_dict(tape: Tape) -> dict:
    return {
        "barcode": tape.barcode,
        "copy_role": _enum(tape.copy_role),
        "status": _enum(tape.status),
        "in_library": tape.in_library,
        "free_space_bytes": tape.free_space_bytes,
        "last_mounted": tape.last_mounted.isoformat() + "Z" if tape.last_mounted else None,
    }


def _job_dict(job: Job) -> dict:
    return {
        "id": job.id,
        "job_type": _enum(job.job_type),
        "inventory_id": job.inventory_id,
        "source_tape_barcode": job.source_tape_barcode,
        "target_tape_barcode": job.target_tape_barcode,
        "target_copy_number": job.target_copy_number,
        "priority": job.priority,
        "status": _enum(job.status),
        "created_at": job.created_at.isoformat() + "Z" if job.created_at else None,
        "expected_barcode": job.expected_barcode,
        "detail": job.detail,
    }


def _item_dict(item: MediaInventory) -> dict:
    return {
        "id": item.id,
        "jellyfin_item_id": item.jellyfin_item_id,
        "parent_media_id": item.parent_media_id,
        "file_category": _enum(item.file_category),
        "never_evict": item.never_evict,
        "media_type": _enum(item.media_type),
        "series_name": item.series_name,
        "season_number": item.season_number,
        "episode_number": item.episode_number,
        "local_path": item.local_path,
        "file_size_bytes": item.file_size_bytes,
        "checksum_sha256": item.checksum_sha256,
        "created_at": item.created_at.isoformat() + "Z" if item.created_at else None,
        "last_accessed": item.last_accessed.isoformat() + "Z" if item.last_accessed else None,
        "pin_until": item.pin_until.isoformat() + "Z" if item.pin_until else None,
        "status": _enum(item.status),
        "copies": [
            {
                "tape_barcode": location.tape_barcode,
                "copy_number": location.copy_number,
                "ltfs_path": location.ltfs_path,
                "verified": location.verified,
            }
            for location in item.locations
        ],
    }


def create_app(config: AppConfig, driver=None) -> FastAPI:
    validate_config(config)
    ensure_dirs(config)
    setup_logging(config.data_dir)
    jellyfin = JellyfinClient(config.jellyfin)
    tape_driver = driver or build_driver(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(config.database.url)
        app.state.worker.start()
        try:
            yield
        finally:
            app.state.worker.stop()

    app = FastAPI(
        title="JellyTape",
        version=__version__,
        summary="Jellyfin LTO tape library HSM and disaster recovery",
        lifespan=lifespan,
    )
    app.state.config = config
    app.state.driver = tape_driver
    app.state.jellyfin = jellyfin
    app.state.worker = Worker(config, tape_driver, jellyfin)

    def require_admin(x_admin_token: str | None = Header(default=None)) -> None:
        expected = config.server.admin_token
        if expected and x_admin_token != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

    def require_webhook(authorization: str | None = Header(default=None), x_webhook_token: str | None = Header(default=None)) -> None:
        expected = config.jellyfin.webhook_token
        if not expected:
            return
        bearer = authorization.removeprefix("Bearer ").strip() if authorization else ""
        if x_webhook_token != expected and bearer != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health")
    def health() -> dict:
        with session_scope() as session:
            tapes = len(session.scalars(select(Tape)).all())
            pending = len(session.scalars(select(Job).where(Job.status == JobStatus.pending)).all())
        return {
            "status": "ok",
            "version": __version__,
            "dry_run": config.tape.dry_run,
            "changer_mode": resolved_changer_mode(config),
            "drive_count": config.tape.drive_count,
            "redundancy_count": config.tape.redundancy_count,
            "tapes": tapes,
            "pending_jobs": pending,
        }

    @app.post("/admin/ingest-library", dependencies=[Depends(require_admin)])
    def ingest(payload: IngestRequest | None = None) -> dict:
        body = payload or IngestRequest()
        with session_scope() as session:
            return ingest_library(session, config, jellyfin_items=body.jellyfin_items, client=jellyfin if body.jellyfin_items is None else None)

    @app.post("/admin/tapes/vault", dependencies=[Depends(require_admin)])
    def vault(payload: VaultRequest) -> dict:
        with session_scope() as session:
            return vault_tapes(session, payload.barcodes)

    @app.post("/admin/tapes/sync-inventory", dependencies=[Depends(require_admin)])
    def sync_inventory(payload: SyncRequest | None = None) -> dict:
        body = payload or SyncRequest()
        with app.state.worker.library_lock:
            snapshot = app.state.driver.refresh_status()
        with session_scope() as session:
            return apply_sync(session, snapshot, config, forced_role=body.copy_role)

    @app.post("/admin/tapes/mark", dependencies=[Depends(require_admin)])
    def mark_tape(payload: TapeMarkRequest) -> dict:
        from jellytape.models import TapeStatus

        try:
            status = TapeStatus(payload.status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="unknown tape status") from exc
        with session_scope() as session:
            tape = session.get(Tape, payload.barcode)
            if tape is None:
                raise HTTPException(status_code=404, detail="unknown barcode")
            tape.status = status
            if status.value == "vaulted_offsite":
                tape.in_library = False
            return _tape_dict(tape)

    @app.post("/admin/tapes/confirm-inserted", dependencies=[Depends(require_admin)])
    def confirm_inserted(payload: ConfirmTapeRequest | None = None) -> dict:
        driver = app.state.driver
        if not hasattr(driver, "confirm_inserted"):
            raise HTTPException(status_code=400, detail="confirm is only used in standalone mode")
        barcode = payload.barcode if payload else None
        try:
            mounted = driver.confirm_inserted(barcode)
        except DriveError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        with session_scope() as session:
            released = release_waiting_jobs(session, mounted)
        return {"barcode": mounted, "requeued": released}

    @app.post("/admin/tapes/format", dependencies=[Depends(require_admin)])
    def format_tape(payload: FormatTapeRequest) -> dict:
        driver = app.state.driver
        if not hasattr(driver, "format_blank"):
            raise HTTPException(status_code=400, detail="format is only used in standalone mode")
        try:
            driver.format_blank(payload.barcode)
            with app.state.worker.library_lock:
                snapshot = driver.refresh_status()
        except DriveError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        with session_scope() as session:
            synced = apply_sync(session, snapshot, config, forced_role=payload.copy_role)
        return {"barcode": payload.barcode, "sync": synced}

    @app.get("/admin/tapes", dependencies=[Depends(require_admin)])
    def list_tapes() -> list[dict]:
        with session_scope() as session:
            tapes = session.scalars(select(Tape).order_by(Tape.barcode)).all()
            return [_tape_dict(tape) for tape in tapes]

    @app.post("/admin/rebuild-mirrors", dependencies=[Depends(require_admin)])
    def rebuild_mirrors() -> dict:
        with session_scope() as session:
            return plan_mirror_rebuilds(session, config)

    @app.post("/admin/export-to-tapes", dependencies=[Depends(require_admin)])
    def export_to_tapes(payload: ExportRequest) -> dict:
        try:
            return app.state.worker.export(
                series_name=payload.series_name,
                inventory_ids=payload.inventory_ids,
                target_barcodes=payload.target_barcodes,
            )
        except Exception as exc:
            logger.exception("export failed")
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/admin/jobs", dependencies=[Depends(require_admin)])
    def list_jobs(status: str | None = None, limit: int = 200) -> list[dict]:
        with session_scope() as session:
            query = select(Job).order_by(Job.priority, Job.created_at, Job.id).limit(limit)
            if status:
                query = query.where(Job.status == status)
            return [_job_dict(job) for job in session.scalars(query).all()]

    @app.post("/admin/jobs/retry-failed", dependencies=[Depends(require_admin)])
    def retry_failed() -> dict:
        with session_scope() as session:
            return {"requeued": retry_failed_jobs(session)}

    @app.post("/admin/jobs/{job_id}/cancel", dependencies=[Depends(require_admin)])
    def cancel(job_id: int) -> dict:
        try:
            with session_scope() as session:
                return {"status": cancel_job(session, job_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="unknown job") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/admin/jobs/{job_id}/retry", dependencies=[Depends(require_admin)])
    def retry_one(job_id: int) -> dict:
        try:
            with session_scope() as session:
                return {"status": retry_job(session, job_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="unknown job") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/admin/inventory", dependencies=[Depends(require_admin)])
    def list_inventory(limit: int = 500) -> list[dict]:
        with session_scope() as session:
            items = session.scalars(select(MediaInventory).order_by(MediaInventory.created_at, MediaInventory.id).limit(limit)).all()
            # Touch locations while the session is open.
            return [_item_dict(item) for item in items]

    @app.post("/webhook/jellyfin", dependencies=[Depends(require_webhook)])
    async def jellyfin_webhook(request: Request) -> dict:
        try:
            payload = parse_webhook_body(await request.body())
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=422, detail="webhook body must be a JSON object") from exc
        with session_scope() as session:
            return handle_webhook(session, config, payload)

    register_ui(app)
    return app
