"""5-Layer deterministic device recognition engine with platform classification & alias support.

Layers:
    1. Authoritative hardware metadata (EXIF/QuickTime/XMP/MakerNotes), stripping junk
       folder prefixes (e.g., ``264 ILCE-3000`` -> ``Sony ILCE-3000``) & duplicated makes.
    2. Extensive hardware model & codename registry across Android, iOS, Camera, Action_Cam,
       Drone, and PC.
    3. Camera/editing app blocklist (e.g., ``1998 Cam``, ``Snapseed``, ``Lightroom``) so app
       names are stored separately in ``capture_app`` and never falsely become hardware cameras.
    4. Strict allowlisted folder-path heuristics extracting only the matched hardware token.
    5. Persistent user ``device_aliases`` table (and optional metadata-only AI resolver).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PLATFORMS: tuple[str, ...] = ("Android", "iOS", "Camera", "PC", "Action_Cam", "Drone", "Other")


@dataclass(slots=True, frozen=True)
class DeviceDetection:
    """Full output of the 5-layer device detector."""

    raw_make: str | None
    raw_model: str | None
    normalized_device: str
    device_source: str  # "alias" | "metadata" | "filename_pattern" | "folder_hint" | "folder_ancestor" | "folder_consensus" | "folder_time_proximity" | "downloaded_video" | "app_only" | "none"
    platform: str  # "Android" | "iOS" | "Camera" | "PC" | "Action_Cam" | "Drone" | "Other"
    capture_app: str = ""
    is_downloaded_video: bool = False
    is_social_media: bool = False
    is_screen_recording: bool = False


@dataclass(slots=True, frozen=True)
class DeviceRedetectSummary:
    """Summary returned after instant DB-only 5-layer + video + folder-consensus re-detection."""

    checked: int
    updated: int
    apps_detected: int
    platforms_assigned: int
    affected_file_ids: list[int]
    resolved_from_unknown: int = 0
    via_video_tags: int = 0
    via_ancestor: int = 0
    via_consensus: int = 0
    via_time_proximity: int = 0
    downloaded_videos: int = 0
    social_videos: int = 0
    screen_recordings: int = 0


# Common raw identifier -> friendly canonical display name.
_APPLE_MODELS: dict[str, str] = {
    "iphone10,1": "iPhone 8",
    "iphone10,4": "iPhone 8",
    "iphone10,2": "iPhone 8 Plus",
    "iphone10,5": "iPhone 8 Plus",
    "iphone10,3": "iPhone X",
    "iphone10,6": "iPhone X",
    "iphone11,2": "iPhone XS",
    "iphone11,8": "iPhone XR",
    "iphone12,1": "iPhone 11",
    "iphone12,3": "iPhone 11 Pro",
    "iphone12,5": "iPhone 11 Pro Max",
    "iphone13,2": "iPhone 12",
    "iphone13,3": "iPhone 12 Pro",
    "iphone13,4": "iPhone 12 Pro Max",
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
    "sm-a546": "Galaxy A54",
    "sm-a556": "Galaxy A55",
    "sm-f946": "Galaxy Z Fold5",
    "sm-f731": "Galaxy Z Flip5",
}

# Android / Samsung / GCam / Pixel / Vivo / ASUS codenames -> (canonical_name, platform).
_CODENAME_MODELS: dict[str, tuple[str, str]] = {
    "dm1q": ("Samsung_Galaxy_S23", "Android"),
    "dm2q": ("Samsung_Galaxy_S23_Plus", "Android"),
    "dm3q": ("Samsung_Galaxy_S23_Ultra", "Android"),
    "e1q": ("Samsung_Galaxy_S24", "Android"),
    "e2q": ("Samsung_Galaxy_S24_Plus", "Android"),
    "e3q": ("Samsung_Galaxy_S24_Ultra", "Android"),
    "e1s": ("Samsung_Galaxy_S24", "Android"),
    "e2s": ("Samsung_Galaxy_S24_Plus", "Android"),
    "pa1q": ("Samsung_Galaxy_S25", "Android"),
    "pa2q": ("Samsung_Galaxy_S25_Plus", "Android"),
    "pa3q": ("Samsung_Galaxy_S25_Ultra", "Android"),
    "r0q": ("Samsung_Galaxy_S22", "Android"),
    "g0q": ("Samsung_Galaxy_S22_Plus", "Android"),
    "b0q": ("Samsung_Galaxy_S22_Ultra", "Android"),
    "o1q": ("Samsung_Galaxy_S21", "Android"),
    "t2q": ("Samsung_Galaxy_S21_Plus", "Android"),
    "p3q": ("Samsung_Galaxy_S21_Ultra", "Android"),
    "husky": ("Google_Pixel_8_Pro", "Android"),
    "shiba": ("Google_Pixel_8", "Android"),
    "cheetah": ("Google_Pixel_7_Pro", "Android"),
    "panther": ("Google_Pixel_7", "Android"),
    "komodo": ("Google_Pixel_9_Pro_XL", "Android"),
    "caiman": ("Google_Pixel_9_Pro", "Android"),
    "tokay": ("Google_Pixel_9", "Android"),
    "v2227": ("Vivo_X90_Pro", "Android"),
    "v2309": ("Vivo_X100_Pro", "Android"),
    "v2324": ("Vivo_X100", "Android"),
    "v2405": ("Vivo_X200_Pro", "Android"),
    "asus_z01rd": ("ASUS ZenFone 5Z", "Android"),
    "asus_z01r_1": ("ASUS ZenFone 5Z", "Android"),
    "asus_z01r": ("ASUS ZenFone 5Z", "Android"),
    "zs620kl": ("ASUS ZenFone 5Z", "Android"),
    "asus_i001": ("ASUS ROG Phone II", "Android"),
    "asus_i003": ("ASUS ROG Phone 3", "Android"),
    "asus_i005": ("ASUS ROG Phone 5", "Android"),
    "asus_i006": ("ASUS ZenFone 8", "Android"),
    "asus_ai2202": ("ASUS ZenFone 9", "Android"),
    "asus_ai2302": ("ASUS ZenFone 10", "Android"),
}

# Explicit camera / filter / editing app blocklist (Layer 3 anti-false-positive guard).
_APP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b1998\s*cam\b", re.I), "1998 Cam"),
    (re.compile(r"\bhuji\s*cam\b", re.I), "Huji Cam"),
    (re.compile(r"\bb612\b", re.I), "B612"),
    (re.compile(r"\bsnow\b", re.I), "Snow"),
    (re.compile(r"\bsnapseed\b", re.I), "Snapseed"),
    (re.compile(r"\blightroom\b", re.I), "Lightroom"),
    (re.compile(r"\bvsco\b", re.I), "VSCO"),
    (re.compile(r"\bpicsart\b", re.I), "PicsArt"),
    (re.compile(r"\bcanva\b", re.I), "Canva"),
    (re.compile(r"\bphotoshop\b", re.I), "Photoshop"),
    (re.compile(r"\binstagram\b", re.I), "Instagram"),
    (re.compile(r"\bwhatsapp\b", re.I), "WhatsApp"),
    (re.compile(r"\bsnapchat\b", re.I), "Snapchat"),
    (re.compile(r"\btelegram\b", re.I), "Telegram"),
    (re.compile(r"\bremini\b", re.I), "Remini"),
    (re.compile(r"\bprisma\b", re.I), "Prisma"),
    (re.compile(r"\bfoodie\b", re.I), "Foodie"),
    (re.compile(r"\bbeauty\s*plus\b", re.I), "BeautyPlus"),
    (re.compile(r"\bretrica\b", re.I), "Retrica"),
    (re.compile(r"\bcapcut\b", re.I), "CapCut"),
    (re.compile(r"\binshot\b", re.I), "InShot"),
    (re.compile(r"\b(gcam|agc|lmc|mgc)\b", re.I), "GCam"),
)

_WINDOWS_SNIP_RE = re.compile(
    r"^screenshot[\s_]+(20\d{2}|19\d{2})[-_.](0[1-9]|1[0-2])[-_.](0[1-9]|[12]\d|3[01])[\s_-]+([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?:\s*\(\d+\))?\.(png|jpg|jpeg)$",
    re.IGNORECASE,
)
_WINDOWS_SCREENSHOT_NUM_RE = re.compile(r"^screenshot\s*\(\d+\)\.(png|jpg|jpeg)$", re.IGNORECASE)
_MACOS_SCREENSHOT_RE = re.compile(
    r"^screen\s?shot[\s_]+\d{4}-\d{2}-\d{2}\s+at\s+\d{1,2}\.\d{2}\.\d{2}", re.IGNORECASE
)
_LEADING_GARBAGE_NUM_RE = re.compile(r"^\d{2,4}[\s_-]+(?=[A-Za-z])")

# Strict validated hardware folder patterns (Layer 4) — extracts ONLY the matched token.
_FOLDER_DEVICE_HINTS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\b(iphone\s*\d{1,2}(?:\s*(?:pro\s*max|pro|plus|mini|se))?)\b", re.I), "Apple", "iOS"),
    (re.compile(r"\b(ipad(?:\s*(?:pro|air|mini))?)\b", re.I), "Apple", "iOS"),
    (re.compile(r"\b(pixel\s*\d{1,2}(?:\s*(?:pro\s*xl|pro|a))?)\b", re.I), "Google", "Android"),
    (re.compile(r"\b(galaxy\s*[samz]\d{1,2}(?:\s*(?:ultra|plus|\+|fe))?)\b", re.I), "Samsung", "Android"),
    (re.compile(r"\b(asus[_\s-]*z01rd?|asus[_\s-]*z01r_1|zenfone\s*\w+|rog\s*phone\s*\w+)\b", re.I), "ASUS", "Android"),
    (re.compile(r"\b(oneplus\s*\d{1,2}(?:\s*(?:pro|r|t))?)\b", re.I), "OnePlus", "Android"),
    (re.compile(r"\b(ilce-[a-z0-9]+|dsc-[a-z0-9]+|zv-[a-z0-9]+)\b", re.I), "Sony", "Camera"),
    (re.compile(r"\b(eos[\s_-]*(?:digital|[a-z0-9]{1,8}))\b", re.I), "Canon", "Camera"),
    (re.compile(r"\b(fujifilm|finepix\s*\w+|gfx\s*\w+)\b", re.I), "Fujifilm", "Camera"),
    (re.compile(r"\b(nikon[\s_-]*(?:z|d)[a-z0-9]+)\b", re.I), "Nikon", "Camera"),
    (re.compile(r"\b(gopro(?:\s*hero\s*\d{1,2})?)\b", re.I), "GoPro", "Action_Cam"),
    (re.compile(r"\b(insta360(?:\s*\w+)?)\b", re.I), "Insta360", "Action_Cam"),
    (re.compile(r"\b(dji\s*osmo\s*action\s*\d?)\b", re.I), "DJI", "Action_Cam"),
    (re.compile(r"\b(dji(?:\s*(?:mini|mavic|air|phantom|fpv|neo)\s*[a-z0-9]{0,6})?)\b", re.I), "DJI", "Drone"),
)

_ANDROID_MODEL_PREFIX_RE = re.compile(
    r"^(sm-|cph\d|le\d{4}|in\d{4}|hd\d{4}|kb\d{4}|ne\d{4}|m2[01]\d|2[1234]\d{2}|v2\d{3}|rmx\d|xt\d|a\d{3}|moto\s)",
    re.I,
)
_SONY_MODEL_RE = re.compile(r"^(ilce-|ilme-|dsc-|zv-|hdr-|fdr-)", re.I)
_CANON_MODEL_RE = re.compile(r"^(eos|powershot|ixus|digital\s*ixus)", re.I)
_NIKON_MODEL_RE = re.compile(r"^(nikon\s*)?(d\d{2,4}|z\s?\d|coolpix)", re.I)
_FUJI_MODEL_RE = re.compile(r"^(x-[a-z0-9]+|gfx|finepix|x100)", re.I)


def _lookup_tag(raw: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        if key in raw and raw[key]:
            return str(raw[key]).strip()
        suffix = key.split(":")[-1].lower()
        for k, v in raw.items():
            if k.split(":")[-1].lower() == suffix and v:
                return str(v).strip()
    return None


_VIDEO_EXTENSIONS = frozenset(
    {
        ".mp4", ".mov", ".m4v", ".mkv", ".avi", ".wmv", ".flv", ".webm",
        ".mpg", ".mpeg", ".m2v", ".mts", ".m2ts", ".ts", ".3gp", ".3g2",
        ".asf", ".ogv", ".insv", ".lrv",
    }
)
_DOWNLOAD_ONLY_EXTS = frozenset({".mkv", ".flv", ".wmv"})
_RELEASE_TOKEN_RE = re.compile(
    r"(?i)(?:^|[\s._\-(\[])(?:"
    r"1080p|720p|2160p|4k|bluray|blu[\s._-]?ray|brrip|web[\s._-]?dl|webrip|hdrip|"
    r"x264|x265|hevc|aac|dual[\s._-]?audio|hindi|yify|rarbg|esub|"
    r"s\d{2}e\d{2}|episode|movie|trailer|youtube|ytdl"
    r")(?:$|[\s._\-)\]])"
)
_ENCODER_DL_RE = re.compile(r"(?i)(?:lavf|handbrake|mkvmerge|ffmpeg)")
_WHATSAPP_VID_RE = re.compile(r"^vid[-_]\d{8}[-_]wa\d+", re.I)
_WHATSAPP_IMG_RE = re.compile(r"^img[-_]\d{8}[-_]wa\d+", re.I)
_CANON_MVI_RE = re.compile(r"^mvi_\d{3,6}\.(mp4|mov|m4v|avi)$", re.I)
_PIXEL_VID_RE = re.compile(r"^pxl_\d{8}_", re.I)
_GOPRO_VID_RE = re.compile(r"^(?:gx\d{6}|gh\d{6}|gopr\d{4})\.(mp4|mov)$", re.I)
_DJI_VID_RE = re.compile(r"^dji_\d{4,}", re.I)
_SCREEN_REC_RE = re.compile(r"^(?:screen[\s_-]?recording|screen-\d|svid_|rpreplay_)", re.I)
_SOCIAL_APPS = frozenset({"WhatsApp", "Telegram", "Instagram", "Snapchat"})

_EXCLUDED_CONSENSUS_DIRS: frozenset[str] = frozenset(
    {
        "whatsapp", "telegram", "downloads", "download", "pictures", "desktop",
        "screenshots", "screenshot", "backup", "backups", "misc", "shared", "all",
        "instagram", "snapchat", "facebook", "social", "social_apps", "media",
        "videos", "photos", "unsorted",
    }
)
_CAMERA_SUBFOLDER_NAMES: frozenset[str] = frozenset(
    {"stream", "clip", "thmbnl", "bdmv", "avchd", "private", "dcim"}
)


def _collect_ffprobe_tags(raw_ffprobe: dict[str, Any]) -> dict[str, Any]:
    """Merge ``format.tags`` and ``streams[].tags`` from ffprobe JSON into one dict."""
    merged: dict[str, Any] = {}
    if not isinstance(raw_ffprobe, dict):
        return merged
    fmt_tags = (raw_ffprobe.get("format") or {}).get("tags") or {}
    if isinstance(fmt_tags, dict):
        merged.update(fmt_tags)
    for stream in raw_ffprobe.get("streams") or []:
        if isinstance(stream, dict):
            s_tags = stream.get("tags") or {}
            if isinstance(s_tags, dict):
                for k, v in s_tags.items():
                    if k not in merged and v not in (None, ""):
                        merged[k] = v
    return merged


def _infer_vendor_from_video_tags(raw_exif: dict[str, Any], ffp_tags: dict[str, Any]) -> tuple[str | None, str | None, str, str] | None:
    """Inspect QuickTime VendorID, CompressorName, HandlerDescription, and Samsung/Xiaomi tags."""
    for k, v in ffp_tags.items():
        kl = k.lower()
        if not v:
            continue
        if kl.startswith("com.samsung.android."):
            return ("Samsung", "Galaxy", "Samsung Galaxy", "Android")
        if kl.startswith("com.xiaomi."):
            return ("Xiaomi", "Xiaomi Phone", "Xiaomi Phone", "Android")

    vendor = _lookup_tag(raw_exif, "QuickTime:VendorID", "VendorID") or ""
    handler = (
        _lookup_tag(
            raw_exif,
            "QuickTime:HandlerDescription",
            "HandlerDescription",
            "QuickTime:CompressorName",
            "CompressorName",
        )
        or _lookup_tag(ffp_tags, "handler_name", "encoder")
        or ""
    )
    blob = f"{vendor} {handler}".lower()
    if not blob.strip():
        return None
    if vendor.strip().lower() == "appl" or "apple video media handler" in blob or "core media video" in blob:
        return ("Apple", "iPhone", "Apple iPhone", "iOS")
    if "gopro" in blob:
        return ("GoPro", "GoPro", "GoPro", "Action_Cam")
    if "dji" in blob:
        return ("DJI", "DJI", "DJI", "Drone")
    if "canon" in blob:
        return ("Canon", "Camera", "Canon Camera", "Camera")
    if "sony" in blob:
        return ("Sony", "Camera", "Sony Camera", "Camera")
    if "samsung" in blob:
        return ("Samsung", "Galaxy", "Samsung Galaxy", "Android")
    return None


def detect_downloaded_video(
    abs_path: str | Path,
    raw_exif: dict[str, Any],
    raw_ffprobe: dict[str, Any],
    *,
    duration_sec: float | None = None,
    has_hw_metadata: bool = False,
) -> bool:
    """Detect downloaded movies, release encodes, or long FFmpeg/HandBrake clips without camera tags."""
    if has_hw_metadata:
        return False
    p = Path(abs_path)
    ext = p.suffix.lower()
    if ext not in _VIDEO_EXTENSIONS:
        return False
    if ext in _DOWNLOAD_ONLY_EXTS:
        return True
    if _RELEASE_TOKEN_RE.search(p.stem):
        return True

    ffp_tags = _collect_ffprobe_tags(raw_ffprobe)
    dur = duration_sec
    if dur is None:
        raw_d = (raw_ffprobe.get("format") or {}).get("duration") or _lookup_tag(
            raw_exif, "Duration", "QuickTime:Duration", "Composite:Duration"
        )
        if raw_d is not None:
            try:
                dur = float(raw_d)
            except (TypeError, ValueError):
                dur = None
    encoder = (
        _lookup_tag(ffp_tags, "encoder")
        or _lookup_tag(raw_exif, "QuickTime:Software", "XMP:CreatorTool", "Software", "Encoder")
        or ""
    )
    return bool(dur is not None and dur >= 1500.0 and _ENCODER_DL_RE.search(encoder))


def _detect_app_name(text: str | None) -> str:
    if not text:
        return ""
    for pat, label in _APP_PATTERNS:
        if pat.search(text):
            return label
    return ""


def _strip_garbage_prefix(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw.strip())
    # Only strip leading numeric prefix when followed by a recognized camera/phone token or letters.
    stripped = _LEADING_GARBAGE_NUM_RE.sub("", cleaned)
    if stripped and (_SONY_MODEL_RE.match(stripped) or _CANON_MODEL_RE.match(stripped) or _FUJI_MODEL_RE.match(stripped) or _NIKON_MODEL_RE.match(stripped) or re.match(r"^(iphone|ipad|galaxy|pixel|sm-|asus_|oneplus|gopro|dji|sony|canon|nikon|fujifilm)", stripped, re.I)):
        return stripped
    return cleaned


def _dedup_leading_brand(text: str) -> str:
    words = text.split()
    if len(words) >= 2 and words[0].lower() == words[1].lower():
        return " ".join(words[1:])
    return text


def classify_device_platform(
    device_name: str | None,
    make: str | None = "",
    model: str | None = "",
    capture_app: str | None = "",
) -> str:
    """Classify a device into ``Android | iOS | Camera | PC | Action_Cam | Drone | Other``."""
    combined = f"{device_name or ''} {make or ''} {model or ''}".strip().lower()
    if not combined or combined in {"unknown", "unknowndevice", "unknown device"}:
        return "Other"
    if _detect_app_name(device_name) and not any(
        b in combined for b in ("apple", "iphone", "samsung", "pixel", "oneplus", "sony", "canon", "nikon", "fujifilm", "asus", "xiaomi", "redmi", "vivo", "oppo", "realme", "motorola", "gopro", "dji")
    ):
        return "Other"
    if "windowspc" in combined or "windows pc" in combined or "macbook" in combined or "macos" in combined or "snipping" in combined or "sharex" in combined or "greenshot" in combined:
        return "PC"
    if "iphone" in combined or "ipad" in combined or "ipod" in combined or "apple " in combined:
        return "iOS"
    if "gopro" in combined or "insta360" in combined or "osmo action" in combined or "action cam" in combined:
        return "Action_Cam"
    if "dji" in combined or "mavic" in combined or "phantom" in combined:
        return "Drone"
    if any(
        b in combined
        for b in ("canon", "sony", "ilce-", "dsc-", "zv-", "nikon", "fujifilm", "fuji", "finepix", "gfx", "lumix", "panasonic", "olympus", "om system", "leica", "pentax", "hasselblad", "eos ")
    ):
        return "Camera"
    if any(
        b in combined
        for b in ("samsung", "galaxy", "android", "pixel", "oneplus", "asus", "zenfone", "rog phone", "xiaomi", "redmi", "poco", "vivo", "oppo", "realme", "motorola", "moto ", "nothing phone", "huawei", "honor", "nokia", "iqoo")
    ):
        return "Android"
    if model and _ANDROID_MODEL_PREFIX_RE.match(model.strip()):
        return "Android"
    if capture_app and combined in {capture_app.lower()}:
        return "Other"
    return "Other"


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
    if "asus" in low:
        return "ASUS"
    if "oneplus" in low:
        return "OnePlus"
    if "xiaomi" in low or "redmi" in low:
        return "Xiaomi"
    if "vivo" in low:
        return "Vivo"
    if "oppo" in low:
        return "Oppo"
    if "realme" in low:
        return "Realme"
    if "motorola" in low:
        return "Motorola"
    if "nothing" in low:
        return "Nothing"
    if "panasonic" in low or "lumix" in low:
        return "Panasonic"
    if "olympus" in low:
        return "Olympus"
    if "leica" in low:
        return "Leica"
    if "gopro" in low:
        return "GoPro"
    if "insta360" in low:
        return "Insta360"
    if "dji" in low:
        return "DJI"
    return make.strip()


def normalize_device_name(make: str | None, model: str | None) -> str:
    """Normalize raw EXIF make/model strings into a clean human-readable device name."""
    raw_make = _strip_garbage_prefix(make or "")
    raw_model = _strip_garbage_prefix(model or "")

    if not raw_make and not raw_model:
        return "Unknown"

    low_model = raw_model.lower()
    low_compact = re.sub(r"[\s-]+", "_", low_model)
    if low_model in _CODENAME_MODELS:
        return _CODENAME_MODELS[low_model][0]
    if low_compact in _CODENAME_MODELS:
        return _CODENAME_MODELS[low_compact][0]
    for code, (friendly, _plat) in _CODENAME_MODELS.items():
        if re.search(rf"(?<![a-z0-9]){re.escape(code)}(?![a-z0-9])", low_model):
            return friendly

    if low_model in _APPLE_MODELS:
        return f"Apple {_APPLE_MODELS[low_model]}"

    for prefix, friendly in _SAMSUNG_MODELS.items():
        if low_model.startswith(prefix):
            return f"Samsung {friendly}"

    # Infer brand for naked hardware model strings (e.g., "ILCE-3000" -> "Sony ILCE-3000").
    if not raw_make and raw_model:
        if _SONY_MODEL_RE.match(raw_model):
            return f"Sony {raw_model}"
        if _CANON_MODEL_RE.match(raw_model):
            return f"Canon {raw_model}" if not raw_model.lower().startswith("canon") else raw_model
        if _NIKON_MODEL_RE.match(raw_model):
            return f"Nikon {raw_model}" if not raw_model.lower().startswith("nikon") else raw_model
        if _FUJI_MODEL_RE.match(raw_model):
            return f"Fujifilm {raw_model}"

    if raw_make and raw_model:
        if raw_model.lower().startswith(raw_make.lower()):
            cleaned = raw_model
        else:
            brand = _normalize_brand(raw_make)
            if raw_model.lower().startswith(brand.lower()):
                cleaned = raw_model
            else:
                cleaned = f"{brand} {raw_model}"
    else:
        cleaned = raw_model or _normalize_brand(raw_make)

    cleaned = _dedup_leading_brand(re.sub(r"\s+", " ", cleaned).strip())
    cleaned = re.sub(r"(?i)apple\s+iphone", "Apple iPhone", cleaned)
    cleaned = re.sub(r"(?i)google\s+pixel", "Google Pixel", cleaned)
    cleaned = re.sub(r"(?i)eos[\s_-]+digital", "EOS Digital", cleaned)
    return cleaned


def _lookup_alias(
    aliases: dict[str, tuple[str, str]] | None,
    *candidates: str | None,
) -> tuple[str, str] | None:
    if not aliases:
        return None
    for cand in candidates:
        if not cand:
            continue
        key = cand.strip().lower()
        if key in aliases:
            return aliases[key]
    return None


def detect_device_ex(
    abs_path: str | Path,
    raw_exif: dict[str, Any],
    raw_ffprobe: dict[str, Any],
    *,
    aliases: dict[str, tuple[str, str]] | None = None,
    duration_sec: float | None = None,
    source_root_path: str | None = None,
) -> DeviceDetection:
    """Run the 5-layer + deep-video deterministic device recognition pipeline."""
    p = Path(abs_path)
    file_name = p.name
    ext = p.suffix.lower()
    ffp_tags = _collect_ffprobe_tags(raw_ffprobe)

    # Layer 1: Authoritative hardware tags across EXIF, QuickTime, XMP & ffprobe streams.
    make = _lookup_tag(
        raw_exif,
        "Make",
        "EXIF:Make",
        "IFD0:Make",
        "XMP:Make",
        "QuickTime:Make",
        "QuickTime:AndroidManufacturer",
        "com.apple.quicktime.make",
        "com.android.manufacturer",
    )
    model = _lookup_tag(
        raw_exif,
        "Model",
        "EXIF:Model",
        "IFD0:Model",
        "XMP:Model",
        "Canon:CanonModelID",
        "QuickTime:Model",
        "QuickTime:CameraModelName",
        "QuickTime:AndroidModel",
        "Android:Model",
        "com.apple.quicktime.model",
        "com.android.model",
    )
    software = _lookup_tag(
        raw_exif,
        "Software",
        "EXIF:Software",
        "IFD0:Software",
        "QuickTime:Software",
        "XMP:CreatorTool",
    )

    if not make or not model:
        make = make or _lookup_tag(
            ffp_tags, "com.apple.quicktime.make", "com.android.manufacturer", "make", "manufacturer"
        )
        model = model or _lookup_tag(
            ffp_tags, "com.apple.quicktime.model", "com.android.model", "model"
        )

    # Layer 3: App / Editor blocklist guard.
    capture_app = _detect_app_name(software) or _detect_app_name(model) or _detect_app_name(make)
    model_is_app = bool(model and _detect_app_name(model))
    make_is_app = bool(make and _detect_app_name(make))

    hw_make = None if make_is_app else make
    hw_model = None if model_is_app else model

    # Layer 5: Persistent user aliases (checked on raw tags first).
    alias_hit = _lookup_alias(
        aliases,
        hw_model,
        f"{hw_make or ''} {hw_model or ''}".strip(),
        model,
    )
    if alias_hit is not None:
        return DeviceDetection(make, model, alias_hit[0], "alias", alias_hit[1], capture_app)

    if hw_make or hw_model:
        norm = normalize_device_name(hw_make, hw_model)
        alias_norm = _lookup_alias(aliases, norm)
        if alias_norm is not None:
            return DeviceDetection(make, model, alias_norm[0], "alias", alias_norm[1], capture_app)
        plat = classify_device_platform(norm, hw_make, hw_model, capture_app)
        return DeviceDetection(make, model, norm, "metadata", plat, capture_app)

    # Deep video container vendor/handler/stream tags (QuickTime VendorID, HandlerDescription, Samsung/Xiaomi).
    if ext in _VIDEO_EXTENSIONS:
        vendor_hit = _infer_vendor_from_video_tags(raw_exif, ffp_tags)
        if vendor_hit is not None:
            v_make, v_model, v_norm, v_plat = vendor_hit
            alias_v = _lookup_alias(aliases, v_norm)
            if alias_v is not None:
                return DeviceDetection(v_make, v_model, alias_v[0], "alias", alias_v[1], capture_app)
            return DeviceDetection(v_make, v_model, v_norm, "metadata", v_plat, capture_app)

    # Social media filename signatures (WhatsApp photo/video).
    if _WHATSAPP_VID_RE.match(file_name) or _WHATSAPP_IMG_RE.match(file_name):
        return DeviceDetection(
            None, None, "Unknown", "app_only", "Other", "WhatsApp", is_social_media=True
        )

    # Screen recording video signatures.
    if ext in _VIDEO_EXTENSIONS and _SCREEN_REC_RE.match(file_name):
        low_fn = file_name.lower()
        if low_fn.startswith("rpreplay_"):
            return DeviceDetection(
                "Apple", "iOS_Screen", "iOS_Screen", "filename_pattern", "iOS", capture_app, is_screen_recording=True
            )
        if low_fn.startswith("svid_"):
            return DeviceDetection(
                "Samsung", "Samsung_Screen", "Samsung_Screen", "filename_pattern", "Android", capture_app, is_screen_recording=True
            )
        if "windows" in str(abs_path).lower():
            return DeviceDetection(
                None, "WindowsPC", "WindowsPC", "filename_pattern", "PC", capture_app, is_screen_recording=True
            )
        return DeviceDetection(
            None, "Android_Screen", "Android_Screen", "filename_pattern", "Android", capture_app, is_screen_recording=True
        )

    # Filename pattern detection for Windows Snipping Tool / macOS screenshots.
    if _WINDOWS_SNIP_RE.match(file_name) or _WINDOWS_SCREENSHOT_NUM_RE.match(file_name):
        alias_pc = _lookup_alias(aliases, "WindowsPC")
        if alias_pc is not None:
            return DeviceDetection(None, "WindowsPC", alias_pc[0], "alias", alias_pc[1], capture_app)
        return DeviceDetection(None, "WindowsPC", "WindowsPC", "filename_pattern", "PC", capture_app)
    if _MACOS_SCREENSHOT_RE.match(file_name):
        return DeviceDetection(None, "MacOS", "MacOS", "filename_pattern", "PC", capture_app)

    # High-confidence camera video filename signatures (ONLY when hardware metadata is absent).
    if ext in _VIDEO_EXTENSIONS:
        if _PIXEL_VID_RE.match(file_name):
            return DeviceDetection("Google", "Pixel", "Google Pixel", "filename_pattern", "Android", capture_app)
        if _GOPRO_VID_RE.match(file_name):
            return DeviceDetection("GoPro", "GoPro", "GoPro", "filename_pattern", "Action_Cam", capture_app)
        if _DJI_VID_RE.match(file_name):
            return DeviceDetection("DJI", "DJI", "DJI", "filename_pattern", "Drone", capture_app)
        if _CANON_MVI_RE.match(file_name):
            return DeviceDetection("Canon", "Camera", "Canon Camera", "filename_pattern", "Camera", capture_app)

    # Downloaded / release movies & non-camera clips (checked BEFORE weak folder hints).
    if detect_downloaded_video(
        abs_path,
        raw_exif,
        raw_ffprobe,
        duration_sec=duration_sec,
        has_hw_metadata=False,
    ):
        return DeviceDetection(
            None,
            None,
            "Downloaded_Media",
            "downloaded_video",
            "Other",
            capture_app,
            is_downloaded_video=True,
        )

    # Layer 4: Strict validated ancestor folder heuristics (extract ONLY hardware token!).
    path_str = str(abs_path)
    if source_root_path:
        # Walk folders from deepest parent up through source root name inclusive.
        walk_candidates = list(p.parts[:-1])[::-1]
        root_name = Path(source_root_path).name
        if root_name and root_name not in walk_candidates:
            walk_candidates.append(root_name)
        search_targets = walk_candidates
    else:
        search_targets = [path_str]

    for target in search_targets:
        for pattern, brand, plat in _FOLDER_DEVICE_HINTS:
            match = pattern.search(target)
            if match:
                token = re.sub(r"\s+", " ", match.group(1)).strip()
                norm = normalize_device_name(brand, token)
                alias_f = _lookup_alias(aliases, token, norm)
                if alias_f is not None:
                    return DeviceDetection(brand, token, alias_f[0], "alias", alias_f[1], capture_app)
                return DeviceDetection(brand, token, norm, "folder_hint", plat, capture_app)

    # Check folder path for social/camera apps if not already captured from EXIF tags.
    if not capture_app:
        capture_app = _detect_app_name(path_str)

    if capture_app:
        is_soc = capture_app in _SOCIAL_APPS
        return DeviceDetection(
            make, model, "Unknown", "app_only", "Other", capture_app, is_social_media=is_soc
        )

    return DeviceDetection(None, None, "Unknown", "none", "Other", "")


def detect_device(
    abs_path: str | Path,
    raw_exif: dict[str, Any],
    raw_ffprobe: dict[str, Any],
) -> tuple[str | None, str | None, str, str]:
    """Backward-compatible 4-tuple wrapper around :func:`detect_device_ex`."""
    det = detect_device_ex(abs_path, raw_exif, raw_ffprobe)
    return det.raw_make, det.raw_model, det.normalized_device, det.device_source


def _is_generic_or_excluded_folder(folder_path: Path) -> bool:
    return folder_path.name.strip().lower() in _EXCLUDED_CONSENSUS_DIRS


def _parse_iso_ts(raw_ts: str | None) -> float | None:
    if not raw_ts:
        return None
    from datetime import datetime

    try:
        return datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _compatible_prefix(file_name: str, device_name: str) -> bool:
    fn = file_name.lower()
    dev = device_name.lower()
    if fn.startswith("mvi_") or fn.startswith("img_"):
        return "canon" in dev or "iphone" in dev or "apple" in dev
    if fn.startswith("dscf"):
        return "fuji" in dev
    if fn.startswith(("dsc", "c00")):
        return "sony" in dev
    if fn.startswith("pxl_"):
        return "pixel" in dev or "google" in dev
    if fn.startswith("gopr") or fn.startswith(("gx", "gh")):
        return "gopro" in dev
    if fn.startswith("dji_"):
        return "dji" in dev
    if fn.startswith("vid_") or re.match(r"^\d{8}_\d{6}", fn):
        return any(b in dev for b in ("samsung", "galaxy", "google", "pixel", "oneplus", "xiaomi", "asus", "vivo", "oppo", "android"))
    return False


def _extract_ancestor_device(
    abs_path: Path,
    source_root: str | None,
    aliases: dict[str, tuple[str, str]],
) -> tuple[str, str, str] | None:
    """Step A fallback: inspect ancestor folders up to ``source_root`` inclusive."""
    parents = list(abs_path.parents)
    stop_norm = source_root.strip().lower().rstrip("\\/") if source_root else ""
    for par in parents:
        seg = par.name
        if not seg or seg.lower() in _EXCLUDED_CONSENSUS_DIRS:
            if stop_norm and str(par).strip().lower().rstrip("\\/") == stop_norm:
                break
            continue
        for pattern, brand, plat in _FOLDER_DEVICE_HINTS:
            m = pattern.search(seg)
            if m:
                token = re.sub(r"\s+", " ", m.group(1)).strip()
                norm = normalize_device_name(brand, token)
                alias_hit = _lookup_alias(aliases, token, norm)
                if alias_hit is not None:
                    return alias_hit[0], alias_hit[1], "alias"
                return norm, plat, "folder_ancestor"
        if stop_norm and str(par).strip().lower().rstrip("\\/") == stop_norm:
            break
    return None


def _compute_consensus(
    candidates: list[tuple[str, str]],
    folder_total: int,
) -> tuple[str, str] | None:
    """Return ``(device_name, platform)`` when dominance >= 80% & minimum authoritative count passes."""
    auth_total = len(candidates)
    if not ((auth_total >= 3) or (auth_total >= 2 and folder_total <= 5)):
        return None
    counts: dict[tuple[str, str], int] = {}
    for pair in candidates:
        counts[pair] = counts.get(pair, 0) + 1
    top_pair, top_count = max(counts.items(), key=lambda kv: kv[1])
    if (top_count / auth_total) >= 0.80:
        return top_pair
    return None


def redetect_devices_db_only(db: Any) -> DeviceRedetectSummary:
    """Re-run deep video tags, downloaded/social checks, Step A ancestor & Step B consensus in SQLite."""
    from collections import defaultdict

    aliases = db.get_device_aliases_map()
    rows = db.fetch_rows_for_device_redetect()

    # Working state per file ID after Pass 1 (deep tags, downloaded video, screen rec, aliases).
    working: dict[int, dict[str, Any]] = {}
    folder_auth: dict[str, list[tuple[str, str, float | None]]] = defaultdict(list)
    folder_totals: dict[str, int] = defaultdict(int)
    child_folders: dict[str, set[str]] = defaultdict(set)

    apps_found = 0
    plats_assigned = 0
    via_video_tags = 0
    via_ancestor = 0
    via_consensus = 0
    via_time_proximity = 0
    downloaded_cnt = 0
    social_cnt = 0
    screen_rec_cnt = 0

    for row in rows:
        fid = int(row["id"])
        p = Path(str(row["abs_path"]))
        parent_key = str(p.parent).lower().rstrip("\\/")
        grandparent_key = str(p.parent.parent).lower().rstrip("\\/")
        if grandparent_key and grandparent_key != parent_key:
            child_folders[grandparent_key].add(parent_key)
        folder_totals[parent_key] += 1

        cur_dev = str(row.get("normalized_device") or "Unknown")
        cur_src = str(row.get("device_source") or "none")
        cur_plat = str(row.get("device_platform") or "Other")
        cur_app = str(row.get("capture_app") or "")
        cur_dl = bool(row.get("is_downloaded_video", 0))
        cur_soc = bool(row.get("is_social_media", 0))
        cur_shot = bool(row.get("is_screenshot", 0))
        cur_junk = bool(row.get("is_junk", 0))
        src_root = str(row.get("source_root_path") or "") or None
        is_video = str(row.get("category") or "") == "video" or p.suffix.lower() in _VIDEO_EXTENSIONS
        ts_val = _parse_iso_ts(row.get("capture_date"))
        was_unknown = cur_dev in {"", "Unknown", "UnknownDevice"}

        new_dl = cur_dl
        new_soc = cur_soc
        new_shot = cur_shot

        if cur_src in {"manual_override", "alias"}:
            alias_hit = _lookup_alias(aliases, cur_dev)
            if alias_hit is not None:
                new_dev, new_plat, new_src, new_app = alias_hit[0], alias_hit[1], "alias", cur_app
            else:
                new_dev = cur_dev
                new_plat = cur_plat or classify_device_platform(cur_dev, row.get("camera_make"), row.get("camera_model"), cur_app)
                new_src = cur_src
                new_app = cur_app
        else:
            raw_exif: dict[str, Any] = {}
            raw_ffprobe: dict[str, Any] = {}
            exif_s = row.get("raw_exif_json")
            if isinstance(exif_s, str) and exif_s not in ("", "{}"):
                try:
                    raw_exif = json.loads(exif_s)
                except ValueError:
                    raw_exif = {}
            if row.get("camera_make") and "Make" not in raw_exif:
                raw_exif["Make"] = row["camera_make"]
            if row.get("camera_model") and "Model" not in raw_exif:
                raw_exif["Model"] = row["camera_model"]
            ffp_s = row.get("raw_ffprobe_json")
            if isinstance(ffp_s, str) and ffp_s not in ("", "{}"):
                try:
                    raw_ffprobe = json.loads(ffp_s)
                except ValueError:
                    raw_ffprobe = {}

            det = detect_device_ex(
                p,
                raw_exif,
                raw_ffprobe,
                aliases=aliases,
                duration_sec=float(row["duration_sec"]) if row.get("duration_sec") is not None else None,
                source_root_path=src_root,
            )
            new_dev, new_src, new_plat, new_app = (
                det.normalized_device,
                det.device_source,
                det.platform,
                det.capture_app,
            )
            new_dl = det.is_downloaded_video
            new_soc = det.is_social_media or cur_soc
            if det.is_screen_recording:
                new_shot = True
                if not cur_shot:
                    screen_rec_cnt += 1
            if was_unknown and new_dev not in {"Unknown", "Downloaded_Media"}:
                if is_video and new_src == "metadata":
                    via_video_tags += 1
                elif new_src == "folder_hint":
                    via_ancestor += 1

        if new_src in {"metadata", "alias"} and new_dev not in {"", "Unknown", "Downloaded_Media"} and not new_shot and not new_soc and not new_dl:
            folder_auth[parent_key].append((new_dev, new_plat, ts_val))

        working[fid] = {
            "path": p,
            "parent_key": parent_key,
            "grandparent_key": grandparent_key,
            "src_root": src_root,
            "ts": ts_val,
            "cur_dev": cur_dev,
            "cur_src": cur_src,
            "cur_plat": cur_plat,
            "cur_app": cur_app,
            "cur_dl": cur_dl,
            "cur_soc": cur_soc,
            "cur_shot": cur_shot,
            "is_junk": cur_junk,
            "was_unknown": was_unknown,
            "new_dev": new_dev,
            "new_src": new_src,
            "new_plat": new_plat,
            "new_app": new_app,
            "new_dl": new_dl,
            "new_soc": new_soc,
            "new_shot": new_shot,
        }

    # Pass 2: Fallback-only Step A (ancestor walk) & Step B (folder/subtree consensus + +/-15m proximity).
    for _fid, st in working.items():
        if st["is_junk"] or st["new_shot"] or st["new_soc"] or st["new_dl"]:
            continue
        if st["new_src"] in {"manual_override", "alias", "metadata", "downloaded_video"}:
            continue
        # Only infer for Unknown or generic Canon Camera MVI_ filename hints.
        is_generic_canon = st["new_dev"] == "Canon Camera" and st["new_src"] == "filename_pattern"
        if st["new_dev"] not in {"", "Unknown", "UnknownDevice"} and not is_generic_canon:
            continue

        p: Path = st["path"]
        parent_key: str = st["parent_key"]

        # Step A: Ancestor walk up to source_root_path inclusive.
        if st["new_dev"] in {"", "Unknown", "UnknownDevice"}:
            anc = _extract_ancestor_device(p, st["src_root"], aliases)
            if anc is not None:
                st["new_dev"], st["new_plat"], st["new_src"] = anc
                via_ancestor += 1
                continue

        # Step B: Exclude mixed/generic directories from consensus propagation.
        if _is_generic_or_excluded_folder(p.parent):
            continue

        exact_auth = [(d, pl) for d, pl, _t in folder_auth.get(parent_key, ())]
        exact_total = folder_totals.get(parent_key, 0)
        consensus = _compute_consensus(exact_auth, exact_total)

        if consensus is None and len(exact_auth) < 3:
            # Expand once to immediate child subfolders or sibling camera subfolders.
            expanded = list(exact_auth)
            expanded_total = exact_total
            for ch in child_folders.get(parent_key, ()):
                if Path(ch).name.lower() in _EXCLUDED_CONSENSUS_DIRS:
                    continue
                expanded.extend((d, pl) for d, pl, _t in folder_auth.get(ch, ()))
                expanded_total += folder_totals.get(ch, 0)
            if p.parent.name.lower() in _CAMERA_SUBFOLDER_NAMES or any(
                seg.lower() in _CAMERA_SUBFOLDER_NAMES for seg in p.parts[-4:-1]
            ):
                gp_key = st["grandparent_key"]
                for sib in child_folders.get(gp_key, ()):
                    if sib == parent_key or Path(sib).name.lower() in _EXCLUDED_CONSENSUS_DIRS:
                        continue
                    expanded.extend((d, pl) for d, pl, _t in folder_auth.get(sib, ()))
                    expanded_total += folder_totals.get(sib, 0)
            consensus = _compute_consensus(expanded, expanded_total)

        if consensus is not None:
            dev_c, plat_c = consensus
            if not is_generic_canon or "canon" in dev_c.lower():
                st["new_dev"] = dev_c
                st["new_plat"] = plat_c
                st["new_src"] = "folder_consensus"
                via_consensus += 1
                continue

        # Step B.4: Optional same-folder +/-15 min timestamp proximity boost (compatible prefix, unambiguous).
        if st["ts"] is not None:
            nearby: set[tuple[str, str]] = set()
            for dev_s, plat_s, ts_s in folder_auth.get(parent_key, ()):
                if ts_s is not None and abs(ts_s - st["ts"]) <= 900.0 and _compatible_prefix(p.name, dev_s):
                    nearby.add((dev_s, plat_s))
            if len(nearby) == 1:
                dev_p, plat_p = next(iter(nearby))
                st["new_dev"] = dev_p
                st["new_plat"] = plat_p
                st["new_src"] = "folder_time_proximity"
                via_time_proximity += 1

    meta_updates: list[tuple[str, str, int]] = []
    file_updates: list[tuple[str, str, int]] = []
    extra_file_flags: list[tuple[int, int, int]] = []
    screenshot_ids: list[int] = []
    affected: list[int] = []
    resolved_from_unknown = 0

    for fid, st in working.items():
        if st["new_app"]:
            apps_found += 1
        if st["new_plat"] and st["new_plat"] != "Other":
            plats_assigned += 1
        if st["new_dl"]:
            downloaded_cnt += 1
        if st["new_soc"]:
            social_cnt += 1
        if st["was_unknown"] and st["new_dev"] not in {"", "Unknown", "UnknownDevice"}:
            resolved_from_unknown += 1

        if st["new_dev"] != st["cur_dev"] or st["new_src"] != st["cur_src"]:
            meta_updates.append((st["new_dev"], st["new_src"], fid))
            affected.append(fid)
        if st["new_plat"] != st["cur_plat"] or st["new_app"] != st["cur_app"]:
            file_updates.append((st["new_plat"], st["new_app"], fid))
            if fid not in affected:
                affected.append(fid)
        if st["new_dl"] != st["cur_dl"] or st["new_soc"] != st["cur_soc"]:
            extra_file_flags.append((int(st["new_dl"]), int(st["new_soc"]), fid))
            if fid not in affected:
                affected.append(fid)
        if st["new_shot"] and not st["cur_shot"]:
            screenshot_ids.append(fid)
            if fid not in affected:
                affected.append(fid)

    if meta_updates or file_updates or extra_file_flags or screenshot_ids:
        db.apply_device_redetect_updates(
            meta_updates,
            file_updates,
            extra_file_flags=extra_file_flags or None,
            screenshot_ids=screenshot_ids or None,
        )

    return DeviceRedetectSummary(
        checked=len(rows),
        updated=len(affected),
        apps_detected=apps_found,
        platforms_assigned=plats_assigned,
        affected_file_ids=affected,
        resolved_from_unknown=resolved_from_unknown,
        via_video_tags=via_video_tags,
        via_ancestor=via_ancestor,
        via_consensus=via_consensus,
        via_time_proximity=via_time_proximity,
        downloaded_videos=downloaded_cnt,
        social_videos=social_cnt,
        screen_recordings=screen_rec_cnt,
    )
