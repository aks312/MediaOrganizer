"""Precedence-based true capture date resolver with confidence grading."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

_MIN_VALID_YEAR = 1975
_FILENAME_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # e.g., IMG_20240815_143022, PXL_20240815_143022123, 20240815 143022, VID-20240815-143022
    (
        re.compile(
            r"(?<!\d)(20\d{2}|19\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])[T _-]+([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?!\d)"
        ),
        "ymdhms",
    ),
    # e.g., Screenshot 2026-12-24 185427.png, 2026-12-24_185427, 2026-12-24-185427
    (
        re.compile(
            r"(?<!\d)(20\d{2}|19\d{2})[-_.](0[1-9]|1[0-2])[-_.](0[1-9]|[12]\d|3[01])[T _-]+([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?!\d)"
        ),
        "ymdhms",
    ),
    # e.g., Screenshot_2024-08-15-14-30-22 or 2024-08-15 14.30.22
    (
        re.compile(
            r"(?<!\d)(20\d{2}|19\d{2})[-_.](0[1-9]|1[0-2])[-_.](0[1-9]|[12]\d|3[01])[T _-]+([01]\d|2[0-3])[-_.:]([0-5]\d)[-_.:]([0-5]\d)(?!\d)"
        ),
        "ymdhms",
    ),
    # e.g., WhatsApp Image 2024-08-15 at 14.30.22
    (
        re.compile(
            r"(?<!\d)(20\d{2}|19\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\s+at\s+([01]?\d|2[0-3])[.:]([0-5]\d)[.:]([0-5]\d)",
            re.IGNORECASE,
        ),
        "ymdhms",
    ),
    # e.g., IMG-20240815-WA0001
    (
        re.compile(r"(?<!\d)(20\d{2}|19\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?=[-_.]|WA|\D|$)"),
        "ymd",
    ),
    # e.g., 2024-08-15
    (
        re.compile(r"(?<!\d)(20\d{2}|19\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)"),
        "ymd",
    ),
)

_EXIF_DATE_KEYS: tuple[tuple[str, str], ...] = (
    ("SubSecDateTimeOriginal", "high"),
    ("EXIF:SubSecDateTimeOriginal", "high"),
    ("DateTimeOriginal", "high"),
    ("EXIF:DateTimeOriginal", "high"),
    ("SubSecCreateDate", "high"),
    ("CreateDate", "high"),
    ("EXIF:CreateDate", "high"),
    ("QuickTime:CreationDate", "high"),
    ("QuickTime:CreateDate", "high"),
    ("QuickTime:MediaCreateDate", "high"),
    ("MediaCreateDate", "high"),
    ("TrackCreateDate", "medium"),
    ("XMP:DateCreated", "high"),
    ("XMP:CreateDate", "high"),
    ("DateCreated", "high"),
    ("ModifyDate", "medium"),
    ("EXIF:ModifyDate", "medium"),
    ("DateTime", "medium"),
)


def parse_metadata_datetime(value: Any) -> datetime | None:
    """Parse common EXIF, QuickTime, and ISO date strings, rejecting bogus epoch dates."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw or raw.startswith("0000") or raw in {"1904:01:01 00:00:00", "1970:01:01 00:00:00"}:
        return None

    # Handle EXIF YYYY:MM:DD HH:MM:SS(.sss)(+ZZ:ZZ)
    cleaned = raw.replace("Z", "+00:00")
    if len(cleaned) >= 19 and cleaned[4] == ":" and cleaned[7] == ":":
        cleaned = cleaned[:4] + "-" + cleaned[5:7] + "-" + cleaned[8:]
    # Strip trailing timezone like +0530 -> +05:30
    tz_match = re.search(r"([+-])(\d{2})(\d{2})$", cleaned)
    if tz_match and ":" not in cleaned[-6:]:
        cleaned = f"{cleaned[:-5]}{tz_match.group(1)}{tz_match.group(2)}:{tz_match.group(3)}"

    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.fromisoformat(cleaned) if fmt is None else datetime.strptime(cleaned[:19], fmt)
            if _is_valid_capture_dt(dt):
                return dt
        except ValueError:
            continue
    return None


def _is_valid_capture_dt(dt: datetime) -> bool:
    """Validate year bounds against plausible camera history (rejecting far-future clock bugs)."""
    now_year = datetime.now(UTC).year + 2
    return _MIN_VALID_YEAR <= dt.year <= now_year


def parse_date_from_filename(file_name: str) -> datetime | None:
    """Extract a probable capture date from common camera/phone/WhatsApp filenames."""
    for pattern, kind in _FILENAME_PATTERNS:
        match = pattern.search(file_name)
        if not match:
            continue
        try:
            if kind == "ymdhms":
                y, mo, d, h, mi, s = (int(g) for g in match.groups())
                dt = datetime(y, mo, d, h, mi, s)
            else:
                y, mo, d = (int(g) for g in match.groups())
                dt = datetime(y, mo, d, 0, 0, 0)
            if _is_valid_capture_dt(dt):
                return dt
        except ValueError:
            continue
    return None


def _lookup_tag(raw_exif: dict[str, Any], key: str) -> Any:
    """Look up an exact or group-stripped tag inside an ExifTool dictionary."""
    if key in raw_exif:
        return raw_exif[key]
    suffix = key.split(":")[-1]
    for k, v in raw_exif.items():
        if k.split(":")[-1] == suffix:
            return v
    return None


def resolve_capture_date(
    *,
    file_name: str,
    raw_exif: dict[str, Any],
    raw_ffprobe: dict[str, Any],
    ctime_ns: int,
    mtime_ns: int,
) -> tuple[str | None, str, str]:
    """Resolve the true capture date using strict precedence rules.

    Returns:
        Tuple ``(iso_datetime, source_label, confidence)`` where confidence is
        ``"high"``, ``"medium"``, ``"low"``, or ``"none"``.
    """
    # 1. EXIF / QuickTime / XMP metadata tags.
    for key, conf in _EXIF_DATE_KEYS:
        val = _lookup_tag(raw_exif, key)
        dt = parse_metadata_datetime(val)
        if dt is not None:
            return dt.replace(microsecond=0).isoformat(), key, conf

    # 2. ffprobe video container creation_time.
    fmt_tags = (raw_ffprobe.get("format") or {}).get("tags") or {}
    for k in ("com.apple.quicktime.creationdate", "creation_time", "date"):
        val = fmt_tags.get(k) or fmt_tags.get(k.upper())
        dt = parse_metadata_datetime(val)
        if dt is not None:
            return dt.replace(microsecond=0).isoformat(), f"ffprobe:{k}", "high"

    # 3. Filename date regex.
    fn_dt = parse_date_from_filename(file_name)
    if fn_dt is not None:
        return fn_dt.replace(microsecond=0).isoformat(), "filename", "medium"

    # 4. Earliest trustworthy filesystem timestamp.
    candidates: list[tuple[datetime, str]] = []
    for ns, label in ((mtime_ns, "fs_mtime"), (ctime_ns, "fs_ctime")):
        if ns and ns > 0:
            try:
                dt = datetime.fromtimestamp(ns / 1_000_000_000, tz=UTC).replace(tzinfo=None)
                if _is_valid_capture_dt(dt):
                    candidates.append((dt, label))
            except (OSError, OverflowError, ValueError):
                continue

    if candidates:
        best_dt, best_label = min(candidates, key=lambda pair: pair[0])
        return best_dt.replace(microsecond=0).isoformat(), best_label, "low"

    return None, "none", "none"
