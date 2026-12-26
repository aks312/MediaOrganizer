"""Hardened junk, cache, thumbnail, temp, and OS clutter detector for media archives."""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.core.database import DatabaseManager
from src.core.logging_config import get_logger

from .device_detector import detect_device, normalize_device_name
from .screenshot_detector import classify_screenshot

logger = get_logger(__name__)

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
    ".thumbdata*",
    "*_thumb.jpg",
    "*_thumbnail.jpg",
    "albumart_*.jpg",
)

# Strictly dedicated system/trash/hidden thumbnail folders.
EXPLICIT_CACHE_DIR_SEGMENTS: frozenset[str] = frozenset(
    {
        "@eadir",
        ".thumbnails",
        ".thumb",
        ".cache",
        "$recycle.bin",
        "#recycle",
        "__macosx",
        "system volume information",
    }
)

# Loose folder names that may accidentally appear in real photo backups (checked with EXIF/size guard).
LOOSE_CACHE_DIR_SEGMENTS: frozenset[str] = frozenset(
    {
        "cache",
        "caches",
        "temp",
        "tmp",
    }
)

_TINY_ICON_RE = re.compile(r"^(favicon|icon|badge|emoji)[_-]?\d*", re.IGNORECASE)
_SCREENSHOT_HINT_RE = re.compile(
    r"(screenshot|screen[\s_-]?shot|screen[\s_-]?capture|snip|scr_\d{4})",
    re.IGNORECASE,
)
_MIN_REAL_PHOTO_BYTES = 50 * 1024  # 50 KiB
_MIN_REAL_PHOTO_DIM = 320
_MAX_DNG_PRESET_BYTES = 3 * 1024 * 1024  # 3 MiB

EDITING_ASSET_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".psd",
        ".psb",
        ".lrtemplate",
        ".cube",
        ".3dl",
        ".abr",
        ".atn",
        ".pat",
        ".asl",
    }
)
_PRESET_TOKEN_RE = re.compile(
    r"(?i)(?:^|[\s_\-./\\])(?:lr[\s_-]*presets?|lightroom[\s_-]*presets?|dng[\s_-]*presets?|"
    r"mobile[\s_-]*presets?|photoshop[\s_-]*presets?|filter[\s_-]*packs?|tone[\s_-]*packs?|"
    r"presets?)(?:$|[\s_\-./\\])"
)
_HARD_DNG_PRESET_FOLDER_RE = re.compile(
    r"(?i)(?:lightroom[\s_-]*presets?|dng[\s_-]*presets?)"
)
_ASSET_FOLDER_RE = re.compile(
    r"(?i)(?:^|[\s_\-])(?:photoshop\s+presets?|lightroom\s+presets?|dng\s+presets?|"
    r"lr\s+presets?|overlays?|mockups?|textures?|brushes?|luts?|design\s+assets?|"
    r"icon\s+packs?|ui\s+kits?|templates?)(?:$|[\s_\-])"
)
_ADOBE_SOFTWARE_RE = re.compile(
    r"(?i)(?:adobe\s*photoshop|adobe\s*lightroom|dng\s*converter|lightroom|photoshop)"
)


@dataclass(slots=True, frozen=True)
class RuleRecheckSummary:
    """Summary returned by the instant DB-only classification rules re-check."""

    total_checked: int
    rescued_from_junk: int
    newly_marked_junk: int
    screenshots_updated: int
    devices_normalized: int
    affected_file_ids: list[int]
    presets_marked_junk: int = 0


def _exif_value(raw_exif: dict[str, Any] | None, *suffixes: str) -> Any:
    if not raw_exif:
        return None
    low_set = {s.lower() for s in suffixes}
    for k, v in raw_exif.items():
        if k.split(":")[-1].lower() in low_set and v not in (None, "", 0):
            return v
    return None


