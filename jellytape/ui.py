"""Jinja2 pages for the local operator console."""

from __future__ import annotations

import logging
import os
import signal
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from jellytape.catalog import (
    apply_sync,
    cancel_job,
    enqueue_restore,
    estimate_tapes,
    plan_tape_layout,
    has_in_library_verified_copy,
    pin_for,
    plan_mirror_rebuilds,
    release_waiting_jobs,
    retry_job,
    vault_tapes,
    verified_copy_numbers,
)
from jellytape.config import DriveConfig, resolved_changer_mode, save_config, validate_config
from jellytape.db import session_scope
from jellytape.errors import DriveError, JellyTapeError
from jellytape.eviction import disk_usage_percent, offload_if_on_tape
from jellytape.webhooks import extra_restores
from jellytape.ingest import ingest_library, queue_missing_backups, queue_planned_backup, scan_files
from jellytape.models import (
    FileCategory,
    InventoryStatus,
    Job,
    JobStatus,
    MediaInventory,
    MediaTapeLocation,
    MediaType,
    Tape,
)
from jellytape.tape_driver import build_driver

_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
logger = logging.getLogger(__name__)
_scan_guard = threading.Lock()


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
    elif path.startswith("/help"):
        active = "help"
    else:
        active = "dashboard"
    return {
        "active": active,
        "changer_mode": resolved_changer_mode(app.state.config),
        "notice": request.query_params.get("notice", ""),
        "error": request.query_params.get("error", ""),
        "restarting": request.query_params.get("restarting") == "1",
    }


def _usage(app: FastAPI) -> float:
    try:
        value = disk_usage_percent(app.state.config.cache.disk_path)
    except OSError:
        value = 0.0
    return max(0.0, min(100.0, value))


def _loaded_barcode(app: FastAPI) -> str | None:
    driver = app.state.driver
    current = getattr(driver, "current_label", None)
    if current is None:
        return None
    try:
        return current()
    except Exception:
        logger.exception("could not read the loaded tape barcode")
        return None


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
    loaded = _loaded_barcode(app)
    if barcode and loaded == barcode:
        return {"alert": "", "barcode": barcode}
    return {"alert": alert or "", "barcode": barcode or ""}


def _drive_rows(app: FastAPI) -> list[dict]:
    try:
        snapshot = app.state.driver.refresh_status()
    except Exception as exc:
        return [{"index": "—", "barcode": None, "error": str(exc)}]
    if not snapshot.drives:
        return [{"index": 0, "barcode": None, "error": ""}]
    return [{"index": drive.index, "barcode": drive.barcode, "error": ""} for drive in snapshot.drives]


def _pending_count() -> int:
    with session_scope() as session:
        return int(
            session.scalar(select(func.count()).select_from(Job).where(Job.status == JobStatus.pending)) or 0
        )


def _jobs_context() -> dict:
    return {"jobs": _job_rows(), "pending_count": _pending_count()}


def _job_rows() -> list[dict]:
    with session_scope() as session:
        active = session.scalars(
            select(Job)
            .where(Job.status.in_((JobStatus.processing, JobStatus.waiting_for_tape)))
            .options(selectinload(Job.inventory))
            .order_by(Job.updated_at.desc(), Job.id.desc())
        ).all()
        upcoming = session.scalars(
            select(Job)
            .where(Job.status == JobStatus.pending)
            .options(selectinload(Job.inventory))
            .order_by(Job.priority, Job.created_at, Job.id)
            .limit(40)
        ).all()
        recent = session.scalars(
            select(Job)
            .where(Job.status.in_((JobStatus.completed, JobStatus.failed)))
            .options(selectinload(Job.inventory))
            .order_by(Job.updated_at.desc(), Job.id.desc())
            .limit(20)
        ).all()
        seen: set[int] = set()
        jobs = []
        for job in [*active, *upcoming, *recent]:
            if job.id in seen:
                continue
            seen.add(job.id)
            jobs.append(job)
        rows = []
        for job in jobs:
            path = job.inventory.local_path if job.inventory is not None else ""
            stamp = job.updated_at or job.created_at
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


def _library_rows(redundancy: int = 1) -> list[dict]:
    with session_scope() as session:
        return _file_rows(session, [item.id for item in _video_records(session)], redundancy)


