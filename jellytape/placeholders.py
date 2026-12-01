"""Placeholder video and the [TAPE] poster badge used when a video is evicted.

Each container (mp4, mkv, avi, ts) has one shared still-image video, about
five minutes long, stored under the data directory outside the Jellyfin
library. Eviction replaces the library file with a symlink to that shared
video. PlaybackStart then queues a restore, which replaces the symlink with
the real file and leaves the shared video alone.
Sidecar subtitles and NFO files are never replaced.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from jellytape.config import AppConfig
from jellytape.models import MediaInventory

logger = logging.getLogger(__name__)

PLACEHOLDER_SECONDS = 300
PLACEHOLDER_SUFFIXES = (".mp4", ".mkv", ".avi", ".ts")
_SLATE_LINES = (
    "Retrieving from tape",
    "This video is being copied back",
    "from the cartridge.",
)


def placeholder_dir(config: AppConfig) -> Path:
    return Path(config.data_dir) / "placeholders"


def shared_placeholder_path(config: AppConfig, suffix: str) -> Path:
    chosen = suffix.lower()
    if chosen not in PLACEHOLDER_SUFFIXES:
        chosen = ".mp4"
    return placeholder_dir(config) / f"retrieving{chosen}"


def ensure_shared_placeholders(config: AppConfig) -> list[Path]:
    return [ensure_shared_placeholder(config, suffix) for suffix in PLACEHOLDER_SUFFIXES]


def ensure_shared_placeholder(config: AppConfig, suffix: str) -> Path:
    target = shared_placeholder_path(config, suffix)
    if target.is_file() and not target.is_symlink() and target.stat().st_size > 1000:
        return target
    build_shared_placeholder(target, target.suffix.lower())
    return target


def build_shared_placeholder(target: Path, suffix: str, duration: int = PLACEHOLDER_SECONDS) -> None:
    """Write one still-image video. One file is linked from many library paths."""
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o755)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        logger.warning("ffmpeg is not installed; %s is not a playable placeholder", target)
        target.write_bytes(b"JELLYTAPE-PLACEHOLDER")
        return
    slate = target.parent / "slate.png"
    _write_slate(slate)
    temporary = target.with_name(target.stem + ".encoding" + target.suffix)
    command = _ffmpeg_command(ffmpeg, slate, temporary, suffix, duration)
    try:
        subprocess.run(command, check=True, timeout=900)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        temporary.unlink(missing_ok=True)
        raise
    os.replace(temporary, target)
    os.chmod(target, 0o644)


def _ffmpeg_command(ffmpeg: str, slate: Path, target: Path, suffix: str, duration: int) -> list[str]:
    command = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-loop",
        "1",
        "-i",
        str(slate),
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo",
        "-t",
        str(duration),
        "-r",
        "24",
        "-shortest",
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-level",
        "4.0",
        "-pix_fmt",
        "yuv420p",
        "-tune",
        "stillimage",
        "-preset",
        "veryfast",
        "-crf",
        "30",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
    ]
    if suffix == ".mp4":
        command.extend(["-movflags", "+faststart"])
    elif suffix == ".ts":
        command.extend(["-f", "mpegts"])
    command.append(str(target))
    return command


def _write_slate(path: Path) -> None:
    width, height = 1280, 720
    image = Image.new("RGB", (width, height), (16, 18, 24))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, 140), fill=(176, 24, 24))
    title_font = _font(64)
    body_font = _font(36)
    label_font = _font(32)
    label = "JellyTape"
    label_box = draw.textbbox((0, 0), label, font=label_font)
    draw.text(((width - (label_box[2] - label_box[0])) / 2, 48), label, fill=(255, 255, 255), font=label_font)
    fonts = (title_font, body_font, body_font)
    y = 250
    for line, font in zip(_SLATE_LINES, fonts, strict=True):
        box = draw.textbbox((0, 0), line, font=font)
        draw.text(((width - (box[2] - box[0])) / 2, y), line, fill=(255, 255, 255), font=font)
        y += 100 if font is title_font else 64
    image.save(path, format="PNG")


def install_placeholder(path: Path, message: str, config: AppConfig) -> None:
    """Point ``path`` at the shared placeholder for its container type."""
    target = ensure_shared_placeholder(config, path.suffix.lower()).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    if _already_linked(path, target):
        return
    if path.is_symlink() or path.exists():
        path.unlink()
    _link_shared(path, target)
    logger.info("linked %s -> %s (%s)", path, target, message)


def _link_shared(path: Path, target: Path) -> None:
    """Symlink so one file outside the library can stand in for many titles.

    A hard link is only the Windows fallback used when creating a symlink is
    not permitted. The media library and the data directory are different
    filesystems, so the server always takes the symlink path.
    """
    try:
        path.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        os.link(target, path)


def _already_linked(path: Path, target: Path) -> bool:
    if path.is_symlink():
        current = path.readlink()
        if not current.is_absolute():
            current = (path.parent / current).resolve()
        else:
            current = current.resolve()
        return current == target
    try:
        return path.is_file() and path.samefile(target)
    except OSError:
        return False


def _font(size: int) -> ImageFont.ImageFont:
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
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