def _has_full_camera_raw_exif(raw_exif: dict[str, Any] | None) -> bool:
    if not raw_exif:
        return False
    has_make = _exif_value(raw_exif, "make") is not None
    has_model = _exif_value(raw_exif, "model") is not None
    has_exp = _exif_value(raw_exif, "exposuretime") is not None
    has_iso = _exif_value(raw_exif, "iso", "isospeedratings") is not None
    return has_make and has_model and has_exp and has_iso


def detect_editing_preset_or_asset(
    path: Path,
    file_size: int,
    *,
    width: int | None = None,
    height: int | None = None,
    raw_exif: dict[str, Any] | None = None,
    enabled: bool = True,
) -> tuple[bool, str]:
    """Flag Lightroom/Photoshop presets, ``.dng`` filter packs, and design assets safely.

    Enforces a hard camera RAW guard: real ``.dng`` captures containing Make, Model,
    ExposureTime, and ISO are NEVER flagged unless placed literally inside a
    ``Lightroom Presets`` / ``DNG Presets`` folder.
    """
    if not enabled:
        return False, ""

    ext = path.suffix.lower()
    dir_parts = path.parts[:-1]
    in_preset_folder = any(_PRESET_TOKEN_RE.search(seg) for seg in dir_parts)
    in_hard_dng_preset_folder = any(_HARD_DNG_PRESET_FOLDER_RE.search(seg) for seg in dir_parts)
    in_asset_folder = any(_ASSET_FOLDER_RE.search(seg) for seg in dir_parts)

    if ext in EDITING_ASSET_EXTENSIONS:
        return True, "editing_preset_or_asset"

    if ext == ".xmp" and (in_preset_folder or in_asset_folder or _PRESET_TOKEN_RE.search(path.stem)):
        return True, "editing_preset_or_asset"

    if ext == ".dng":
        if _has_full_camera_raw_exif(raw_exif):
            if in_hard_dng_preset_folder:
                return True, "editing_preset_or_asset"
            return False, ""

        if _PRESET_TOKEN_RE.search(path.stem) or in_preset_folder or in_asset_folder:
            return True, "editing_preset_or_asset"

        has_optical = _has_real_camera_exif(raw_exif)
        software = str(_exif_value(raw_exif, "software", "creatortool") or "")
        if not has_optical and _ADOBE_SOFTWARE_RE.search(software):
            tiny_dims = bool(width and height and max(width, height) <= 1024)
            if file_size < _MAX_DNG_PRESET_BYTES or tiny_dims:
                return True, "editing_preset_or_asset"
        return False, ""

    # Standard images/PNGs inside explicit design/preset asset folders.
    if in_asset_folder and ext in {
        ".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff", ".bmp", ".svg",
    }:
        return True, "editing_preset_or_asset"

    return False, ""


def _has_real_camera_exif(raw_exif: dict[str, Any] | None) -> bool:
    if not raw_exif:
        return False
    cam_keys = {"make", "model", "exposuretime", "fnumber", "iso", "isospeedratings"}
    for k, v in raw_exif.items():
        if v not in (None, "", 0) and k.split(":")[-1].lower() in cam_keys:
            return True
    return False


def _looks_like_screenshot_path(path: Path) -> bool:
    if _SCREENSHOT_HINT_RE.search(path.name):
        return True
    return any(
        _SCREENSHOT_HINT_RE.search(seg)
        for seg in path.parts[:-1]
    )


def _is_explicit_cache_segment(segment: str) -> bool:
    low = segment.lower()
    if low in EXPLICIT_CACHE_DIR_SEGMENTS:
        return True
    return low.startswith(".trashed") or low.startswith(".thumbdata")


def _is_real_camera_photo(
    *,
    file_size: int,
    width: int | None,
    height: int | None,
    raw_exif: dict[str, Any] | None,
) -> bool:
    if _has_real_camera_exif(raw_exif):
        return True
    return bool(
        width
        and height
        and width >= _MIN_REAL_PHOTO_DIM
        and height >= _MIN_REAL_PHOTO_DIM
        and file_size >= _MIN_REAL_PHOTO_BYTES
    )


