"""Jinja2 pages for the local operator console."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from jellytape.catalog import (
    apply_sync,
    cancel_job,
    enqueue_restore,
    has_in_library_verified_copy,
    pin_for,
    plan_mirror_rebuilds,
    release_waiting_jobs,
    retry_job,
    vault_tapes,
)
from jellytape.config import resolved_changer_mode, save_config, validate_config
from jellytape.db import session_scope
from jellytape.errors import DriveError, JellyTapeError
from jellytape.eviction import disk_usage_percent, offload_if_on_tape
from jellytape.ingest import ingest_library
from jellytape.models import (
    FileCategory,
    InventoryStatus,
    Job,
    JobStatus,
    MediaInventory,
    MediaTapeLocation,
    Tape,
)
from jellytape.tape_driver import build_driver

_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _render(request: Request, name: str, context: dict) -> HTMLResponse:
    payload = dict(context)
    payload.setdefault("request", request)
    return _templates.TemplateResponse(request, name, payload)


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return str(size)


def _common(request: Request, app: FastAPI) -> dict:
    path = request.url.path
    if path.startswith("/tapes"):
        active = "tapes"
    elif path.startswith("/library"):
        active = "library"
    elif path.startswith("/settings"):
        active = "settings"
    else:
        active = "dashboard"
    return {
        "active": active,
        "changer_mode": resolved_changer_mode(app.state.config),
        "notice": request.query_params.get("notice", ""),
        "error": request.query_params.get("error", ""),
    }


def _usage(app: FastAPI) -> float:
    try:
        value = disk_usage_percent(app.state.config.cache.disk_path)
    except OSError:
        value = 0.0
    return max(0.0, min(100.0, value))


def _alert(app: FastAPI) -> dict:
    driver = app.state.driver
    alert = getattr(driver, "alert", None)
    barcode = getattr(driver, "expected_barcode", None)
    with session_scope() as session:
        job = session.scalars(
            select(Job).where(Job.status == JobStatus.waiting_for_tape).order_by(Job.priority, Job.id)
        ).first()
        if job is not None:
            barcode = job.expected_barcode or barcode
            alert = alert or job.detail or f"Insert tape {job.expected_barcode}"
    return {"alert": alert or "", "barcode": barcode or ""}


def _drive_rows(app: FastAPI) -> list[dict]:
    try:
        snapshot = app.state.driver.refresh_status()
    except Exception as exc:
        return [{"index": "—", "barcode": None, "error": str(exc)}]
    if not snapshot.drives:
        return [{"index": 0, "barcode": None, "error": ""}]
    return [{"index": drive.index, "barcode": drive.barcode, "error": ""} for drive in snapshot.drives]


def _job_rows() -> list[dict]:
    with session_scope() as session:
        jobs = session.scalars(select(Job).order_by(Job.created_at.desc(), Job.id.desc()).limit(100)).all()
        rows = []
        for job in jobs:
            path = job.inventory.local_path if job.inventory is not None else ""
            stamp = job.created_at
            rows.append(
                {
                    "id": job.id,
                    "job_type": job.job_type.value,
                    "status": job.status.value,
                    "priority": job.priority,
                    "detail": job.detail or "",
                    "expected_barcode": job.expected_barcode or "",
                    "path": path,
                    "created_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "created_label": stamp.strftime("%Y-%m-%d %H:%M") + " UTC",
                }
            )
        return rows


def _tape_rows() -> list[dict]:
    with session_scope() as session:
        tapes = session.scalars(select(Tape).order_by(Tape.barcode)).all()
        return [
            {
                "barcode": tape.barcode,
                "copy_role": tape.copy_role.value,
                "status": tape.status.value,
                "in_library": tape.in_library,
                "free_space": _human(tape.free_space_bytes),
            }
            for tape in tapes
        ]


def _library_rows() -> list[dict]:
    with session_scope() as session:
        items = session.scalars(
            select(MediaInventory)
            .where(MediaInventory.file_category == FileCategory.video)
            .options(selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape))
            .order_by(
                MediaInventory.series_name,
                MediaInventory.season_number,
                MediaInventory.episode_number,
                MediaInventory.local_path,
            )
        ).all()
        rows = []
        for item in items:
            on_tape = has_in_library_verified_copy(item)
            episode = ""
            if item.episode_number is not None:
                season = item.season_number or 0
                episode = f"S{season:02d}E{item.episode_number:02d}"
            rows.append(
                {
                    "id": item.id,
                    "title": item.series_name or Path(item.local_path).stem,
                    "episode": episode,
                    "name": Path(item.local_path).name,
                    "status": item.status.value,
                    "on_tape": on_tape,
                    "can_offload": on_tape and item.status == InventoryStatus.online_backed_up,
                    "can_restore": on_tape and item.status == InventoryStatus.archived,
                }
            )
        return rows


def _offload_ids(app: FastAPI, inventory_ids: list[int]) -> tuple[int, int]:
    offloaded = 0
    already = 0
    with app.state.worker.library_lock:
        with session_scope() as session:
            for inventory_id in inventory_ids:
                item = session.scalars(
                    select(MediaInventory)
                    .where(MediaInventory.id == inventory_id)
                    .options(selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape))
                ).one_or_none()
                if item is None:
                    raise KeyError(inventory_id)
                result = offload_if_on_tape(session, item, app.state.config, app.state.jellyfin)
                if result == "already":
                    already += 1
                else:
                    offloaded += 1
    return offloaded, already


def _video_ids(*statuses: InventoryStatus) -> list[int]:
    with session_scope() as session:
        return list(
            session.scalars(
                select(MediaInventory.id).where(
                    MediaInventory.file_category == FileCategory.video,
                    MediaInventory.status.in_(statuses),
                )
            ).all()
        )


def _restore_ids(app: FastAPI, inventory_ids: list[int], *, strict: bool) -> tuple[int, int, int]:
    queued = 0
    already = 0
    online = 0
    with app.state.worker.library_lock:
        with session_scope() as session:
            for inventory_id in inventory_ids:
                item = session.scalars(
                    select(MediaInventory)
                    .where(MediaInventory.id == inventory_id)
                    .options(selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape))
                ).one_or_none()
                if item is None:
                    raise KeyError(inventory_id)
                result = _queue_restore(session, item, app.state.config, strict=strict)
                if result == "queued":
                    queued += 1
                elif result == "already":
                    already += 1
                elif result == "online":
                    online += 1
    return queued, already, online


def _queue_restore(session, item: MediaInventory, config, *, strict: bool) -> str:
    if item.file_category != FileCategory.video:
        raise JellyTapeError(f"{item.local_path} cannot be restored from this page")
    if not has_in_library_verified_copy(item):
        if strict:
            raise JellyTapeError(f"{item.local_path} has no tape copy to restore")
        return "skipped"
    if item.status == InventoryStatus.online_backed_up:
        return "online"
    if item.status in (InventoryStatus.queued_restore, InventoryStatus.restoring):
        return "already"
    if item.status != InventoryStatus.archived:
        raise JellyTapeError(f"{item.local_path} is {item.status.value}")
    job = enqueue_restore(
        session,
        item,
        priority=1,
        pin_until=pin_for(config.cache.user_restore_pin_hours),
    )
    return "queued" if job is not None else "already"


def _series_names() -> list[str]:
    with session_scope() as session:
        names = session.scalars(
            select(MediaInventory.series_name).where(MediaInventory.series_name.is_not(None)).distinct()
        ).all()
    return sorted({name for name in names if name})


def _manifest_text(app: FastAPI, barcode: str) -> str:
    driver = app.state.driver
    if hasattr(driver, "tape_dir"):
        try:
            path = Path(driver.tape_dir(barcode)) / "TAPE_MANIFEST.txt"
            if path.is_file():
                return path.read_text(encoding="utf-8")
        except Exception:
            pass
    with session_scope() as session:
        tape = session.get(Tape, barcode)
        if tape is None:
            return "This barcode is not in the catalog and has no manifest on disk."
        lines = [
            f"Barcode: {tape.barcode}",
            f"Role: {tape.copy_role.value}",
            f"Status: {tape.status.value}",
            f"In library: {tape.in_library}",
            f"Free space: {tape.free_space_bytes}",
            "",
        ]
        from jellytape.models import MediaTapeLocation

        locations = session.scalars(
            select(MediaTapeLocation).where(MediaTapeLocation.tape_barcode == barcode)
        ).all()
        for location in locations:
            lines.append(f"{location.ltfs_path}  copy {location.copy_number}  verified={location.verified}")
        return "\n".join(lines)


def _safe_return(target: str) -> str:
    if target in {"/", "/tapes"}:
        return target
    return "/tapes"


def _redirect(path: str, *, notice: str = "", error: str = "") -> RedirectResponse:
    if notice:
        return RedirectResponse(f"{path}?notice={quote(notice)}", status_code=303)
    if error:
        return RedirectResponse(f"{path}?error={quote(error)}", status_code=303)
    return RedirectResponse(path, status_code=303)


def _require_standalone(app: FastAPI) -> None:
    if not hasattr(app.state.driver, "confirm_inserted"):
        raise HTTPException(status_code=400, detail="confirm and format are only used in standalone mode")


def register_ui(app: FastAPI) -> None:
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        context = _common(request, app)
        context.update(
            {
                "drives": _drive_rows(app),
                "jobs": _job_rows(),
                "usage": _usage(app),
                "high_water": app.state.config.cache.high_water_mark,
                "disk_path": app.state.config.cache.disk_path,
                **_alert(app),
            }
        )
        return _render(request, "dashboard.html", context)

    @app.get("/tapes", response_class=HTMLResponse)
    def tapes_page(request: Request):
        context = _common(request, app)
        context.update({"tapes": _tape_rows(), "series_names": _series_names(), **_alert(app)})
        return _render(request, "tapes.html", context)

    @app.get("/tapes/{barcode}", response_class=HTMLResponse)
    def tape_manifest(request: Request, barcode: str):
        context = _common(request, app)
        context.update({"barcode": barcode, "manifest": _manifest_text(app, barcode)})
        return _render(request, "manifest.html", context)

    @app.get("/library", response_class=HTMLResponse)
    def library_page(request: Request):
        context = _common(request, app)
        context.update({"items": _library_rows(), "series_names": _series_names()})
        return _render(request, "library.html", context)

    @app.post("/ui/library/{inventory_id}/offload")
    def offload_one(inventory_id: int):
        try:
            offloaded, already = _offload_ids(app, [inventory_id])
        except KeyError:
            return _redirect("/library", error="That file is not in the catalog")
        except JellyTapeError as exc:
            return _redirect("/library", error=str(exc))
        if already and not offloaded:
            return _redirect("/library", notice="Already offloaded. The placeholder is in place.")
        return _redirect("/library", notice="Offloaded. The file now points at the shared placeholder.")

    @app.post("/ui/library/offload-series")
    async def offload_series(request: Request):
        form = await request.form()
        series = str(form.get("series_name") or "").strip()
        if not series:
            return _redirect("/library", error="Choose a show to offload")
        with session_scope() as session:
            ids = list(
                session.scalars(
                    select(MediaInventory.id).where(
                        MediaInventory.file_category == FileCategory.video,
                        MediaInventory.series_name == series,
                        MediaInventory.status == InventoryStatus.online_backed_up,
                    )
                ).all()
            )
        if not ids:
            return _redirect("/library", notice=f"{series} has no online files with a tape copy")
        try:
            offloaded, already = _offload_ids(app, ids)
        except JellyTapeError as exc:
            return _redirect("/library", error=str(exc))
        return _redirect(
            "/library",
            notice=f"Offloaded {offloaded} file(s) from {series}. {already} already had a placeholder.",
        )

    @app.post("/ui/library/{inventory_id}/restore")
    def restore_one(inventory_id: int):
        try:
            queued, already, online = _restore_ids(app, [inventory_id], strict=True)
        except KeyError:
            return _redirect("/library", error="That file is not in the catalog")
        except JellyTapeError as exc:
            return _redirect("/library", error=str(exc))
        if queued:
            return _redirect("/library", notice="Restore queued. The file will be copied back from tape.")
        if already:
            return _redirect("/library", notice="Restore is already queued.")
        if online:
            return _redirect("/library", notice="That file is already on disk.")
        return _redirect("/library", error="That file cannot be restored")

    @app.post("/ui/library/restore-all")
    def restore_all():
        ids = _video_ids(InventoryStatus.archived, InventoryStatus.queued_restore, InventoryStatus.restoring)
        if not ids:
            return _redirect("/library", notice="Nothing is offloaded. There is no placeholder to restore.")
        try:
            queued, already, _online = _restore_ids(app, ids, strict=False)
        except JellyTapeError as exc:
            return _redirect("/library", error=str(exc))
        return _redirect("/library", notice=f"Queued {queued} restore(s). {already} already queued.")

    @app.post("/ui/library/offload-all")
    def offload_all():
        ids = _video_ids(InventoryStatus.online_backed_up)
        if not ids:
            return _redirect("/library", notice="Nothing is online with a tape copy.")
        try:
            offloaded, already = _offload_ids(app, ids)
        except JellyTapeError as exc:
            return _redirect("/library", error=str(exc))
        if not offloaded:
            return _redirect("/library", notice="Nothing is online with a tape copy.")
        return _redirect(
            "/library",
            notice=f"Offloaded {offloaded} file(s). {already} already had a placeholder.",
        )

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        context = _common(request, app)
        context["config"] = app.state.config
        return _render(request, "settings.html", context)

    @app.get("/partials/banner", response_class=HTMLResponse)
    def banner_partial(request: Request):
        return _render(request, "partials/banner.html", _alert(app))

    @app.get("/partials/drives", response_class=HTMLResponse)
    def drives_partial(request: Request):
        return _render(request, "partials/drives.html", {"drives": _drive_rows(app)})

    @app.get("/partials/usage", response_class=HTMLResponse)
    def usage_partial(request: Request):
        return _render(
            request,
            "partials/usage.html",
            {
                "usage": _usage(app),
                "high_water": app.state.config.cache.high_water_mark,
                "disk_path": app.state.config.cache.disk_path,
            },
        )

    @app.get("/partials/jobs", response_class=HTMLResponse)
    def jobs_partial(request: Request):
        return _render(request, "partials/jobs.html", {"jobs": _job_rows()})

    @app.post("/ui/jobs/{job_id}/cancel")
    def cancel_ui(request: Request, job_id: int):
        try:
            with session_scope() as session:
                cancel_job(session, job_id)
        except KeyError:
            return _redirect("/", error="unknown job")
        except RuntimeError as exc:
            if request.headers.get("hx-request"):
                return _render(request, "partials/jobs.html", {"jobs": _job_rows(), "error": str(exc)})
            return _redirect("/", error=str(exc))
        if request.headers.get("hx-request"):
            return _render(request, "partials/jobs.html", {"jobs": _job_rows()})
        return _redirect("/")

    @app.post("/ui/jobs/{job_id}/retry")
    def retry_ui(request: Request, job_id: int):
        try:
            with session_scope() as session:
                retry_job(session, job_id)
        except KeyError:
            return _redirect("/", error="unknown job")
        except RuntimeError as exc:
            if request.headers.get("hx-request"):
                return _render(request, "partials/jobs.html", {"jobs": _job_rows(), "error": str(exc)})
            return _redirect("/", error=str(exc))
        if request.headers.get("hx-request"):
            return _render(request, "partials/jobs.html", {"jobs": _job_rows()})
        return _redirect("/")

    @app.post("/ui/ingest")
    def ingest_ui():
        config = app.state.config
        with session_scope() as session:
            result = ingest_library(session, config, client=app.state.jellyfin)
        return _redirect("/", notice=f"Queued {result.get('jobs_queued', 0)} archive jobs")

    @app.post("/ui/tapes/confirm")
    async def confirm_ui(request: Request):
        try:
            _require_standalone(app)
            form = await request.form()
            barcode = str(form.get("barcode") or "").strip() or None
            mounted = app.state.driver.confirm_inserted(barcode)
        except (DriveError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            return _redirect("/", error=str(detail))
        with session_scope() as session:
            released = release_waiting_jobs(session, mounted)
        return _redirect("/", notice=f"Tape {mounted} confirmed. Requeued {released} job(s).")

    @app.post("/ui/tapes/unmount")
    async def unmount_ui(request: Request):
        form = await request.form()
        target = _safe_return(str(form.get("return_to") or "/tapes"))
        try:
            _require_standalone(app)
            with app.state.worker.library_lock:
                app.state.driver.unmount(0)
        except (DriveError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            return _redirect(target, error=str(detail))
        return _redirect(target, notice="Drive unmounted. The cartridge is still in the drive.")

    @app.post("/ui/tapes/eject")
    async def eject_ui(request: Request):
        form = await request.form()
        target = _safe_return(str(form.get("return_to") or "/tapes"))
        try:
            _require_standalone(app)
            with app.state.worker.library_lock:
                app.state.driver.eject()
        except (DriveError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            return _redirect(target, error=str(detail))
        return _redirect(target, notice="Cartridge ejected.")

    @app.post("/ui/tapes/format")
    async def format_ui(request: Request):
        form = await request.form()
        if str(form.get("confirm_erase") or "") not in {"on", "1", "true", "yes"}:
            return _redirect("/tapes", error="Format erases the cartridge in the drive. Check the box to confirm.")
        try:
            _require_standalone(app)
            barcode = str(form.get("barcode") or "").strip()
            with app.state.worker.library_lock:
                app.state.driver.format_blank(barcode)
                snapshot = app.state.driver.refresh_status()
        except (DriveError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            return _redirect("/tapes", error=str(detail))
        with session_scope() as session:
            apply_sync(session, snapshot, app.state.config, forced_role=None)
        return _redirect("/tapes", notice=f"Formatted {barcode}")

    @app.post("/ui/vault")
    async def vault_ui(request: Request):
        form = await request.form()
        barcodes = [str(value) for value in form.getlist("barcodes") if str(value).strip()]
        if not barcodes:
            return _redirect("/tapes", error="Select at least one tape to vault")
        with session_scope() as session:
            vault_tapes(session, barcodes)
        return _redirect("/tapes", notice="Vaulted " + ", ".join(barcodes))

    @app.post("/ui/rebuild-mirrors")
    def rebuild_ui():
        with session_scope() as session:
            result = plan_mirror_rebuilds(session, app.state.config)
        queued = result.get("queued", result.get("jobs", 0))
        return _redirect("/tapes", notice=f"Mirror rebuild queued {queued} file(s)")

    @app.post("/ui/export")
    async def export_ui(request: Request):
        form = await request.form()
        series = str(form.get("series_name") or "").strip() or None
        raw_codes = str(form.get("target_barcodes") or "").replace(",", " ")
        barcodes = [part.strip() for part in raw_codes.split() if part.strip()]
        if not barcodes:
            return _redirect("/tapes", error="Friend export needs at least one target barcode")
        if not series:
            return _redirect("/tapes", error="Friend export needs a series or movie name")
        try:
            result = app.state.worker.export(series_name=series, inventory_ids=None, target_barcodes=barcodes)
        except Exception as exc:
            return _redirect("/tapes", error=str(exc))
        return _redirect("/tapes", notice=f"Export wrote {result.get('exported', 0)} file(s)")

    @app.post("/ui/sync")
    def sync_ui():
        with app.state.worker.library_lock:
            snapshot = app.state.driver.refresh_status()
        with session_scope() as session:
            result = apply_sync(session, snapshot, app.state.config)
        created = len(result.get("created", []))
        return _redirect("/tapes", notice=f"Sync registered {created} new tape(s)")

    @app.post("/settings")
    async def save_settings(request: Request):
        form = await request.form()
        config = app.state.config
        before = (resolved_changer_mode(config), config.tape.drive_device)
        try:
            _apply_settings(config, form)
        except ValueError as exc:
            context = _common(request, app)
            context["config"] = config
            context["error"] = str(exc)
            return _render(request, "settings.html", context)
        if (resolved_changer_mode(config), config.tape.drive_device) != before:
            driver = build_driver(config)
            app.state.driver = driver
            app.state.worker.attach_driver(driver)
        return _redirect("/settings", notice="Settings saved. Mode and device changes are live.")


def _apply_settings(config, form) -> None:
    mode = str(form.get("changer_mode") or "").strip().lower()
    if mode not in {"dry_run", "standalone", "library"}:
        raise ValueError("changer_mode must be dry_run, standalone, or library")
    config.tape.changer_mode = mode
    config.tape.dry_run = mode == "dry_run"
    config.tape.drive_device = str(form.get("drive_device") or "/dev/nst0").strip() or "/dev/nst0"
    config.tape.changer_device = str(form.get("changer_device") or "/dev/sg0").strip() or "/dev/sg0"
    try:
        config.tape.drive_count = int(str(form.get("drive_count") or "").strip())
        config.tape.redundancy_count = int(str(form.get("redundancy_count") or "").strip())
        config.cache.high_water_mark = float(str(form.get("high_water_mark") or "").strip())
    except ValueError as exc:
        raise ValueError("drive_count, redundancy_count, and high_water_mark must be numbers") from exc
    base_url = str(form.get("jellyfin_base_url") or "").strip()
    if base_url:
        config.jellyfin.base_url = base_url.rstrip("/")
    api_key = str(form.get("jellyfin_api_key") or "").strip()
    if api_key:
        config.jellyfin.api_key = api_key
    config.ntfy_webhook_url = str(form.get("ntfy_webhook_url") or "").strip()
    validate_config(config)
    save_config(config)
