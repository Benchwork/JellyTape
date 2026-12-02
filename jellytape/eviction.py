"""Evict backed-up videos when the media disk crosses the high-water mark.

Sidecars stay on disk (``never_evict``). A video is eligible only when every
required copy is verified and at least one verified copy is still in the library.
"""

from __future__ import annotations

import logging
import shutil
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from jellytape.catalog import has_in_library_verified_copy, verified_copy_numbers
from jellytape.config import AppConfig
from jellytape.errors import JellyTapeError
from jellytape.jellyfin_client import JellyfinClient
from jellytape.models import FileCategory, InventoryStatus, MediaInventory, MediaTapeLocation
from jellytape.placeholders import apply_tape_badge, install_placeholder
from jellytape.util import utcnow

logger = logging.getLogger(__name__)


def disk_usage_percent(path: str) -> float:
    usage = shutil.disk_usage(path)
    if usage.total <= 0:
        return 0.0
    return 100.0 * usage.used / usage.total


def next_eviction_candidate(session: Session, redundancy: int) -> MediaInventory | None:
    items = session.scalars(
        select(MediaInventory)
        .where(
            MediaInventory.never_evict.is_(False),
            MediaInventory.file_category == FileCategory.video,
            MediaInventory.status == InventoryStatus.online_backed_up,
        )
        .options(selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape))
    ).all()
    now = utcnow()
    eligible: list[MediaInventory] = []
    for item in items:
        if item.pin_until is not None and item.pin_until > now:
            continue
        if len(verified_copy_numbers(item)) < redundancy:
            continue
        if not has_in_library_verified_copy(item):
            continue
        eligible.append(item)
    eligible.sort(key=lambda item: (item.last_accessed or item.created_at, item.created_at, item.id))
    return eligible[0] if eligible else None


def evict_one(session: Session, item: MediaInventory, config: AppConfig, client: JellyfinClient | None) -> None:
    path = Path(item.local_path)
    item.status = InventoryStatus.archived
    session.flush()
    try:
        install_placeholder(path, "This video is being retrieved from tape.", config)
    except Exception:
        item.status = InventoryStatus.online_backed_up
        raise
    try:
        apply_tape_badge(item, config)
    except Exception:
        logger.exception("could not badge poster for inventory %s", item.id)
    if client is not None and item.jellyfin_item_id:
        try:
            client.refresh_item(item.jellyfin_item_id)
        except Exception:
            logger.exception("jellyfin refresh failed for %s", item.jellyfin_item_id)
    logger.info("evicted %s", item.local_path)


def offload_if_on_tape(
    session: Session,
    item: MediaInventory,
    config: AppConfig,
    client: JellyfinClient | None,
) -> str:
    """Replace the disk file with the placeholder when a tape copy already exists.

    Returns ``offloaded`` or ``already``. A file with no in-library tape copy
    is left untouched.
    """
    if item.file_category != FileCategory.video:
        raise JellyTapeError(f"{item.local_path} cannot be offloaded")
    if item.status == InventoryStatus.archived:
        return "already"
    if item.status in (InventoryStatus.queued_restore, InventoryStatus.restoring):
        raise JellyTapeError(f"{item.local_path} is being restored")
    if item.status != InventoryStatus.online_backed_up or not has_in_library_verified_copy(item):
        raise JellyTapeError(f"{item.local_path} has no tape copy to stand in for")
    evict_one(session, item, config, client)
    return "offloaded"


def evict_until_safe(
    session: Session,
    config: AppConfig,
    client: JellyfinClient | None = None,
    usage_fn=None,
) -> list[int]:
    usage_fn = usage_fn or (lambda: disk_usage_percent(config.cache.disk_path))
    evicted: list[int] = []
    while usage_fn() >= config.cache.high_water_mark:
        item = next_eviction_candidate(session, config.tape.redundancy_count)
        if item is None:
            break
        evict_one(session, item, config, client)
        evicted.append(item.id)
        session.flush()
    return evicted


def offload_unwatched(
    session: Session,
    config: AppConfig,
    client: JellyfinClient | None = None,
) -> list[int]:
    """Offload videos that have not been played for the configured number of months.

    ``0`` disables this pass. A month is 30 days. ``last_accessed`` is updated
    when Jellyfin reports playback. A pin from a recent restore is left alone.
    """
    months = config.cache.idle_offload_months
    if months <= 0:
        return []
    cutoff = utcnow() - timedelta(days=months * 30)
    now = utcnow()
    items = session.scalars(
        select(MediaInventory)
        .where(
            MediaInventory.never_evict.is_(False),
            MediaInventory.file_category == FileCategory.video,
            MediaInventory.status == InventoryStatus.online_backed_up,
        )
        .options(selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape))
    ).all()
    offloaded: list[int] = []
    for item in items:
        if item.pin_until is not None and item.pin_until > now:
            continue
        watched = item.last_accessed or item.created_at
        if watched > cutoff:
            continue
        if len(verified_copy_numbers(item)) < config.tape.redundancy_count:
            continue
        if not has_in_library_verified_copy(item):
            continue
        evict_one(session, item, config, client)
        offloaded.append(item.id)
        session.flush()
    return offloaded