def _filter_scope(videos, roots, root: str, group: str, letter: str, series: str, season: str) -> list[MediaInventory]:
    root_path = root or None
    chosen = [item for item in videos if (_matched_root(item.local_path, roots) or "") == root]
    if series:
        chosen = [item for item in chosen if _series_label(item, root_path) == series]
    if season:
        wanted = None if season == "none" else int(season)
        chosen = [item for item in chosen if item.season_number == wanted]
    elif letter and group == "movies":
        chosen = [
            item
            for item in chosen
            if item.media_type != MediaType.episode and _letter(_movie_title(item, root_path)) == letter
        ]
    elif letter and group == "shows":
        chosen = [
            item
            for item in chosen
            if item.media_type == MediaType.episode and _letter(_series_label(item, root_path)) == letter
        ]
    return chosen


def _scope_ids(app: FastAPI, root: str, group: str, letter: str, series: str, season: str) -> list[int]:
    roots = list(app.state.config.jellyfin.library_paths)
    with session_scope() as session:
        return [item.id for item in _filter_scope(_video_records(session), roots, root, group, letter, series, season)]


def _video_records(session) -> list[MediaInventory]:
    return list(
        session.scalars(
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
    )


def _needs_backup(item: MediaInventory, redundancy: int) -> bool:
    if item.status not in (InventoryStatus.unbacked, InventoryStatus.online_backed_up):
        return False
    return len(verified_copy_numbers(item)) < redundancy


def _row_action(item: MediaInventory, redundancy: int) -> str | None:
    """One next step: backup, then offload, then restore."""
    if _needs_backup(item, redundancy):
        return "backup"
    if item.status == InventoryStatus.online_backed_up and has_in_library_verified_copy(item):
        return "offload"
    if item.status == InventoryStatus.archived and has_in_library_verified_copy(item):
        return "restore"
    return None


def _group_action(items: list[MediaInventory], redundancy: int) -> str | None:
    found = {_row_action(item, redundancy) for item in items}
    for name in ("backup", "offload", "restore"):
        if name in found:
            return name
    return None


def _file_row(item: MediaInventory, redundancy: int) -> dict:
    on_tape = has_in_library_verified_copy(item)
    episode = ""
    if item.episode_number is not None:
        season = item.season_number or 0
        episode = f"S{season:02d}E{item.episode_number:02d}"
    return {
        "type": "file",
        "id": item.id,
        "title": item.series_name or Path(item.local_path).stem,
        "episode": episode,
        "name": Path(item.local_path).name,
        "status": item.status.value,
        "on_tape": on_tape,
        "action": _row_action(item, redundancy),
        "kept": bool(item.never_evict),
    }


def _file_rows(session, ids: list[int], redundancy: int) -> list[dict]:
    if not ids:
        return []
    items = session.scalars(
        select(MediaInventory)
        .where(MediaInventory.id.in_(ids))
        .options(selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape))
    ).all()
    order = {item_id: index for index, item_id in enumerate(ids)}
    return [_file_row(item, redundancy) for item in sorted(items, key=lambda item: order.get(item.id, 0))]


def _matched_root(path: str, roots: list[str]) -> str | None:
    normal = os.path.normcase(os.path.normpath(path))
    best = None
    best_len = -1
    for root in roots:
        normal_root = os.path.normcase(os.path.normpath(root))
        if normal == normal_root or normal.startswith(normal_root + os.sep):
            if len(normal_root) > best_len:
                best = root
                best_len = len(normal_root)
    return best


def _letter(label: str) -> str:
    for char in label:
        if char.isalnum():
            return char.upper()
    return "#"


def _series_label(item: MediaInventory, root: str | None) -> str:
    if item.series_name:
        return item.series_name
    if root:
        try:
            relative = Path(item.local_path).resolve().relative_to(Path(root).resolve())
            if relative.parts:
                return relative.parts[0]
        except ValueError:
            pass
    return Path(item.local_path).parent.name or Path(item.local_path).stem


def _movie_title(item: MediaInventory, root: str | None) -> str:
    parent = Path(item.local_path).parent
    if root and os.path.normcase(os.path.normpath(str(parent))) != os.path.normcase(os.path.normpath(root)):
        return parent.name
    return Path(item.local_path).stem


