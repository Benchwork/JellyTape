"""Filesystem helpers shared by ingest, transfer, and eviction."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path


def utcnow() -> datetime:
    """Naive UTC timestamp. Stored values are always UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def parse_datetime(value: str | datetime | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return as_utc(value)
    text = str(value).strip().replace("Z", "+00:00")
    # Jellyfin emits up to 7 fractional digits; datetime supports 6.
    if "." in text:
        head, tail = text.split(".", 1)
        frac = ""
        rest = ""
        for index, char in enumerate(tail):
            if char.isdigit():
                frac += char
            else:
                rest = tail[index:]
                break
        text = f"{head}.{frac[:6]}{rest}" if frac else f"{head}{rest}"
    parsed = datetime.fromisoformat(text)
    return as_utc(parsed)


def sha256_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            buf = handle.read(chunk)
            if not buf:
                break
            digest.update(buf)
    return digest.hexdigest()


def copy_with_hash(src: Path, dest: Path, chunk: int = 8 * 1024 * 1024) -> str:
    """Copy ``src`` to ``dest``, fsync, and return the SHA-256.

    The destination is replaced only after the temp file verifies, so a
    failure cannot leave a half-written media file in the library path.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".partial")
    digest = hashlib.sha256()
    try:
        with src.open("rb") as source, tmp.open("wb") as target:
            while True:
                buf = source.read(chunk)
                if not buf:
                    break
                digest.update(buf)
                target.write(buf)
            target.flush()
            os.fsync(target.fileno())
        written = digest.hexdigest()
        verified = sha256_file(tmp)
        if verified != written:
            raise OSError(f"checksum mismatch while copying {src} -> {dest}")
        os.replace(tmp, dest)
        return written
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def safe_join(root: Path, relative: str) -> Path:
    """Join a tape-relative path and reject absolute paths or ``..``."""
    rel = Path(relative.replace("\\", "/"))
    if rel.is_absolute() or any(part == ".." for part in rel.parts):
        raise ValueError(f"unsafe tape path: {relative}")
    return root / rel


def library_relative(local_path: str, library_roots: list[str]) -> str:
    """Return the LTFS path for a library file.

    The tape path keeps the library folder name, so a file under
    ``D:/Media/TV Shows/...`` is stored as ``TV Shows/...``.
    """
    local = Path(local_path)
    try:
        local_resolved = local.resolve()
    except OSError:
        local_resolved = local
    for root_text in library_roots:
        root = Path(root_text)
        try:
            root_resolved = root.resolve()
        except OSError:
            root_resolved = root
        if local_resolved.is_relative_to(root_resolved):
            rel = Path(root_resolved.name) / local_resolved.relative_to(root_resolved)
            return rel.as_posix()
    return local.name


def file_created_at(path: Path) -> datetime:
    stat = path.stat()
    # Windows st_ctime is creation time. Elsewhere it is metadata change,
    # so the older of ctime and mtime is the best local guess.
    stamp = min(stat.st_ctime, stat.st_mtime)
    return datetime.fromtimestamp(stamp, tz=timezone.utc).replace(tzinfo=None)
