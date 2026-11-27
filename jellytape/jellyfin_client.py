"""Jellyfin HTTP API used for dates, playback metadata, and library refresh."""

from __future__ import annotations

import logging

import httpx

from jellytape.config import JellyfinConfig

logger = logging.getLogger(__name__)


class JellyfinClient:
    def __init__(self, config: JellyfinConfig):
        self.config = config

    @property
    def enabled(self) -> bool:
        return bool(self.config.base_url and self.config.api_key)

    def rewrite_path(self, path: str) -> str:
        for rewrite in self.config.path_rewrites:
            if path.startswith(rewrite.source):
                suffix = path[len(rewrite.source) :]
                return rewrite.dest.rstrip("/\\") + "/" + suffix.lstrip("/\\")
        return path

    def list_media(self) -> list[dict]:
        if not self.enabled:
            return []
        items: list[dict] = []
        start = 0
        limit = 200
        with httpx.Client(timeout=60.0) as client:
            while True:
                response = client.get(
                    f"{self.config.base_url}/Items",
                    params={
                        "Recursive": "true",
                        "IncludeItemTypes": "Movie,Episode",
                        "Fields": "Path,DateCreated,MediaSources,UserData,ParentIndexNumber,IndexNumber,SeriesName",
                        "StartIndex": start,
                        "Limit": limit,
                        "api_key": self.config.api_key,
                    },
                )
                response.raise_for_status()
                payload = response.json()
                batch = payload.get("Items") or []
                items.extend(batch)
                total = int(payload.get("TotalRecordCount") or len(items))
                start += len(batch)
                if not batch or start >= total:
                    break
        logger.info("jellyfin returned %s movie/episode items", len(items))
        return items

    def refresh_item(self, item_id: str) -> None:
        if not self.enabled or not item_id:
            return
        with httpx.Client(timeout=30.0) as client:
            response = client.post(
                f"{self.config.base_url}/Items/{item_id}/Refresh",
                params={
                    "Recursive": "false",
                    "MetadataRefreshMode": "Default",
                    "ImageRefreshMode": "Default",
                    "ReplaceAllMetadata": "false",
                    "ReplaceAllImages": "false",
                    "api_key": self.config.api_key,
                },
            )
            response.raise_for_status()
