"""Jellyfin webhook: playback restore, season prefetch, and 50% lookahead."""

from __future__ import annotations

import json
import logging
import os

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from jellytape.catalog import OFF_LIMITS, choose_restore_locations, enqueue_restore, pin_for
from jellytape.config import AppConfig
from jellytape.models import FileCategory, InventoryStatus, MediaInventory, MediaTapeLocation, MediaType, Tape
from jellytape.util import utcnow

logger = logging.getLogger(__name__)


def parse_webhook_body(raw: bytes | str) -> dict:
    """Accept a JSON object, including the JSON string the webhook plugin sends."""
    payload = json.loads(raw)
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ValueError("webhook body must be an object")
    return payload


def _event_name(payload: dict) -> str:
    raw = (
        payload.get("NotificationType")
        or payload.get("Event")
        or payload.get("EventName")
        or ""
    )
    return str(raw).replace(" ", "").replace("_", "").lower()


def _progress_percent(payload: dict) -> float | None:
    if payload.get("PlayedPercentage") is not None:
        return float(payload["PlayedPercentage"])
    position = payload.get("PlaybackPositionTicks")
    runtime = payload.get("RunTimeTicks") or payload.get("RuntimeTicks")
    if position is not None and runtime:
        runtime_value = float(runtime)
        if runtime_value > 0:
            return 100.0 * float(position) / runtime_value
    if payload.get("Percent") is not None:
        return float(payload["Percent"])
    if payload.get("PlaybackPosition") is not None and runtime is None:
        value = float(payload["PlaybackPosition"])
        return value * 100.0 if 0 <= value <= 1 else value
    return None


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _same_series(stored: str, jellyfin_name: str) -> bool:
    """Match Jellyfin's title to a folder name when punctuation differs.

    Release folders often append the episode code, so
    ``Marvels.Agent.Carter.S01E01...`` still matches ``Marvel's Agent Carter``.
    """

    def folded(value: str) -> str:
        return "".join(char.lower() for char in value if char.isalnum())

    left, right = folded(stored), folded(jellyfin_name)
    if not left or not right:
        return False
    if left == right:
        return True
    return len(right) >= 10 and left.startswith(right)


def _nested(payload: dict, key: str):
    if payload.get(key) is not None:
        return payload.get(key)
    item = payload.get("Item") or {}
    return item.get(key)


def find_inventory(session: Session, payload: dict) -> MediaInventory | None:
    item_id = _nested(payload, "ItemId") or _nested(payload, "Id")
    if item_id:
        row = session.scalars(
            select(MediaInventory).where(MediaInventory.jellyfin_item_id == str(item_id))
        ).first()
        if row is not None:
            return row
    raw_path = payload.get("Path") or payload.get("ItemPath") or (payload.get("Item") or {}).get("Path")
    if raw_path:
        direct = session.scalars(select(MediaInventory).where(MediaInventory.local_path == str(raw_path))).first()
        if direct is not None:
            return direct
        target = _norm(str(raw_path))
        for row in session.scalars(select(MediaInventory)).all():
            if _norm(row.local_path) == target:
                return row
    series = payload.get("SeriesName") or (payload.get("Item") or {}).get("SeriesName")
    season = payload.get("SeasonNumber")
    if season is None:
        season = payload.get("ParentIndexNumber")
    episode = payload.get("EpisodeNumber")
    if episode is None:
        episode = payload.get("IndexNumber")
    if series and episode is not None:
        query = select(MediaInventory).where(
            MediaInventory.series_name == series,
            MediaInventory.episode_number == int(episode),
            MediaInventory.file_category == FileCategory.video,
        )
        if season is not None:
            query = query.where(MediaInventory.season_number == int(season))
        found = session.scalars(query).first()
        if found is not None:
            return found
        candidates = session.scalars(
            select(MediaInventory).where(
                MediaInventory.episode_number == int(episode),
                MediaInventory.file_category == FileCategory.video,
            )
        ).all()
        for row in candidates:
            if season is not None and row.season_number != int(season):
                continue
            names = [row.series_name or ""]
            names.extend(part for part in str(row.local_path).replace("\\", "/").split("/") if part)
            if any(_same_series(name, str(series)) for name in names):
                return row
    return None


