"""Optional ntfy notification when a standalone drive needs a cartridge."""

from __future__ import annotations

import logging

import httpx

from jellytape.config import AppConfig

logger = logging.getLogger(__name__)


def notify_tape_needed(config: AppConfig, barcode: str) -> None:
    url = (config.ntfy_webhook_url or "").strip()
    if not url:
        return
    message = f"Insert tape {barcode}"
    try:
        httpx.post(
            url,
            content=message.encode("utf-8"),
            headers={"Title": "JellyTape", "Tags": "tape"},
            timeout=10,
        )
    except Exception:
        logger.exception("ntfy notification failed")
