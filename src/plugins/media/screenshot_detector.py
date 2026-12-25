"""Weighted multi-signal screenshot classifier with transparent signal breakdown."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_FILENAME_RE = re.compile(
    r"(screenshot|screen[\s_-]?shot|screen[\s_-]?capture|snip|capture_\d{4}|scr_\d{4})",
    re.IGNORECASE,
)
_FOLDER_KEYWORDS = (
    "screenshot",
    "screen capture",
    "screencapture",
    "screen_shots",
    "snips",
)
_SOFTWARE_HINTS = (
    "snipping tool",
    "sharex",
    "greenshot",
    "lightshot",
    "flameshot",
    "snagit",
    "android",
    "screen capture",
)

# Common phone, tablet, and desktop aspect ratios (long/short).
_COMMON_SCREEN_RATIOS: tuple[float, ...] = (
    16 / 9,
    16 / 10,
    19.5 / 9,
    20 / 9,
    21 / 9,
    4 / 3,
    3 / 2,
)
_COMMON_SCREEN_DIMS: frozenset[tuple[int, int]] = frozenset(
    {
        (1080, 1920),
        (1080, 2340),
        (1080, 2400),
        (1170, 2532),
        (1179, 2556),
        (1242, 2688),
        (1284, 2778),
        (1290, 2796),
        (1440, 2560),
        (1440, 3088),
        (1440, 3200),
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
        (1280, 720),
        (1366, 768),
        (2560, 1600),
        (2880, 1800),
    }
)


def _has_camera_exif(raw_exif: dict[str, Any]) -> bool:
    camera_keys = ("ExposureTime", "FNumber", "FocalLength", "ISO", "ApertureValue", "ShutterSpeedValue")
    for k, v in raw_exif.items():
        if k.split(":")[-1] in camera_keys and v not in (None, "", 0):
            return True
    return False


def _matches_screen_geometry(width: int | None, height: int | None) -> bool:
    if not width or not height or width < 320 or height < 320:
        return False
    if (width, height) in _COMMON_SCREEN_DIMS or (height, width) in _COMMON_SCREEN_DIMS:
        return True
    long_side = max(width, height)
    short_side = min(width, height)
    ratio = long_side / short_side
    return any(abs(ratio - target) < 0.015 for target in _COMMON_SCREEN_RATIOS)


def classify_screenshot(
    path: Path,
    *,
    category: str,
    width: int | None,
    height: int | None,
    raw_exif: dict[str, Any],
    threshold: float = 0.60,
) -> tuple[bool, float, dict[str, Any]]:
    """Classify whether a photo is likely a screenshot using weighted signals.

    Returns:
        Tuple ``(is_screenshot, score, signals_dict)`` where ``score`` is clamped to ``[0.0, 1.0]``.
    """
    if category != "photo":
        return False, 0.0, {"skipped": f"category={category}"}

    signals: dict[str, float] = {}
    name = path.name
    parent_low = " ".join(p.lower() for p in path.parts[:-1])
    ext = path.suffix.lower()

    if _FILENAME_RE.search(name):
        signals["filename_pattern"] = 0.55

    if any(kw in parent_low for kw in _FOLDER_KEYWORDS):
        signals["folder_keyword"] = 0.50

    has_cam_exif = _has_camera_exif(raw_exif)
    if ext == ".png" and not has_cam_exif:
        signals["png_no_camera_exif"] = 0.25
    elif ext in {".jpg", ".jpeg", ".webp"} and not has_cam_exif:
        signals["no_camera_exif"] = 0.08

    if has_cam_exif:
        signals["has_camera_exif_penalty"] = -0.55

    software = str(raw_exif.get("Software") or raw_exif.get("EXIF:Software") or "").lower()
    user_comment = str(raw_exif.get("UserComment") or raw_exif.get("EXIF:UserComment") or "").lower()
    if any(hint in software or hint in user_comment for hint in _SOFTWARE_HINTS):
        signals["software_hint"] = 0.40

    if _matches_screen_geometry(width, height) and not has_cam_exif:
        signals["screen_dimensions"] = 0.20

    # iOS commonly names screenshots IMG_1234.PNG
    if re.match(r"^IMG_\d{4,6}\.PNG$", name, re.IGNORECASE) and not has_cam_exif:
        signals["ios_img_png"] = 0.35

    score = max(0.0, min(1.0, round(sum(signals.values()), 3)))
    return score >= threshold, score, signals