def detect_junk(
    path: Path,
    file_size: int,
    *,
    is_hidden: bool = False,
    is_system: bool = False,
    is_screenshot: bool = False,
    width: int | None = None,
    height: int | None = None,
    raw_exif: dict[str, Any] | None = None,
    min_media_bytes: int = 128,
    detect_presets: bool = True,
) -> tuple[bool, str]:
    """Identify junk, cache, temp, OS artifacts, editing presets, or corrupt zero-byte files.

    Enforces two strict anti-false-positive guards:
        1. Screenshots (``is_screenshot=True`` or screenshot filename/folder pattern)
           are NEVER classified as junk (except unreadable 0-byte files).
        2. Real camera photos (valid camera EXIF or ``>=320x320`` and ``>=50 KiB``)
           are NEVER flagged solely due to loose folder names like ``cache``/``temp``.

    Returns:
        Tuple ``(is_junk, reason_code)``.
    """
    name_low = path.name.lower()

    if file_size == 0:
        return True, "zero_byte"

    # Rule 1 (Hard Guard): Screenshots belong in Screenshots/, never Junk.
    if is_screenshot or _looks_like_screenshot_path(path):
        return False, ""

    if name_low in JUNK_EXACT_NAMES:
        return True, "os_artifact"

    for seg in path.parts[:-1]:
        if _is_explicit_cache_segment(seg):
            return True, f"hidden_cache_dir:{seg}"

    is_preset, preset_reason = detect_editing_preset_or_asset(
        path,
        file_size,
        width=width,
        height=height,
        raw_exif=raw_exif,
        enabled=detect_presets,
    )
    if is_preset:
        return True, preset_reason

    real_photo = _is_real_camera_photo(
        file_size=file_size, width=width, height=height, raw_exif=raw_exif
    )
    if not real_photo and path.parent.name.lower() in LOOSE_CACHE_DIR_SEGMENTS:
        # Only inspect the immediate parent folder so ancestors like %LOCALAPPDATA%\Temp\
        # never falsely mark user media as junk.
        return True, f"hidden_cache_dir:{path.parent.name}"

    for pattern in JUNK_NAME_PATTERNS:
        if fnmatch.fnmatch(name_low, pattern):
            return True, f"temp_pattern:{pattern}"

    if is_system:
        return True, "system_file"

    if is_hidden and name_low.startswith("."):
        return True, "hidden_dotfile"

    if file_size < min_media_bytes and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".mp4", ".mov"}:
        return True, "corrupt_tiny_file"

    if (
        not real_photo
        and file_size < 4096
        and _TINY_ICON_RE.match(path.stem)
        and path.suffix.lower() in {".png", ".ico", ".gif"}
    ):
        return True, "tiny_thumbnail"

    return False, ""


