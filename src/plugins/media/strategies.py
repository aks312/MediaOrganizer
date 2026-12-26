"""Configurable folder organization strategies and deterministic filename builder.

Filename convention:
    ``[screen_]{Device}_{YYYY-MM-DD_HHMMSS}_{OriginalStem}.{ext}``
with ``screen_`` always placed first for screenshots, deduplicated device/date tokens
when already present in ``OriginalStem``, and safe fallback to the sanitized original
filename when the rendered name exceeds ``context.max_filename_length``.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from src.core.paths import sanitize_windows_name
from src.core.plugin_base import (
    EnrichmentResult,
    ExportContext,
    FileRecord,
    FolderStrategy,
    MetadataRecord,
    NamingStrategy,
)

UNSORTED_NO_DATE_FOLDER = "Unsorted_NoDate"

_MONTH_NAMES = (
    "",
    "01-Jan",
    "02-Feb",
    "03-Mar",
    "04-Apr",
    "05-May",
    "06-Jun",
    "07-Jul",
    "08-Aug",
    "09-Sep",
    "10-Oct",
    "11-Nov",
    "12-Dec",
)


def _extract_dt(metadata: MetadataRecord | None) -> datetime | None:
    if metadata is None or not metadata.capture_date:
        return None
    try:
        dt = datetime.fromisoformat(metadata.capture_date.replace("Z", "+00:00"))
        if dt.year < 1975:
            return None
        return dt
    except ValueError:
        return None


def _base_prefix(
    file_record: FileRecord,
    metadata: MetadataRecord | None,
    context: ExportContext,
) -> Path | None:
    if context.split_screenshots and metadata is not None and metadata.is_screenshot:
        return Path("Screenshots")
    if context.split_videos and file_record.category == "video":
        return Path("Videos")
    return None


_FULL_MONTH_NAMES = (
    "",
    "01 - January",
    "02 - February",
    "03 - March",
    "04 - April",
    "05 - May",
    "06 - June",
    "07 - July",
    "08 - August",
    "09 - September",
    "10 - October",
    "11 - November",
    "12 - December",
)
_SOCIAL_APP_RE = re.compile(
    r"(whatsapp|telegram|signal|instagram|facebook|snapchat|messenger|wechat|viber)",
    re.IGNORECASE,
)


class HybridBucketStrategy(FolderStrategy):
    """Default hybrid bucket + chronological hierarchy.

    Produces:
    - ``Screenshots/YYYY/MM - MonthName``
    - ``RAW/YYYY/MM - MonthName``
    - ``Social_Apps/YYYY/MM - MonthName``
    - ``Camera_Roll/YYYY/MM - MonthName``
    - ``Unsorted_NoDate``
    """

    name = "hybrid_bucket"
    description = "Hybrid Bucket + Date (Camera_Roll / RAW / Screenshots / Social_Apps)"

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        dt = _extract_dt(metadata)
        if dt is None:
            return Path(UNSORTED_NO_DATE_FOLDER)

        date_part = Path(f"{dt.year:04d}", _FULL_MONTH_NAMES[dt.month])
        device_str = (metadata.normalized_device if metadata else None) or ""

        if metadata is not None and metadata.is_screenshot:
            bucket = "Screenshots"
        elif file_record.is_downloaded_video or (metadata is not None and metadata.is_downloaded_video):
            return Path("Downloaded_Videos", f"{dt.year:04d}")
        elif file_record.category == "raw":
            bucket = "RAW"
        elif (
            file_record.is_social_media
            or (metadata is not None and metadata.is_social_media)
            or _SOCIAL_APP_RE.search(file_record.abs_path)
            or _SOCIAL_APP_RE.search(device_str)
        ):
            bucket = "Social_Apps"
        elif context.split_videos and file_record.category == "video":
            bucket = "Videos"
        else:
            bucket = "Camera_Roll"
        return Path(bucket) / date_part


class DateYearMonthStrategy(FolderStrategy):
    name = "date_year_month"
    description = "YYYY / MM (e.g., 2024/08)"

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        prefix = _base_prefix(file_record, metadata, context)
        dt = _extract_dt(metadata)
        core = Path(f"{dt.year:04d}", f"{dt.month:02d}") if dt else Path(UNSORTED_NO_DATE_FOLDER)
        return prefix / core if prefix else core


class DateYearMonthNameStrategy(FolderStrategy):
    name = "date_year_month_name"
    description = "YYYY / MM-Mon (e.g., 2024/08-Aug)"

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        prefix = _base_prefix(file_record, metadata, context)
        dt = _extract_dt(metadata)
        core = Path(f"{dt.year:04d}", _MONTH_NAMES[dt.month]) if dt else Path(UNSORTED_NO_DATE_FOLDER)
        return prefix / core if prefix else core


class DateYearOnlyStrategy(FolderStrategy):
    name = "date_year_only"
    description = "YYYY only (e.g., 2024)"

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        prefix = _base_prefix(file_record, metadata, context)
        dt = _extract_dt(metadata)
        core = Path(f"{dt.year:04d}") if dt else Path(UNSORTED_NO_DATE_FOLDER)
        return prefix / core if prefix else core


class DeviceThenDateStrategy(FolderStrategy):
    name = "device_then_year_month"
    description = "Device / YYYY / MM (e.g., Apple iPhone 15 Pro/2024/08)"

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        prefix = _base_prefix(file_record, metadata, context)
        device = sanitize_windows_name(
            (metadata.normalized_device if metadata else None) or "Unknown Device"
        )
        dt = _extract_dt(metadata)
        date_part = (
            Path(f"{dt.year:04d}", f"{dt.month:02d}") if dt else Path(UNSORTED_NO_DATE_FOLDER)
        )
        plat = _resolve_platform(file_record, metadata)
        core = Path(plat, device) / date_part if context.group_by_platform else Path(device) / date_part
        return prefix / core if prefix else core


class CategoryThenDateStrategy(FolderStrategy):
    name = "category_then_year_month"
    description = "Category (Photos/Videos/RAW/Screenshots) / YYYY / MM"

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        if metadata is not None and metadata.is_screenshot:
            cat_folder = "Screenshots"
        elif file_record.is_downloaded_video or (metadata is not None and metadata.is_downloaded_video):
            cat_folder = "Downloaded_Videos"
        elif file_record.category == "video":
            cat_folder = "Videos"
        elif file_record.category == "raw":
            cat_folder = "RAW"
        else:
            cat_folder = "Photos"
        dt = _extract_dt(metadata)
        date_part = (
            Path(f"{dt.year:04d}", f"{dt.month:02d}") if dt else Path(UNSORTED_NO_DATE_FOLDER)
        )
        return Path(cat_folder) / date_part


class EventOrDateStrategy(FolderStrategy):
    name = "event_or_date"
    description = "YYYY / AI Event (falls back to YYYY/MM)"

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        prefix = _base_prefix(file_record, metadata, context)
        dt = _extract_dt(metadata)
        year_part = Path(f"{dt.year:04d}") if dt else Path(UNSORTED_NO_DATE_FOLDER)
        if enrichment is not None and enrichment.event_label.strip():
            event = sanitize_windows_name(enrichment.event_label.strip())
            core = year_part / event
        elif dt:
            core = year_part / f"{dt.month:02d}"
        else:
            core = year_part
        return prefix / core if prefix else core


_QUARTER_LABELS = (
    "",
    "Q1 (Jan-Mar)",
    "Q1 (Jan-Mar)",
    "Q1 (Jan-Mar)",
    "Q2 (Apr-Jun)",
    "Q2 (Apr-Jun)",
    "Q2 (Apr-Jun)",
    "Q3 (Jul-Sep)",
    "Q3 (Jul-Sep)",
    "Q3 (Jul-Sep)",
    "Q4 (Oct-Dec)",
    "Q4 (Oct-Dec)",
    "Q4 (Oct-Dec)",
)


class LocationYearStrategy(FolderStrategy):
    """Places / Country / State - City / YYYY (falls back cleanly when no GPS)."""

    name = "location_year"
    description = "Location -> Year (Places / Country / State - City / YYYY)"
    tooltip = (
        "Groups geotagged photos/videos under Places/Country/State - City/YYYY. "
        "Items without GPS go to No_Location/YYYY/MM - MonthName/ "
        "(or Screenshots/YYYY/MM - MonthName/ when Separate Screenshots is checked)."
    )

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        dt = _extract_dt(metadata)
        if dt is None:
            return Path(UNSORTED_NO_DATE_FOLDER)

        if context.split_screenshots and metadata is not None and metadata.is_screenshot:
            return Path("Screenshots", f"{dt.year:04d}", _FULL_MONTH_NAMES[dt.month])

        country = sanitize_windows_name(
            (metadata.location_country if metadata else None) or "", fallback=""
        )
        city = sanitize_windows_name(
            (metadata.location_city if metadata else None) or "", fallback=""
        )
        state = sanitize_windows_name(
            (metadata.location_state if metadata else None) or "", fallback=""
        )
        if country and city:
            place = f"{state} - {city}" if state and state.lower() != city.lower() else city
            core = Path("Places", country, sanitize_windows_name(place), f"{dt.year:04d}")
            if context.split_videos and file_record.category == "video":
                return Path("Videos") / core
            return core

        if context.split_videos and file_record.category == "video":
            return Path("Videos", f"{dt.year:04d}", _FULL_MONTH_NAMES[dt.month])
        return Path("No_Location", f"{dt.year:04d}", _FULL_MONTH_NAMES[dt.month])


class YearEventOrCityStrategy(FolderStrategy):
    """Album style: YYYY / MM - EventOrCity (AI event > city > MonthName)."""

    name = "year_event_or_city"
    description = "Year -> Event / City (Album Style: YYYY / MM - EventOrCity)"
    tooltip = (
        "Organizes by year and album label: uses AI detected event if available, "
        "otherwise GPS city name, otherwise month name (e.g., 2025/11 - Pune Trip/)."
    )

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        dt = _extract_dt(metadata)
        if dt is None:
            return Path(UNSORTED_NO_DATE_FOLDER)

        prefix = _base_prefix(file_record, metadata, context)
        event_lbl = (enrichment.event_label.strip() if enrichment else "") or ""
        city_lbl = ((metadata.location_city if metadata else None) or "").strip()
        if event_lbl:
            label = sanitize_windows_name(event_lbl)
        elif city_lbl:
            label = sanitize_windows_name(city_lbl)
        else:
            label = _FULL_MONTH_NAMES[dt.month].split(" - ", 1)[1]
        core = Path(f"{dt.year:04d}", sanitize_windows_name(f"{dt.month:02d} - {label}"))
        return prefix / core if prefix else core


class YearMonthDayPlaceStrategy(FolderStrategy):
    """Daily shoot / event day folders: YYYY / MM - Month / YYYY-MM-DD - City."""

    name = "year_month_day_place"
    description = "Daily Shoot / Event Day (YYYY / MM - Month / YYYY-MM-DD - City)"
    tooltip = (
        "Groups each day's photos/videos into its own folder like "
        "2025/11 - November/2025-11-08 - Pune/ (omits city when not geotagged)."
    )

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        dt = _extract_dt(metadata)
        if dt is None:
            return Path(UNSORTED_NO_DATE_FOLDER)

        prefix = _base_prefix(file_record, metadata, context)
        city_lbl = ((metadata.location_city if metadata else None) or "").strip()
        day_str = dt.strftime("%Y-%m-%d")
        day_folder = f"{day_str} - {sanitize_windows_name(city_lbl)}" if city_lbl else day_str
        core = Path(f"{dt.year:04d}", _FULL_MONTH_NAMES[dt.month], sanitize_windows_name(day_folder))
        return prefix / core if prefix else core


class YearQuarterStrategy(FolderStrategy):
    """Compact year/quarter folders: YYYY / Q1 (Jan-Mar) .. Q4 (Oct-Dec)."""

    name = "year_quarter"
    description = "Year -> Quarter (Compact: YYYY / Q1..Q4)"
    tooltip = "Compact 4-folder-per-year layout: 2025/Q1 (Jan-Mar)/ through 2025/Q4 (Oct-Dec)/."

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        dt = _extract_dt(metadata)
        if dt is None:
            return Path(UNSORTED_NO_DATE_FOLDER)

        prefix = _base_prefix(file_record, metadata, context)
        core = Path(f"{dt.year:04d}", _QUARTER_LABELS[dt.month])
        return prefix / core if prefix else core


def _resolve_platform(file_record: FileRecord, metadata: MetadataRecord | None) -> str:
    """Resolve safe platform folder name (``Android``, ``iOS``, ``Camera``, ``PC``, etc.)."""
    raw = (
        (metadata.device_platform if metadata else "")
        or file_record.device_platform
        or ""
    ).strip()
    if raw and raw != "Other":
        return sanitize_windows_name(raw, fallback="Other")
    from .device_detector import classify_device_platform

    inferred = classify_device_platform(
        (metadata.normalized_device if metadata else None) or "",
        (metadata.camera_make if metadata else None) or "",
        (metadata.camera_model if metadata else None) or "",
        (metadata.capture_app if metadata else "") or file_record.capture_app,
    )
    return sanitize_windows_name(inferred or "Other", fallback="Other")


class BucketDeviceYearStrategy(FolderStrategy):
    """Bucket -> [Platform] -> Device -> Year (Camera_Roll / [Platform] / Device / YYYY)."""

    name = "bucket_device_year"
    description = "Bucket -> Device -> Year (Camera_Roll / Device / YYYY)"
    tooltip = (
        "Groups files by bucket and camera/phone first, then year: "
        "Camera_Roll/[Platform]/Device/YYYY/, RAW/[Platform]/Device/YYYY/, "
        "Screenshots/[Platform]/Device/YYYY/, Social_Apps/YYYY/, and Unsorted_NoDate/."
    )

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        dt = _extract_dt(metadata)
        if dt is None:
            return Path(UNSORTED_NO_DATE_FOLDER)

        raw_dev = (metadata.normalized_device if metadata else None) or "Unknown"
        device = sanitize_windows_name(raw_dev, fallback="Unknown")
        year_str = f"{dt.year:04d}"
        plat = _resolve_platform(file_record, metadata)

        def _join(bucket: str) -> Path:
            if context.group_by_platform:
                return Path(bucket, plat, device, year_str)
            return Path(bucket, device, year_str)

        if metadata is not None and metadata.is_screenshot:
            return _join("Screenshots")
        if file_record.is_downloaded_video or (metadata is not None and metadata.is_downloaded_video):
            return Path("Downloaded_Videos", year_str)
        if file_record.category == "raw":
            return _join("RAW")
        if (
            file_record.is_social_media
            or (metadata is not None and metadata.is_social_media)
            or _SOCIAL_APP_RE.search(file_record.abs_path)
            or _SOCIAL_APP_RE.search(raw_dev)
        ):
            return Path("Social_Apps", year_str)
        if context.split_videos and file_record.category == "video":
            return _join("Videos")
        return _join("Camera_Roll")


class BucketDeviceYearMonthStrategy(FolderStrategy):
    """Bucket -> [Platform] -> Device -> Year -> Month."""

    name = "bucket_device_year_month"
    description = "Bucket -> Device -> Year -> Month (Camera_Roll / Device / YYYY / MM - MonthName)"
    tooltip = (
        "Groups files by bucket, optional platform (Android/iOS/Camera/PC), device, year, and month: "
        "Camera_Roll/[Platform]/Device/YYYY/MM - MonthName/, RAW/..., Screenshots/..., Social_Apps/YYYY/MM - MonthName/."
    )

    def compute_relative_folder(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> Path:
        dt = _extract_dt(metadata)
        if dt is None:
            return Path(UNSORTED_NO_DATE_FOLDER)

        raw_dev = (metadata.normalized_device if metadata else None) or "Unknown"
        device = sanitize_windows_name(raw_dev, fallback="Unknown")
        year_str = f"{dt.year:04d}"
        month_str = _FULL_MONTH_NAMES[dt.month]
        plat = _resolve_platform(file_record, metadata)

        def _join(bucket: str) -> Path:
            if context.group_by_platform:
                return Path(bucket, plat, device, year_str, month_str)
            return Path(bucket, device, year_str, month_str)

        if metadata is not None and metadata.is_screenshot:
            return _join("Screenshots")
        if file_record.is_downloaded_video or (metadata is not None and metadata.is_downloaded_video):
            return Path("Downloaded_Videos", year_str)
        if file_record.category == "raw":
            return _join("RAW")
        if (
            file_record.is_social_media
            or (metadata is not None and metadata.is_social_media)
            or _SOCIAL_APP_RE.search(file_record.abs_path)
            or _SOCIAL_APP_RE.search(raw_dev)
        ):
            return Path("Social_Apps", year_str, month_str)
        if context.split_videos and file_record.category == "video":
            return _join("Videos")
        return _join("Camera_Roll")


def _clean_token(value: str) -> str:
    """Normalize a single filename token to Windows-safe compact underscore style."""
    sanitized = sanitize_windows_name(value, fallback="")
    sanitized = re.sub(r"[\s_]+", "_", sanitized).strip("_-.")
    return sanitized


def _stem_contains_token(orig_stem: str, token: str) -> bool:
    if not token:
        return False
    norm_orig = re.sub(r"[^a-z0-9]", "", orig_stem.lower())
    norm_tok = re.sub(r"[^a-z0-9]", "", token.lower())
    return bool(norm_tok) and norm_tok in norm_orig


class TemplateNamingStrategy(NamingStrategy):
    """Builds Windows-safe filenames honoring ``[screen_]{Device}_{YYYY-MM-DD_HHMMSS}_{OriginalStem}.{ext}``.

    Supported template tokens: ``{screen}``, ``{device}``, ``{date}``, ``{year}``,
    ``{month}``, ``{day}``, ``{orig}``, ``{category}``, ``{event}``.
    """

    name = "template"
    description = "[screen_]{Device}_{YYYY-MM-DD_HHMMSS}_{OriginalStem}.{ext}"

    def build_filename(
        self,
        file_record: FileRecord,
        metadata: MetadataRecord | None,
        context: ExportContext,
        enrichment: EnrichmentResult | None = None,
    ) -> str:
        ext = file_record.extension.lower()
        safe_orig_stem = sanitize_windows_name(Path(file_record.file_name).stem, fallback="file")
        safe_orig_name = sanitize_windows_name(f"{safe_orig_stem}{ext}", fallback=f"media{ext}")

        # Keep Live Photo & RAW+JPG paired companions aligned on the same stem.
        if file_record.pair_group_id and file_record.pair_group_id in context.pair_stem_map:
            paired_stem = context.pair_stem_map[file_record.pair_group_id]
            return sanitize_windows_name(f"{paired_stem}{ext}", fallback=safe_orig_name)

        dt = _extract_dt(metadata)
        is_screenshot = bool(metadata and metadata.is_screenshot)
        raw_device = (metadata.normalized_device if metadata else None) or "Unknown"
        device_tok = _clean_token(raw_device) or "Unknown"
        date_tok = dt.strftime("%Y-%m-%d_%H%M%S") if dt else "NoDate"
        event_tok = _clean_token(enrichment.event_label) if (enrichment and enrichment.event_label) else ""
        category_tok = "screenshot" if is_screenshot else file_record.category

        # Avoid duplicating device or date tokens when already present in the original stem.
        include_device = "" if _stem_contains_token(safe_orig_stem, device_tok) else device_tok
        date_compact = dt.strftime("%Y%m%d") if dt else ""
        include_date = (
            ""
            if (
                _stem_contains_token(safe_orig_stem, date_tok)
                or (date_compact and _stem_contains_token(safe_orig_stem, date_compact))
            )
            else date_tok
        )
        # Avoid doubling a leading "screen_" if the original filename already starts with it.
        screen_prefix = "screen_" if is_screenshot else ""
        orig_for_join = (
            re.sub(r"(?i)^screen[_ -]+", "", safe_orig_stem).strip("_- ")
            if is_screenshot
            else safe_orig_stem
        ) or safe_orig_stem

        template = context.naming_template.strip() or "{screen}{device}_{date}_{orig}"
        if template == "{screen}{device}_{date}_{orig}":
            parts = [p for p in (include_device, include_date, orig_for_join) if p]
            body = "_".join(parts)
            rendered = f"{screen_prefix}{body}"
        else:
            tokens = {
                "screen": screen_prefix,
                "device": include_device,
                "date": include_date,
                "year": f"{dt.year:04d}" if dt else "0000",
                "month": f"{dt.month:02d}" if dt else "00",
                "day": f"{dt.day:02d}" if dt else "00",
                "orig": orig_for_join,
                "category": _clean_token(category_tok),
                "event": event_tok,
            }
            try:
                rendered = template.format(**tokens)
            except (KeyError, ValueError):
                parts = [p for p in (include_device, include_date, orig_for_join) if p]
                rendered = f"{screen_prefix}{'_'.join(parts)}"
            # Enforce screen_ strictly first for screenshots regardless of custom token order.
            if is_screenshot and not rendered.lower().startswith("screen_"):
                rendered = f"screen_{rendered}"

        rendered = re.sub(r"__+", "_", rendered).strip(" _-.")
        if not rendered:
            return safe_orig_name

        final_name = sanitize_windows_name(f"{rendered}{ext}", fallback=safe_orig_name)
        if len(final_name) > context.max_filename_length:
            # Clean fallback to original filename (preserving screen_ prefix if screenshot).
            fallback = f"screen_{safe_orig_name}" if is_screenshot and not safe_orig_name.lower().startswith("screen_") else safe_orig_name
            if len(fallback) <= context.max_filename_length:
                return fallback
            allowed = max(8, context.max_filename_length - len(ext))
            return sanitize_windows_name(f"{safe_orig_stem[:allowed]}{ext}", fallback=f"file{ext}")
        return final_name


def default_folder_strategies() -> list[FolderStrategy]:
    """Return all built-in media folder organization strategies (Hybrid Bucket first/default)."""
    return [
        HybridBucketStrategy(),
        DateYearMonthStrategy(),
        DateYearMonthNameStrategy(),
        DateYearOnlyStrategy(),
        DeviceThenDateStrategy(),
        CategoryThenDateStrategy(),
        EventOrDateStrategy(),
        LocationYearStrategy(),
        YearEventOrCityStrategy(),
        YearMonthDayPlaceStrategy(),
        YearQuarterStrategy(),
        BucketDeviceYearStrategy(),
        BucketDeviceYearMonthStrategy(),
    ]


def default_naming_strategies() -> list[NamingStrategy]:
    """Return all built-in media filename strategies."""
    return [TemplateNamingStrategy()]