def _branch(label: str, items: list[MediaInventory], redundancy: int, **query) -> dict:
    return {
        "type": "branch",
        "label": label,
        "count": len(items),
        "action": _group_action(items, redundancy),
        "kept": bool(items) and all(item.never_evict for item in items),
        "query": urlencode({key: value for key, value in query.items() if value is not None}),
    }


def _library_roots(app: FastAPI) -> list[dict]:
    roots = list(app.state.config.jellyfin.library_paths)
    redundancy = app.state.config.tape.redundancy_count
    with session_scope() as session:
        videos = _video_records(session)
    groups: dict[str, list[MediaInventory]] = {root: [] for root in roots}
    labels: dict[str, str] = {root: (Path(root).name or root) for root in roots}
    for item in videos:
        matched = _matched_root(item.local_path, roots)
        key = matched or ""
        groups.setdefault(key, []).append(item)
        labels[key] = Path(matched).name if matched else "Other"
    nodes = []
    for key, items in sorted(groups.items(), key=lambda pair: labels[pair[0]].lower()):
        nodes.append(_branch(labels[key], items, redundancy, root=key))
    return nodes


def _library_children(app: FastAPI, root: str, group: str, letter: str, series: str, season: str) -> list[dict]:
    roots = list(app.state.config.jellyfin.library_paths)
    redundancy = app.state.config.tape.redundancy_count
    with session_scope() as session:
        videos = [
            item
            for item in _video_records(session)
            if (_matched_root(item.local_path, roots) or "") == root
        ]
        if not videos:
            return []
        if series:
            videos = [item for item in videos if _series_label(item, root or None) == series]
            if season:
                wanted = None if season == "none" else int(season)
                videos = [item for item in videos if item.season_number == wanted]
                ordered = sorted(videos, key=lambda item: (item.episode_number is None, item.episode_number or 0, item.id))
                return _file_rows(session, [item.id for item in ordered], redundancy)
            seasons: dict[str, list[MediaInventory]] = {}
            for item in videos:
                key = "none" if item.season_number is None else str(item.season_number)
                seasons.setdefault(key, []).append(item)
            if len(seasons) == 1 and "none" in seasons:
                ordered = sorted(videos, key=lambda item: (item.episode_number is None, item.episode_number or 0, item.id))
                return _file_rows(session, [item.id for item in ordered], redundancy)
            nodes = []
            for key, items in sorted(seasons.items(), key=lambda pair: (pair[0] == "none", int(pair[0]) if pair[0] != "none" else 0)):
                label = "Episodes" if key == "none" else f"Season {int(key)}"
                nodes.append(_branch(label, items, redundancy, root=root, series=series, season=key))
            return nodes
        if letter:
            if group == "movies":
                chosen = [item for item in videos if item.media_type != MediaType.episode and _letter(_movie_title(item, root or None)) == letter]
                chosen.sort(key=lambda item: _movie_title(item, root or None).lower())
                return _file_rows(session, [item.id for item in chosen], redundancy)
            chosen_series: dict[str, list[MediaInventory]] = {}
            for item in videos:
                if item.media_type != MediaType.episode:
                    continue
                label = _series_label(item, root or None)
                if _letter(label) == letter:
                    chosen_series.setdefault(label, []).append(item)
            return [
                _branch(label, items, redundancy, root=root, series=label)
                for label, items in sorted(chosen_series.items(), key=lambda pair: pair[0].lower())
            ]
        episodes = [item for item in videos if item.media_type == MediaType.episode]
        movies = [item for item in videos if item.media_type != MediaType.episode]
        nodes = []
        if episodes:
            grouped: dict[str, list[MediaInventory]] = {}
            for item in episodes:
                grouped.setdefault(_series_label(item, root or None), []).append(item)
            if len(grouped) == 1 and not movies:
                only = next(iter(grouped))
                seasons: dict[str, list[MediaInventory]] = {}
                for item in grouped[only]:
                    key = "none" if item.season_number is None else str(item.season_number)
                    seasons.setdefault(key, []).append(item)
                if len(seasons) == 1 and "none" in seasons:
                    ordered = sorted(grouped[only], key=lambda item: (item.episode_number is None, item.episode_number or 0, item.id))
                    return _file_rows(session, [item.id for item in ordered], redundancy)
                return [
                    _branch("Episodes" if key == "none" else f"Season {int(key)}", items, redundancy, root=root, series=only, season=key)
                    for key, items in sorted(seasons.items(), key=lambda pair: (pair[0] == "none", int(pair[0]) if pair[0] != "none" else 0))
                ]
            if len(grouped) > 40:
                letters: dict[str, list[MediaInventory]] = {}
                for label, items in grouped.items():
                    letters.setdefault(_letter(label), []).extend(items)
                nodes.extend(
                    _branch(key, items, redundancy, root=root, group="shows", letter=key)
                    for key, items in sorted(letters.items())
                )
            else:
                nodes.extend(
                    _branch(label, items, redundancy, root=root, series=label)
                    for label, items in sorted(grouped.items(), key=lambda pair: pair[0].lower())
                )
        if movies:
            if len(movies) > 40:
                letters: dict[str, list[MediaInventory]] = {}
                for item in movies:
                    letters.setdefault(_letter(_movie_title(item, root or None)), []).append(item)
                nodes.extend(
                    _branch(key, items, redundancy, root=root, group="movies", letter=key)
                    for key, items in sorted(letters.items())
                )
            else:
                movies.sort(key=lambda item: _movie_title(item, root or None).lower())
                nodes.extend(_file_rows(session, [item.id for item in movies], redundancy))
        return nodes