def recheck_classification_rules_db_only(
    db: DatabaseManager,
    *,
    screenshot_threshold: float = 0.60,
    detect_presets: bool = True,
) -> RuleRecheckSummary:
    """Re-evaluate hardened junk, preset/asset, screenshot, and device rules strictly from SQLite.

    Zero disk reads are performed. Respects manual user overrides.
    """
    rows = db.fetch_existing_for_rule_recheck()
    file_updates: list[tuple[int, str, int]] = []
    meta_updates: list[tuple[int, float, str, str, str, int]] = []
    affected_ids: set[int] = set()
    rescued = 0
    newly_junk = 0
    presets_junk = 0
    shots_updated = 0
    devices_updated = 0

    for row in rows:
        fid = int(row["id"])
        p = Path(str(row["abs_path"]))
        fsize = int(row["file_size"] or 0)
        category = str(row["category"] or "")
        cur_junk = bool(row["is_junk"])
        cur_reason = str(row["junk_reason"] or "")
        cur_shot = bool(row["is_screenshot"])
        cur_score = float(row["screenshot_score"] or 0.0)
        cur_dev = str(row["normalized_device"] or "Unknown")
        cur_dev_src = str(row["device_source"] or "none")
        width = int(row["width"]) if row["width"] is not None else None
        height = int(row["height"]) if row["height"] is not None else None

        raw_exif: dict[str, Any] = {}
        raw_exif_str = row.get("raw_exif_json")
        if isinstance(raw_exif_str, str) and raw_exif_str not in ("", "{}"):
            try:
                loaded = json.loads(raw_exif_str)
                if isinstance(loaded, dict):
                    raw_exif = loaded
            except ValueError:
                raw_exif = {}

        # Preserve explicit manual overrides.
        new_shot = cur_shot
        new_score = cur_score
        new_sig_json = ""
        is_manual_dev = cur_dev_src == "manual_override"
        new_dev = cur_dev
        new_dev_src = cur_dev_src

        if category == "photo":
            calc_shot, calc_score, signals = classify_screenshot(
                p,
                category=category,
                width=width,
                height=height,
                raw_exif=raw_exif,
                threshold=screenshot_threshold,
            )
            if calc_shot != cur_shot or abs(calc_score - cur_score) > 0.001:
                new_shot = calc_shot
                new_score = calc_score
                new_sig_json = json.dumps(signals, ensure_ascii=False)
                if calc_shot != cur_shot:
                    shots_updated += 1

        if not is_manual_dev:
            make = row.get("camera_make")
            model = row.get("camera_model")
            if make or model:
                norm = normalize_device_name(make, model)
                if norm and norm != cur_dev:
                    new_dev = norm
                    new_dev_src = cur_dev_src if cur_dev_src != "none" else "metadata"
                    devices_updated += 1
            elif cur_dev in {"", "Unknown", "UnknownDevice"}:
                _, _, det_dev, det_src = detect_device(p, raw_exif, {})
                if det_dev not in {"", "Unknown"}:
                    new_dev = det_dev
                    new_dev_src = det_src
                    devices_updated += 1

        # Never clobber explicit manual or AI-accepted junk unless it violates the Screenshot hard guard.
        if cur_reason in {"manual_override", "ai_suggested"}:
            new_junk = False if new_shot else cur_junk
            new_reason = "" if new_shot else cur_reason
        else:
            new_junk, new_reason = detect_junk(
                p,
                fsize,
                is_screenshot=new_shot,
                width=width,
                height=height,
                raw_exif=raw_exif,
                detect_presets=detect_presets,
            )

        if new_junk != cur_junk or new_reason != cur_reason:
            file_updates.append((int(new_junk), new_reason, fid))
            affected_ids.add(fid)
            if cur_junk and not new_junk:
                rescued += 1
            elif not cur_junk and new_junk:
                newly_junk += 1
                if new_reason == "editing_preset_or_asset":
                    presets_junk += 1

        if new_sig_json or new_dev != cur_dev or new_dev_src != cur_dev_src:
            sig = new_sig_json or "{}"
            meta_updates.append((int(new_shot), float(new_score), sig, new_dev, new_dev_src, fid))
            affected_ids.add(fid)

    if file_updates or meta_updates:
        db.apply_rule_recheck_updates(file_updates, meta_updates)

    logger.info(
        "Instant rule re-check complete: checked=%d rescued=%d newly_junk=%d presets=%d shots=%d devices=%d",
        len(rows),
        rescued,
        newly_junk,
        presets_junk,
        shots_updated,
        devices_updated,
    )
    return RuleRecheckSummary(
        total_checked=len(rows),
        rescued_from_junk=rescued,
        newly_marked_junk=newly_junk,
        screenshots_updated=shots_updated,
        devices_normalized=devices_updated,
        affected_file_ids=sorted(affected_ids),
        presets_marked_junk=presets_junk,
    )
