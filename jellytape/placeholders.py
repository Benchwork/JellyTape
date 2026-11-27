"""Placeholder video and the [TAPE] poster badge used when a video is evicted.

The placeholder is a tiny Matroska file with a UTF-8 subtitle slate. Jellyfin
keeps the library item because the path still exists. PlaybackStart then
queues a restore, which overwrites the placeholder with the real file.
Sidecar subtitles and NFO files are never replaced.
"""

from __future__ import annotations

import json
import logging
import shutil
import struct
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from jellytape.config import AppConfig
from jellytape.models import MediaInventory

logger = logging.getLogger(__name__)


def _vint(value: int) -> bytes:
    if value < 0:
        raise ValueError("vint must be positive")
    if value <= 126:
        return bytes([0x80 | value])
    if value <= 0x3FFF:
        return bytes([0x40 | ((value >> 8) & 0x3F), value & 0xFF])
    if value <= 0x1FFFFF:
        return bytes([0x20 | ((value >> 16) & 0x1F), (value >> 8) & 0xFF, value & 0xFF])
    if value <= 0x0FFFFFFF:
        return bytes(
            [
                0x10 | ((value >> 24) & 0x0F),
                (value >> 16) & 0xFF,
                (value >> 8) & 0xFF,
                value & 0xFF,
            ]
        )
    raise ValueError("vint too large")


def _element(element_id: bytes, payload: bytes) -> bytes:
    return element_id + _vint(len(payload)) + payload