def _library_search(app: FastAPI, query: str) -> list[dict]:
    needle = query.casefold()
    redundancy = app.state.config.tape.redundancy_count
    with session_scope() as session:
        matched = []
        for item in _video_records(session):
            haystack = " ".join(
                part
                for part in (
                    item.series_name or "",
                    Path(item.local_path).name,
                    str(item.local_path),
                )
            ).casefold()
            if needle in haystack:
                matched.append(item.id)
            if len(matched) >= 100:
                break
        return _file_rows(session, matched, redundancy)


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


def _offload_lenient(app: FastAPI, inventory_ids: list[int]) -> tuple[int, int, int]:
    offloaded = 0
    already = 0
    skipped = 0
    with app.state.worker.library_lock:
        with session_scope() as session:
            for inventory_id in inventory_ids:
                item = session.scalars(
                    select(MediaInventory)
                    .where(MediaInventory.id == inventory_id)
                    .options(selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape))
                ).one_or_none()
                if item is None:
                    skipped += 1
                    continue
                try:
                    result = offload_if_on_tape(session, item, app.state.config, app.state.jellyfin)
                except JellyTapeError:
                    skipped += 1
                    continue
                if result == "already":
                    already += 1
                else:
                    offloaded += 1
    return offloaded, already, skipped


def _set_keep(app: FastAPI, inventory_ids: list[int], keep: bool) -> int:
    if not inventory_ids:
        return 0
    with session_scope() as session:
        items = session.scalars(
            select(MediaInventory).where(
                MediaInventory.id.in_(inventory_ids),
                MediaInventory.file_category == FileCategory.video,
            )
        ).all()
        for item in items:
            item.never_evict = keep
        return len(items)


def _tape_estimate(app: FastAPI) -> dict:
    with session_scope() as session:
        raw = estimate_tapes(session, app.state.config)
    return {
        "library": _human(raw["library_bytes"]),
        "stored": _human(raw["stored_bytes"]),
        "remaining": _human(raw["remaining_bytes"]),
        "free": _human(raw["free_bytes"]),
        "usable": _human(raw["usable_bytes"]),
        "redundancy": raw["redundancy"],
        "extra_tapes": raw["extra_tapes"],
        "total_tapes": raw["total_tapes"],
        "too_big": raw["too_big"],
        "buffer": _human(app.state.config.tape.safety_buffer_bytes),
    }


def _plan_tape(app: FastAPI, number: int) -> dict | None:
    plan = getattr(app.state, "tape_plan", None) or {}
    for tape in plan.get("tapes") or []:
        if int(tape.get("number") or 0) == number:
            return tape
    return None


def _barcode_text(value: str) -> str:
    barcode = value.strip()
    serial = "".join(char for char in barcode if char.isalnum())
    if len(serial) < 6:
        raise ValueError("A barcode needs at least 6 letters or digits.")
    return barcode


