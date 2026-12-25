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
        elif file_record.category == "raw":
            bucket = "RAW"
        elif _SOCIAL_APP_RE.search(file_record.abs_path) or _SOCIAL_APP_RE.search(device_str):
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
        core = Path(device) / date_part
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
    ]


def default_naming_strategies() -> list[NamingStrategy]:
    """Return all built-in media filename strategies."""
    return [TemplateNamingStrategy()]
