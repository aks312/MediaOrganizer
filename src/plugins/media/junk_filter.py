"""Junk, cache, thumbnail, temp, and OS clutter detector for media archives."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

JUNK_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "thumbs.db",
        "ehthumbs.db",
        "ehthumbs_vista.db",
        "desktop.ini",
        ".ds_store",
        "icon\r",
        ".picasa.ini",
        "picasa.ini",
        ".nomedia",
        ".localized",
        "folder.jpg",
        "albumartsmall.jpg",
        "albumart.jpg",
    }
)

JUNK_NAME_PATTERNS: tuple[str, ...] = (
    "._*",
    "~$*",
    "*.tmp",
    "*.temp",
    "*.bak",
    "*.part",
    "*.partial",
    "*.crdownload",
    "*.download",
    "*.mvtmp",
    "*.lnk",
    "*.db-wal",
    "*.db-shm",
    "*_thumb.jpg",
    "*_thumbnail.jpg",
    "albumart_*.jpg",
)

JUNK_PATH_SEGMENTS: frozenset[str] = frozenset(
    {
        "@eadir",
        ".thumbnails",
        ".thumb",
        ".cache",
        "cache",
        "$recycle.bin",
        "#recycle",
        "__macosx",
        "system volume information",
    }
)

_TINY_ICON_RE = re.compile(r"^(favicon|icon|badge|emoji)[_-]?\d*", re.IGNORECASE)


def detect_junk(
    path: Path,
    file_size: int,
    *,
    is_hidden: bool = False,
    is_system: bool = False,
    min_media_bytes: int = 128,
) -> tuple[bool, str]:
    """Identify junk, cache, temp, OS metadata, or corrupt zero-byte files.

    Returns:
        Tuple ``(is_junk, reason_code)``.
    """
    name_low = path.name.lower()

    if file_size == 0:
        return True, "zero_byte"

    if name_low in JUNK_EXACT_NAMES:
        return True, "os_metadata"

    for seg in path.parts[:-1]:
        if seg.lower() in JUNK_PATH_SEGMENTS:
            return True, f"junk_folder:{seg}"

    for pattern in JUNK_NAME_PATTERNS:
        if fnmatch.fnmatch(name_low, pattern):
            return True, f"junk_pattern:{pattern}"

    if is_system:
        return True, "system_file"

    if is_hidden and name_low.startswith("."):
        return True, "hidden_dotfile"

    if file_size < min_media_bytes and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".mp4", ".mov"}:
        return True, "corrupt_tiny_file"

    if file_size < 4096 and _TINY_ICON_RE.match(path.stem) and path.suffix.lower() in {".png", ".ico", ".gif"}:
        return True, "tiny_ui_icon"

    return False, ""