def _tapes_with_files(app: FastAPI) -> list[dict]:
    capacity = app.state.config.tape.capacity_bytes
    with session_scope() as session:
        used = set(session.scalars(select(MediaTapeLocation.tape_barcode).distinct()).all())
        rows = []
        for tape in session.scalars(select(Tape).order_by(Tape.barcode)).all():
            if tape.barcode not in used and int(tape.free_space_bytes) >= capacity:
                continue
            rows.append(
                {
                    "barcode": tape.barcode,
                    "free": _human(int(tape.free_space_bytes)),
                    "free_bytes": int(tape.free_space_bytes),
                    "role": tape.copy_role.value,
                    "in_library": bool(tape.in_library),
                }
            )
        return rows


def _span_label(entry: dict) -> str:
    start = entry.get("start")
    end = entry.get("end")
    if not start:
        return ""
    if entry.get("count", 1) > 1 and end and end != start:
        return f"{start}–{end}"
    return start


def _present_plan(raw: dict) -> dict:
    usable = int(raw.get("usable") or 0)
    tapes = []
    for tape in raw.get("tapes") or []:
        used = int(tape["used"])
        shows = []
        movies = []
        for entry in tape["entries"]:
            shown = {
                "name": entry["name"],
                "size": _human(int(entry["size"])),
                "count": entry.get("count") or 1,
                "span": _span_label(entry),
            }
            if entry["kind"] == "movie":
                movies.append(shown)
            else:
                shows.append(shown)
        movie_bytes = sum(int(entry["size"]) for entry in tape["entries"] if entry["kind"] == "movie")
        inventory_ids: list[int] = []
        seen: set[int] = set()
        for entry in tape["entries"]:
            for item_id in entry.get("ids") or []:
                if item_id in seen:
                    continue
                seen.add(item_id)
                inventory_ids.append(item_id)
        tapes.append(
            {
                "number": tape["number"],
                "used": _human(used),
                "used_bytes": used,
                "free": _human(max(0, usable - used)),
                "percent": round(100 * used / usable) if usable else 0,
                "shows": shows,
                "movies": movies,
                "movie_count": len(movies),
                "movie_size": _human(movie_bytes),
                "inventory_ids": inventory_ids,
            }
        )
    balanced = bool(raw.get("balanced"))
    return {
        "usable": _human(usable),
        "buffer": _human(int(raw.get("buffer") or 0)),
        "tape_count": raw.get("tape_count") or 0,
        "balanced": balanced,
        "mode_label": "Balanced" if balanced else "Maximum space save",
        "tapes": tapes,
        "too_big": [{"name": item["name"], "size": _human(int(item["size"]))} for item in raw.get("too_big") or []],
    }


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


def _restore_ids(app: FastAPI, inventory_ids: list[int], *, strict: bool, expand: bool = False) -> tuple[int, int, int]:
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
                if expand and result in {"queued", "already"}:
                    for extra in extra_restores(session, app.state.config, item):
                        extra_result = _queue_restore(session, extra, app.state.config, strict=False)
                        if extra_result == "queued":
                            queued += 1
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
    if target in {"/", "/library", "/tapes"}:
        return target
    return "/tapes"


def _scan_state(app: FastAPI) -> dict:
    state = getattr(app.state, "library_scan", None)
    if state is None:
        state = {"running": False, "result": None, "error": None, "thread": None}
        app.state.library_scan = state
    return state


def _library_scan(app: FastAPI) -> None:
    state = _scan_state(app)
    try:
        problems: list[str] = []
        paths = scan_files(app.state.config.jellyfin.library_paths, problems)
        client = app.state.jellyfin
        items: list[dict] | None = None
        if client is not None and client.enabled:
            try:
                items = client.list_media()
            except Exception:
                logger.exception("jellyfin library query failed during rescan")
                items = []
                problems.append("Jellyfin could not be queried. File dates were used instead.")
        with session_scope() as session:
            result = ingest_library(
                session,
                app.state.config,
                jellyfin_items=items,
                client=client,
                paths=paths,
                problems=problems,
            )
        state["result"] = result
        state["error"] = None
    except Exception as exc:
        logger.exception("library rescan failed")
        state["error"] = str(exc)
    finally:
        state["running"] = False


