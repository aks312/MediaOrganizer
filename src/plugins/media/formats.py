"""Comprehensive photo, RAW, video, and Live Photo format registry."""

from __future__ import annotations

import os
from collections import defaultdict
from pathlib import Path

from src.core.plugin_base import FileRecord

PHOTO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".jpe",
        ".jfif",
        ".png",
        ".gif",
        ".bmp",
        ".dib",
        ".tif",
        ".tiff",
        ".webp",
        ".heic",
        ".heif",
        ".hif",
        ".avif",
        ".jxl",
        ".jp2",
        ".j2k",
        ".ico",
    }
)

RAW_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".dng",
        ".cr2",
        ".cr3",
        ".crw",
        ".nef",
        ".nrw",
        ".arw",
        ".srf",
        ".sr2",
        ".orf",
        ".rw2",
        ".raw",
        ".raf",
        ".pef",
        ".srw",
        ".erf",
        ".3fr",
        ".iiq",
        ".rwl",
        ".x3f",
    }
)

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp4",
        ".mov",
        ".m4v",
        ".mkv",
        ".avi",
        ".wmv",
        ".flv",
        ".webm",
        ".mpg",
        ".mpeg",
        ".m2v",
        ".mts",
        ".m2ts",
        ".ts",
        ".3gp",
        ".3g2",
        ".asf",
        ".ogv",
        ".insv",
        ".lrv",
    }
)

LIVE_PHOTO_STILL_EXTS: frozenset[str] = frozenset({".heic", ".heif", ".jpg", ".jpeg"})
LIVE_PHOTO_VIDEO_EXTS: frozenset[str] = frozenset({".mov", ".mp4"})
SIDECAR_EXTENSIONS: frozenset[str] = frozenset({".xmp", ".aae", ".thm"})

ALL_SUPPORTED_MEDIA_EXTS: frozenset[str] = (
    PHOTO_EXTENSIONS | RAW_EXTENSIONS | VIDEO_EXTENSIONS
)


def classify_extension(ext: str) -> tuple[bool, str, str]:
    """Return ``(supported, file_type, category)`` for a lowercase file extension."""
    low = ext.lower()
    if low in PHOTO_EXTENSIONS:
        return True, low.lstrip("."), "photo"
    if low in RAW_EXTENSIONS:
        return True, low.lstrip("."), "raw"
    if low in VIDEO_EXTENSIONS:
        return True, low.lstrip("."), "video"
    return False, low.lstrip(".") or "unknown", "unsupported"


def detect_media_pairs(records: list[FileRecord]) -> list[tuple[str, int]]:
    """Pair Live Photo (still + video) and RAW+JPG companions in the same folder.

    Returns:
        List of ``(pair_group_id, file_id)`` updates suitable for ``DatabaseManager.update_pair_groups``.
    """
    buckets: dict[tuple[str, str], list[FileRecord]] = defaultdict(list)
    for rec in records:
        if rec.is_junk or rec.id is None:
            continue
        p = Path(rec.abs_path)
        folder_key = os.path.normcase(str(p.parent))
        stem_key = p.stem.lower()
        buckets[(folder_key, stem_key)].append(rec)

    updates: list[tuple[str, int]] = []
    for (folder_key, stem_key), members in buckets.items():
        if len(members) < 2:
            continue
        stills = [m for m in members if m.extension.lower() in LIVE_PHOTO_STILL_EXTS]
        videos = [m for m in members if m.extension.lower() in LIVE_PHOTO_VIDEO_EXTS]
        raws = [m for m in members if m.extension.lower() in RAW_EXTENSIONS]

        digest = f"{_stable_pair_hex(folder_key, stem_key)}"
        if stills and videos:
            pair_id = f"live:{digest}"
            for item in stills + videos + raws:
                if item.id is not None:
                    updates.append((pair_id, item.id))
        elif raws and stills:
            pair_id = f"rawjpg:{digest}"
            for item in raws + stills:
                if item.id is not None:
                    updates.append((pair_id, item.id))
    return updates


def _stable_pair_hex(folder_key: str, stem_key: str) -> str:
    """Compute a deterministic 12-hex pair ID across Python processes (unlike ``hash()``)."""
    from blake3 import blake3

    return blake3(f"{folder_key}|{stem_key}".encode("utf-8", errors="replace")).hexdigest()[:12]


def detect_live_photo_pairs(records: list[FileRecord]) -> list[tuple[str, int]]:
    """Backward-compatible wrapper returning Live Photo and RAW+JPG companion pairings."""
    return detect_media_pairs(records)
