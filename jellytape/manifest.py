"""Human-readable LTFS indexes stored at the root of every cartridge.

``TAPE_MANIFEST.txt`` and ``SHA256SUMS.txt`` let a tape be audited on
Windows, macOS, or Linux without JellyTape.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from jellytape.util import utcnow

MANIFEST_NAME = "TAPE_MANIFEST.txt"
CHECKSUM_NAME = "SHA256SUMS.txt"
INDEX_NAMES = {MANIFEST_NAME, CHECKSUM_NAME}


@dataclass
class ManifestEntry:
    relative_path: str
    size: int
    sha256: str
    media_type: str = "other"
    series_name: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    file_category: str = "video"


def render_checksums(entries: list[tuple[str, str]]) -> str:
    """Render GNU checksum lines. ``entries`` are ``(sha256, relative_path)``."""
    lines = [f"{sha}  {path}" for sha, path in sorted(entries, key=lambda item: item[1])]
    return ("\n".join(lines) + "\n") if lines else ""


def parse_checksums(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "  " in line:
            sha, path = line.split("  ", 1)
        elif " *" in line:
            sha, path = line.split(" *", 1)
        else:
            continue
        found[path.strip()] = sha.strip()
    return found


def render_manifest(
    barcode: str,
    role: str,
    entries: list[ManifestEntry],
    *,
    standalone: bool = False,
    updated: datetime | None = None,
) -> str:
    moment = (updated or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")
    total = sum(entry.size for entry in entries)
    lines = [
        "JellyTape LTFS volume",
        f"Barcode: {barcode}",
        f"Role: {role}",
        f"Updated: {moment}",
        f"Files: {len(entries)}",
        f"Bytes: {total}",
        "",
        "Files are stored in the Jellyfin library folder layout.",
        "No file is split across cartridges, and nothing is packed into an archive.",
        "Copy this volume onto a disk to merge folders with other JellyTape cartridges.",
        "Verify the files with SHA256SUMS.txt in this directory.",
    ]
    if standalone:
        lines.append("This cartridge is a standalone export dub, not an HSM catalog member.")
    lines.append("")

    groups: dict[str, list[ManifestEntry]] = {}
    for entry in sorted(entries, key=lambda item: item.relative_path):
        parent = entry.relative_path.rsplit("/", 1)[0] if "/" in entry.relative_path else "(root)"
        groups.setdefault(parent, []).append(entry)

    for folder, items in groups.items():
        heading = folder if folder.startswith("/") else f"/{folder}" if folder != "(root)" else "(root)"
        lines.append(f"## {heading}")
        for entry in items:
            name = entry.relative_path.rsplit("/", 1)[-1]
            label = entry.file_category
            extra = ""
            if entry.series_name and entry.episode_number is not None:
                season = entry.season_number if entry.season_number is not None else "?"
                extra = f"  [{entry.series_name} S{int(season):02d}E{int(entry.episode_number):02d}]"
            elif entry.media_type == "movie":
                extra = "  [movie]"
            lines.append(f"- {name}  ({entry.size} bytes, {label}){extra}")
            lines.append(f"    sha256: {entry.sha256}")
            lines.append(f"    path: /{entry.relative_path}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