def _start_library_scan(app: FastAPI) -> str:
    state = _scan_state(app)
    with _scan_guard:
        if state["running"]:
            return "already"
        state["running"] = True
        state["error"] = None
        thread = threading.Thread(target=_library_scan, args=(app,), name="jellytape-scan", daemon=True)
        state["thread"] = thread
        thread.start()
    return "started"


def _redirect(path: str, *, notice: str = "", error: str = "", restarting: bool = False) -> RedirectResponse:
    parts = []
    if notice:
        parts.append(f"notice={quote(notice)}")
    if error:
        parts.append(f"error={quote(error)}")
    if restarting:
        parts.append("restarting=1")
    if not parts:
        return RedirectResponse(path, status_code=303)
    return RedirectResponse(f"{path}?{'&'.join(parts)}", status_code=303)


def _schedule_restart(delay: float = 2.0) -> None:
    """Stop this process so systemd starts it again with the saved config."""

    def _stop() -> None:
        time.sleep(delay)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_stop, daemon=True, name="jellytape-restart").start()


def _library_paths_from_form(form, config) -> list[str]:
    base = Path(config.config_path).parent if config.config_path else Path.cwd()
    paths: list[str] = []
    seen: set[str] = set()
    for raw in form.getlist("library_paths"):
        text = str(raw).strip()
        if not text:
            continue
        path = Path(text)
        resolved = path.resolve() if path.is_absolute() else (base / path).resolve()
        key = os.path.normcase(os.path.normpath(str(resolved)))
        if key in seen:
            continue
        seen.add(key)
        paths.append(str(resolved))
    return paths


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
                **_jobs_context(),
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
        context.update(
            {
                "tapes": _tape_rows(),
                "series_names": _series_names(),
                "estimate": _tape_estimate(app),
                "plan": getattr(app.state, "tape_plan", None),
                **_alert(app),
            }
        )
        return _render(request, "tapes.html", context)

    @app.get("/tapes/{barcode}", response_class=HTMLResponse)
    def tape_manifest(request: Request, barcode: str):
        context = _common(request, app)
        context.update({"barcode": barcode, "manifest": _manifest_text(app, barcode)})
        return _render(request, "manifest.html", context)

    @app.get("/library", response_class=HTMLResponse)
    def library_page(request: Request, q: str = ""):
        query = q.strip()
        context = _common(request, app)
        context.update(
            {
                "query": query,
                "nodes": _library_search(app, query) if query else _library_roots(app),
                "series_names": _series_names(),
                "scan": _scan_state(app),
            }
        )
        return _render(request, "library.html", context)

    @app.get("/ui/library/node", response_class=HTMLResponse)
    def library_node(
        request: Request,
        root: str = "",
        group: str = "",
        letter: str = "",
        series: str = "",
        season: str = "",
    ):
        nodes = _library_children(app, root, group, letter, series, season)
        return _render(request, "partials/library_node.html", {"nodes": nodes})

    @app.post("/ui/library/group/restore")
    def restore_group(root: str = "", group: str = "", letter: str = "", series: str = "", season: str = ""):
        ids = _scope_ids(app, root, group, letter, series, season)
        queued, already, online = _restore_ids(app, ids, strict=False, expand=False)
        return _redirect(
            "/library",
            notice=f"Queued {queued} restore(s) in this folder. {already} already queued. {online} already on disk.",
        )

    @app.post("/ui/library/group/offload")
    def offload_group(root: str = "", group: str = "", letter: str = "", series: str = "", season: str = ""):
        ids = _scope_ids(app, root, group, letter, series, season)
        offloaded, already, skipped = _offload_lenient(app, ids)
        return _redirect(
            "/library",
            notice=f"Offloaded {offloaded} file(s) in this folder. {already} already offloaded. {skipped} left on disk.",
        )

    @app.post("/ui/library/group/backup")
    def backup_group(root: str = "", group: str = "", letter: str = "", series: str = "", season: str = ""):
        ids = _scope_ids(app, root, group, letter, series, season)
        with session_scope() as session:
            queued = queue_missing_backups(session, app.state.config, inventory_ids=ids)
        return _redirect("/library", notice=f"Queued {queued} backup(s) for this folder.")

    @app.post("/ui/library/group/keep")
    def keep_group(
        root: str = "",
        group: str = "",
        letter: str = "",
        series: str = "",
        season: str = "",
        keep: str = "1",
    ):
        flag = keep in {"1", "on", "true", "yes"}
        changed = _set_keep(app, _scope_ids(app, root, group, letter, series, season), flag)
        if flag:
            return _redirect("/library", notice=f"{changed} video(s) will stay on disk and will not be auto-offloaded.")
        return _redirect("/library", notice=f"{changed} video(s) can be auto-offloaded again.")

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

    @app.post("/ui/library/{inventory_id}/backup")
    def backup_one(inventory_id: int):
        with session_scope() as session:
            queued = queue_missing_backups(session, app.state.config, inventory_ids=[inventory_id])
        if not queued:
            return _redirect("/library", notice="That file is already backed up or a backup is already queued.")
        return _redirect("/library", notice="Backup queued. The file will be copied to tape.")

    @app.post("/ui/library/{inventory_id}/keep")
    def keep_one(inventory_id: int, keep: str = "1"):
        flag = keep in {"1", "on", "true", "yes"}
        changed = _set_keep(app, [inventory_id], flag)
        if not changed:
            return _redirect("/library", error="That file is not in the catalog")
        if flag:
            return _redirect("/library", notice="This video will stay on disk and will not be auto-offloaded.")
        return _redirect("/library", notice="This video can be auto-offloaded again.")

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
            queued, already, online = _restore_ids(app, [inventory_id], strict=True, expand=True)
        except KeyError:
            return _redirect("/library", error="That file is not in the catalog")
        except JellyTapeError as exc:
            return _redirect("/library", error=str(exc))
        if queued:
            extra = f" {queued - 1} more from this {app.state.config.cache.restore_scope} queued with it." if queued > 1 else ""
            return _redirect("/library", notice=f"Restore queued. The file will be copied back from tape.{extra}")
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

    @app.get("/help", response_class=HTMLResponse)
    def help_page(request: Request):
        return _render(request, "help.html", _common(request, app))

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
        return _render(request, "partials/jobs.html", _jobs_context())

    @app.post("/ui/jobs/{job_id}/cancel")
    def cancel_ui(request: Request, job_id: int):
        try:
            with session_scope() as session:
                cancel_job(session, job_id)
        except KeyError:
            return _redirect("/", error="unknown job")
        except RuntimeError as exc:
            if request.headers.get("hx-request"):
                return _render(request, "partials/jobs.html", {**_jobs_context(), "error": str(exc)})
            return _redirect("/", error=str(exc))
        if request.headers.get("hx-request"):
            return _render(request, "partials/jobs.html", _jobs_context())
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
                return _render(request, "partials/jobs.html", {**_jobs_context(), "error": str(exc)})
            return _redirect("/", error=str(exc))
        if request.headers.get("hx-request"):
            return _render(request, "partials/jobs.html", _jobs_context())
        return _redirect("/")

    @app.post("/ui/ingest")
    async def ingest_ui(request: Request):
        form = await request.form()
        target = _safe_return(str(form.get("return_to") or "/"))
        if _start_library_scan(app) == "already":
            return _redirect(target, notice="A rescan is already running. Refresh Library when it finishes.")
        return _redirect(
            target,
            notice="Rescan started. It keeps going if you leave this page. Refresh Library to see the new files.",
        )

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

    @app.post("/ui/tapes/plan")
    async def plan_tapes(request: Request):
        form = await request.form()
        balanced = str(form.get("mode") or "") == "balanced"
        with session_scope() as session:
            raw = plan_tape_layout(session, app.state.config, balanced=balanced)
        app.state.tape_plan = _present_plan(raw)
        count = raw.get("tape_count") or 0
        noun = "tape" if count == 1 else "tapes"
        if balanced:
            notice = (
                f"Balanced plan uses {count} {noun} and leaves spare room on each cartridge "
                "for subtitles and files added later."
            )
        else:
            notice = (
                f"Maximum space save uses {count} {noun}. "
                "Cartridges are filled up to the safety buffer."
            )
        return _redirect("/tapes", notice=notice)

    @app.get("/tapes/plan/{number}/backup", response_class=HTMLResponse)
    def plan_backup_page(request: Request, number: int):
        tape = _plan_tape(app, number)
        if tape is None:
            return _redirect("/tapes", error="Generate a packing plan, then choose Backup on that cartridge.")
        context = _common(request, app)
        context.update(
            {
                "number": number,
                "tape": tape,
                "existing": _tapes_with_files(app),
                "buffer": _human(app.state.config.tape.safety_buffer_bytes),
                **_alert(app),
            }
        )
        return _render(request, "tape_backup.html", context)

    @app.post("/ui/tapes/plan/{number}/backup")
    async def plan_backup(request: Request, number: int):
        tape = _plan_tape(app, number)
        if tape is None:
            return _redirect("/tapes", error="Generate a packing plan, then choose Backup on that cartridge.")
        form = await request.form()
        destination = str(form.get("destination") or "")
        existing = {row["barcode"]: row for row in _tapes_with_files(app)}
        try:
            if destination.startswith("existing:"):
                barcode = destination.split(":", 1)[1]
                if barcode not in existing:
                    raise ValueError("Choose the cartridge that already has files, or a new tape.")
            elif destination == "new":
                barcode = _barcode_text(str(form.get("new_barcode") or ""))
                if barcode in existing:
                    raise ValueError(f"{barcode} already has files. Choose it in the list above.")
            else:
                raise ValueError("Choose the cartridge that already has files, or a new tape.")
        except ValueError as exc:
            return _redirect(f"/tapes/plan/{number}/backup", error=str(exc))
        with session_scope() as session:
            queued = queue_planned_backup(session, app.state.config, tape.get("inventory_ids") or [], barcode)
        if not queued:
            return _redirect("/tapes", notice=f"Tape {number} is already backed up or a backup is already queued.")
        return _redirect(
            "/tapes",
            notice=f"Queued {queued} backup(s) from plan tape {number} onto {barcode}.",
        )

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
        before = (
            resolved_changer_mode(config),
            config.tape.drive_device,
            config.tape.drives[0].mount_point if config.tape.drives else "",
        )
        try:
            _apply_settings(config, form)
        except (ValueError, OSError) as exc:
            context = _common(request, app)
            context["config"] = config
            context["error"] = str(exc)
            return _render(request, "settings.html", context)
        restart = str(form.get("action") or "") == "restart"
        if restart:
            _schedule_restart()
            return _redirect(
                "/settings",
                notice="Settings saved. JellyTape is restarting and this page will reload.",
                restarting=True,
            )
        current = (
            resolved_changer_mode(config),
            config.tape.drive_device,
            config.tape.drives[0].mount_point if config.tape.drives else "",
        )
        if current != before:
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
        config.cache.idle_offload_months = int(str(form.get("idle_offload_months") or "0").strip() or "0")
    except ValueError as exc:
        raise ValueError("drive_count, redundancy_count, high_water_mark, and offload months must be numbers") from exc
    if form.get("mount_point") is not None:
        mount = str(form.get("mount_point") or "").strip()
        if not mount:
            raise ValueError("Tape mount is required")
        if not config.tape.drives:
            config.tape.drives = [DriveConfig(device=config.tape.drive_device, mount_point=mount)]
        config.tape.drives[0].mount_point = mount
    if form.get("mount_point_2") is not None and config.tape.drive_count > 1:
        second = str(form.get("mount_point_2") or "").strip()
        if not second:
            raise ValueError("Second tape mount is required")
        if len(config.tape.drives) < 2:
            config.tape.drives.append(DriveConfig(device="/dev/nst1", mount_point=second))
        config.tape.drives[1].mount_point = second
    scope = str(form.get("restore_scope") or "season").strip().lower()
    if scope not in {"episode", "season", "series"}:
        raise ValueError("restore_scope must be episode, season, or series")
    config.cache.restore_scope = scope
    base_url = str(form.get("jellyfin_base_url") or "").strip()
    if base_url:
        config.jellyfin.base_url = base_url.rstrip("/")
    api_key = str(form.get("jellyfin_api_key") or "").strip()
    if api_key:
        config.jellyfin.api_key = api_key
    config.ntfy_webhook_url = str(form.get("ntfy_webhook_url") or "").strip()
    if str(form.get("library_paths_form") or "") == "1":
        config.jellyfin.library_paths = _library_paths_from_form(form, config)
    validate_config(config)
    save_config(config)