def _uint(element_id: bytes, value: int) -> bytes:
    if value < 0:
        raise ValueError("uint must be positive")
    length = max(1, (value.bit_length() + 7) // 8)
    return _element(element_id, value.to_bytes(length, "big"))


def _string(element_id: bytes, value: str) -> bytes:
    return _element(element_id, value.encode("utf-8"))


def _float32(element_id: bytes, value: float) -> bytes:
    return _element(element_id, struct.pack(">f", value))


def minimal_mkv(message: str) -> bytes:
    """Build a subtitle-only Matroska file that names the archived title."""
    header = b"".join(
        [
            _uint(b"\x42\x86", 1),  # EBMLVersion
            _uint(b"\x42\xF7", 1),  # EBMLReadVersion
            _uint(b"\x42\xF2", 4),  # EBMLMaxIDLength
            _uint(b"\x42\xF3", 8),  # EBMLMaxSizeLength
            _string(b"\x42\x82", "matroska"),
            _uint(b"\x42\x87", 2),  # DocTypeVersion
            _uint(b"\x42\x85", 2),  # DocTypeReadVersion
        ]
    )
    info = b"".join(
        [
            _uint(b"\x2A\xD7\xB1", 1_000_000),  # TimecodeScale
            _float32(b"\x44\x89", 1000.0),  # Duration, milliseconds
            _string(b"\x4D\x80", "JellyTape"),
            _string(b"\x57\x41", "JellyTape"),
        ]
    )
    track = b"".join(
        [
            _uint(b"\xD7", 1),  # TrackNumber
            _uint(b"\x73\xC5", 1),  # TrackUID
            _uint(b"\x83", 0x11),  # TrackType subtitle
            _string(b"\x86", "S_TEXT/UTF8"),
            _string(b"\x22\xB5\x9C", "eng"),
            _string(b"\x53\x6E", "JellyTape"),
        ]
    )
    block_payload = b"\x81" + (0).to_bytes(2, "big", signed=True) + b"\x80" + message.encode("utf-8")
    cluster = _uint(b"\xE7", 0) + _element(b"\xA3", block_payload)
    segment = b"".join(
        [
            _element(b"\x15\x49\xA9\x66", info),
            _element(b"\x16\x54\xAE\x6B", _element(b"\xAE", track)),
            _element(b"\x1F\x43\xB6\x75", cluster),
        ]
    )
    return _element(b"\x1A\x45\xDF\xA3", header) + _element(b"\x18\x53\x80\x67", segment)


def install_placeholder(path: Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".jellytape-tmp")
    tmp.write_bytes(minimal_mkv(message))
    tmp.replace(path)


def _font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _badge(image: Image.Image) -> Image.Image:
    img = image.convert("RGBA")
    draw = ImageDraw.Draw(img)
    text = "[TAPE]"
    font = _font(28)
    box = draw.textbbox((0, 0), text, font=font)
    width = box[2] - box[0]
    height = box[3] - box[1]
    x, y, pad = 16, 16, 10
    draw.rectangle((x - pad, y - pad, x + width + pad, y + height + pad), fill=(176, 24, 24, 235))
    draw.text((x, y), text, fill=(255, 255, 255, 255), font=font)
    return img


def _save(image: Image.Image, path: Path) -> None:
    if path.suffix.lower() in {".jpg", ".jpeg"}:
        image.convert("RGB").save(path, quality=90)
    else:
        image.save(path)


def _backup_dir(config: AppConfig) -> Path:
    path = Path(config.data_dir) / "poster_backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _meta_path(config: AppConfig, inventory_id: int) -> Path:
    return _backup_dir(config) / f"{inventory_id}.json"


def poster_candidates(item: MediaInventory) -> list[Path]:
    video = Path(item.local_path)
    parent = video.parent
    stem = video.stem
    found: list[Path] = []
    for suffix in (".jpg", ".jpeg", ".png"):
        for name in (f"{stem}-poster{suffix}", f"{stem}-thumb{suffix}", f"{stem}{suffix}"):
            candidate = parent / name
            if candidate.exists() and candidate not in found:
                found.append(candidate)
    for suffix in (".jpg", ".jpeg", ".png"):
        for name in ("poster", "folder", "cover"):
            candidate = parent / f"{name}{suffix}"
            if candidate.exists() and candidate not in found:
                found.append(candidate)
    return found


def apply_tape_badge(item: MediaInventory, config: AppConfig) -> Path | None:
    """Badge an existing poster, or write a generated ``[TAPE]`` poster.

    The original image is stored under the data directory so a restore can
    put the unbadged artwork back. Generated posters are removed on restore.
    """
    meta_path = _meta_path(config, item.id)
    if meta_path.exists():
        return Path(json.loads(meta_path.read_text(encoding="utf-8")).get("image_path", ""))

    candidates = poster_candidates(item)
    if candidates:
        image_path = candidates[0]
        backup = _backup_dir(config) / f"{item.id}{image_path.suffix.lower()}"
        if not backup.exists():
            shutil.copy2(image_path, backup)
        badged = _badge(Image.open(backup))
        _save(badged, image_path)
        meta = {"generated": False, "image_path": str(image_path), "backup_path": str(backup)}
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return image_path

    image_path = Path(item.local_path).with_name(Path(item.local_path).stem + "-poster.jpg")
    poster = Image.new("RGB", (600, 900), (18, 22, 32))
    draw = ImageDraw.Draw(poster)
    draw.rectangle((0, 0, 600, 120), fill=(176, 24, 24))
    draw.text((24, 36), "[TAPE]", fill=(255, 255, 255), font=_font(48))
    title = item.series_name or Path(item.local_path).stem
    draw.text((32, 220), "Archived to LTO", fill=(230, 230, 230), font=_font(28))
    draw.text((32, 280), title[:40], fill=(255, 255, 255), font=_font(32))
    if item.episode_number is not None:
        season = item.season_number or 0
        draw.text(
            (32, 360),
            f"S{season:02d}E{item.episode_number:02d}",
            fill=(180, 190, 210),
            font=_font(28),
        )
    draw.text((32, 780), "Playback will restore this title.", fill=(160, 170, 190), font=_font(22))
    poster.save(image_path, quality=90)
    meta = {"generated": True, "image_path": str(image_path)}
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return image_path


def restore_poster(item: MediaInventory, config: AppConfig) -> None:
    meta_path = _meta_path(config, item.id)
    if not meta_path.exists():
        return
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    image_path = Path(meta["image_path"])
    if meta.get("generated"):
        image_path.unlink(missing_ok=True)
    else:
        backup = Path(meta["backup_path"])
        if backup.exists():
            shutil.copy2(backup, image_path)
            backup.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)


def is_ignored_library_file(path: Path) -> bool:
    name = path.name
    if name.startswith("."):
        return True
    if name.endswith(".partial") or name.endswith(".jellytape-tmp"):
        return True
    if name in {"Thumbs.db", "desktop.ini", "TAPE_MANIFEST.txt", "SHA256SUMS.txt"}:
        return True
    return False
