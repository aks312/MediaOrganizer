"""Camera/phone device extractor, folder-path heuristic analyzer, and model normalizer."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# Common raw identifier -> friendly canonical display name.
_APPLE_MODELS: dict[str, str] = {
    "iphone14,2": "iPhone 13 Pro",
    "iphone14,3": "iPhone 13 Pro Max",
    "iphone14,4": "iPhone 13 mini",
    "iphone14,5": "iPhone 13",
    "iphone14,7": "iPhone 14",
    "iphone14,8": "iPhone 14 Plus",
    "iphone15,2": "iPhone 14 Pro",
    "iphone15,3": "iPhone 14 Pro Max",
    "iphone15,4": "iPhone 15",
    "iphone15,5": "iPhone 15 Plus",
    "iphone16,1": "iPhone 15 Pro",
    "iphone16,2": "iPhone 15 Pro Max",
    "iphone17,1": "iPhone 16 Pro",
    "iphone17,2": "iPhone 16 Pro Max",
    "iphone17,3": "iPhone 16",
    "iphone17,4": "iPhone 16 Plus",
}

_SAMSUNG_MODELS: dict[str, str] = {
    "sm-s908": "Galaxy S22 Ultra",
    "sm-s911": "Galaxy S23",
    "sm-s916": "Galaxy S23+",
    "sm-s918": "Galaxy S23 Ultra",
    "sm-s921": "Galaxy S24",
    "sm-s926": "Galaxy S24+",
    "sm-s928": "Galaxy S24 Ultra",
    "sm-s938": "Galaxy S25 Ultra",
    "sm-g998": "Galaxy S21 Ultra",
    "sm-g991": "Galaxy S21",
}

# Android / Samsung / GCam / Pixel / Vivo codenames -> clean normalized identifiers.
_CODENAME_MODELS: dict[str, str] = {
    "dm1q": "Samsung_Galaxy_S23",
    "dm2q": "Samsung_Galaxy_S23_Plus",
    "dm3q": "Samsung_Galaxy_S23_Ultra",
    "e1q": "Samsung_Galaxy_S24",
    "e2q": "Samsung_Galaxy_S24_Plus",
    "e3q": "Samsung_Galaxy_S24_Ultra",
    "e1s": "Samsung_Galaxy_S24",
    "e2s": "Samsung_Galaxy_S24_Plus",
    "pa1q": "Samsung_Galaxy_S25",
    "pa2q": "Samsung_Galaxy_S25_Plus",
    "pa3q": "Samsung_Galaxy_S25_Ultra",
    "r0q": "Samsung_Galaxy_S22",
    "g0q": "Samsung_Galaxy_S22_Plus",
    "b0q": "Samsung_Galaxy_S22_Ultra",
    "o1q": "Samsung_Galaxy_S21",
    "t2q": "Samsung_Galaxy_S21_Plus",
    "p3q": "Samsung_Galaxy_S21_Ultra",
    "husky": "Google_Pixel_8_Pro",
    "shiba": "Google_Pixel_8",
    "cheetah": "Google_Pixel_7_Pro",
    "panther": "Google_Pixel_7",
    "komodo": "Google_Pixel_9_Pro_XL",
    "caiman": "Google_Pixel_9_Pro",
    "tokay": "Google_Pixel_9",
    "v2227": "Vivo_X90_Pro",
    "v2309": "Vivo_X100_Pro",
    "v2324": "Vivo_X100",
    "v2405": "Vivo_X200_Pro",
}

_WINDOWS_SNIP_RE = re.compile(
    r"^screenshot[\s_]+(20\d{2}|19\d{2})[-_.](0[1-9]|1[0-2])[-_.](0[1-9]|[12]\d|3[01])[\s_-]+([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?:\s*\(\d+\))?\.(png|jpg|jpeg)$",
    re.IGNORECASE,
)
_WINDOWS_SCREENSHOT_NUM_RE = re.compile(r"^screenshot\s*\(\d+\)\.(png|jpg|jpeg)$", re.IGNORECASE)

_FOLDER_DEVICE_HINTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(iphone\s*\d{1,2}(?:\s*(?:pro\s*max|pro|plus|mini))?)\b", re.I), "Apple"),
    (re.compile(r"\b(pixel\s*\d{1,2}(?:\s*(?:pro\s*xl|pro|a))?)\b", re.I), "Google"),
    (re.compile(r"\b(galaxy\s*s\d{1,2}(?:\s*(?:ultra|plus|\+|fe))?)\b", re.I), "Samsung"),
    (re.compile(r"\b(oneplus\s*\d{1,2}(?:\s*(?:pro|r|t))?)\b", re.I), "OnePlus"),
    (re.compile(r"\b(gopro(?:\s*hero\s*\d{1,2})?)\b", re.I), "GoPro"),
    (re.compile(r"\b(dji(?:\s*(?:mini|mavic|air|osmo)\s*[\w\s]{0,8})?)\b", re.I), "DJI"),
    (re.compile(r"\b(sony\s*(?:a\d\w*|ilce-\w+))\b", re.I), "Sony"),
    (re.compile(r"\b(canon\s*(?:eos\s*)?[\w\s]{2,12})\b", re.I), "Canon"),
    (re.compile(r"\b(nikon\s*(?:z|d)[\w\s]{1,10})\b", re.I), "Nikon"),
    (re.compile(r"\b(whatsapp)\b", re.I), "WhatsApp"),
    (re.compile(r"\b(telegram)\b", re.I), "Telegram"),
)


def _lookup_tag(raw: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        if key in raw and raw[key]:
            return str(raw[key]).strip()
        suffix = key.split(":")[-1].lower()
        for k, v in raw.items():
            if k.split(":")[-1].lower() == suffix and v:
                return str(v).strip()
    return None


def normalize_device_name(make: str | None, model: str | None) -> str:
    """Normalize raw EXIF make/model strings into a clean human-readable device name."""
    raw_make = (make or "").strip()
    raw_model = (model or "").strip()

    if not raw_make and not raw_model:
        return "Unknown"

    low_model = raw_model.lower()
    if low_model in _CODENAME_MODELS:
        return _CODENAME_MODELS[low_model]
    for code, friendly in _CODENAME_MODELS.items():
        if re.search(rf"(?<![a-z0-9]){re.escape(code)}(?![a-z0-9])", low_model):
            return friendly

    if low_model in _APPLE_MODELS:
        return f"Apple {_APPLE_MODELS[low_model]}"

    for prefix, friendly in _SAMSUNG_MODELS.items():
        if low_model.startswith(prefix):
            return f"Samsung {friendly}"

    # Clean duplicate brand prefix (e.g., Make="Canon", Model="Canon EOS R5")
    if raw_make and raw_model:
        if raw_model.lower().startswith(raw_make.lower()):
            cleaned = raw_model
        else:
            brand = _normalize_brand(raw_make)
            cleaned = f"{brand} {raw_model}"
    else:
        cleaned = raw_model or _normalize_brand(raw_make)

    # Collapse Sony internal ILCE identifiers nicely.
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"(?i)apple\s+iphone", "Apple iPhone", cleaned)
    cleaned = re.sub(r"(?i)google\s+pixel", "Google Pixel", cleaned)
    return cleaned


def _normalize_brand(make: str) -> str:
    low = make.lower()
    if "apple" in low:
        return "Apple"
    if "samsung" in low:
        return "Samsung"
    if "google" in low:
        return "Google"
    if "sony" in low:
        return "Sony"
    if "canon" in low:
        return "Canon"
    if "nikon" in low:
        return "Nikon"
    if "fujifilm" in low or "fuji" in low:
        return "Fujifilm"
    if "oneplus" in low:
        return "OnePlus"
    if "gopro" in low:
        return "GoPro"
    if "dji" in low:
        return "DJI"
    return make.strip()


def detect_device(
    abs_path: str | Path,
    raw_exif: dict[str, Any],
    raw_ffprobe: dict[str, Any],
) -> tuple[str | None, str | None, str, str]:
    """Extract and normalize device make/model from metadata or folder-path heuristics.

    Returns:
        Tuple ``(raw_make, raw_model, normalized_device, device_source)``.
    """
    make = _lookup_tag(raw_exif, "Make", "EXIF:Make", "QuickTime:Make", "com.apple.quicktime.make")
    model = _lookup_tag(
        raw_exif,
        "Model",
        "EXIF:Model",
        "QuickTime:Model",
        "Android:Model",
        "com.apple.quicktime.model",
    )

    if not make or not model:
        fmt_tags = (raw_ffprobe.get("format") or {}).get("tags") or {}
        make = make or _lookup_tag(fmt_tags, "com.apple.quicktime.make", "make", "manufacturer")
        model = model or _lookup_tag(fmt_tags, "com.apple.quicktime.model", "model")

    if make or model:
        return make, model, normalize_device_name(make, model), "metadata"

    # Filename pattern detection for Windows Snipping Tool screenshots (no camera EXIF).
    file_name = Path(abs_path).name
    if _WINDOWS_SNIP_RE.match(file_name) or _WINDOWS_SCREENSHOT_NUM_RE.match(file_name):
        return None, "WindowsPC", "WindowsPC", "filename_pattern"

    # Folder-path heuristic fallback.
    path_str = str(abs_path)
    for pattern, brand in _FOLDER_DEVICE_HINTS:
        match = pattern.search(path_str)
        if match:
            hint = re.sub(r"\s+", " ", match.group(1)).strip()
            if brand in {"WhatsApp", "Telegram"}:
                return brand, None, brand, "folder_hint"
            if hint.lower().startswith(brand.lower()):
                return brand, hint, hint, "folder_hint"
            return brand, hint, f"{brand} {hint}", "folder_hint"

    return None, None, "Unknown", "none"