def _later_episodes(session: Session, item: MediaInventory) -> list[MediaInventory]:
    if item.media_type != MediaType.episode or item.episode_number is None:
        return []
    query = (
        select(MediaInventory)
        .where(
            MediaInventory.file_category == FileCategory.video,
            MediaInventory.media_type == MediaType.episode,
            MediaInventory.series_name == item.series_name,
            MediaInventory.season_number == item.season_number,
            MediaInventory.episode_number > item.episode_number,
        )
        .options(selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape))
        .order_by(MediaInventory.episode_number)
    )
    return list(session.scalars(query).all())


def _on_same_tape(item: MediaInventory, barcode: str) -> bool:
    return any(location.verified and location.tape_barcode == barcode for location in item.locations)


def _queue_playback_restore(session: Session, config: AppConfig, item: MediaInventory, actions: list[str]) -> None:
    if item.status != InventoryStatus.archived:
        return
    enqueue_restore(session, item, priority=1, pin_until=pin_for(config.cache.user_restore_pin_hours))
    actions.append("restore:1")
    if item.media_type != MediaType.episode:
        return
    chosen = choose_restore_locations(item)
    if not chosen:
        return
    barcode = chosen[0].tape_barcode
    tape = session.get(Tape, barcode)
    usable = tape is not None and tape.in_library and tape.status not in OFF_LIMITS
    if not usable:
        return
    for episode in _later_episodes(session, item):
        if episode.status != InventoryStatus.archived:
            continue
        if not _on_same_tape(episode, barcode):
            continue
        enqueue_restore(session, episode, priority=3, pin_until=pin_for(config.cache.prefetch_pin_hours))
        actions.append(f"prefetch:{episode.id}")


def handle_webhook(session: Session, config: AppConfig, payload: dict) -> dict:
    event = _event_name(payload)
    item = find_inventory(session, payload)
    if item is None:
        logger.info("webhook %s ignored; item not in inventory", event)
        return {"ignored": True, "reason": "unknown item", "event": event}

    item.last_accessed = utcnow()
    actions: list[str] = []

    if event in {"playbackstart", "playbackstarted"}:
        _queue_playback_restore(session, config, item, actions)
    elif event in {"playbackprogress", "playbackprogresschanged"}:
        if item.status == InventoryStatus.archived:
            _queue_playback_restore(session, config, item, actions)
        percent = _progress_percent(payload)
        threshold = config.cache.progress_threshold
        if (
            percent is not None
            and percent >= threshold
            and item.media_type == MediaType.episode
            and item.episode_number is not None
        ):
            nxt = session.scalars(
                select(MediaInventory)
                .where(
                    MediaInventory.file_category == FileCategory.video,
                    MediaInventory.series_name == item.series_name,
                    MediaInventory.season_number == item.season_number,
                    MediaInventory.episode_number == item.episode_number + 1,
                )
                .options(selectinload(MediaInventory.locations))
            ).first()
            if nxt is not None and nxt.status == InventoryStatus.online_backed_up:
                extended = pin_for(config.cache.extend_online_pin_hours)
                if nxt.pin_until is None or nxt.pin_until < extended:
                    nxt.pin_until = extended
                actions.append(f"extend-pin:{nxt.id}")
            elif nxt is not None and nxt.status in (
                InventoryStatus.archived,
                InventoryStatus.queued_restore,
            ):
                # A season prefetch may already have queued this episode.
                # Crossing 50% promotes that job to the lookahead priority.
                enqueue_restore(
                    session,
                    nxt,
                    priority=2,
                    pin_until=pin_for(config.cache.lookahead_pin_hours),
                )
                actions.append(f"lookahead:{nxt.id}")

    return {
        "ignored": False,
        "event": event,
        "inventory_id": item.id,
        "actions": actions,
    }
