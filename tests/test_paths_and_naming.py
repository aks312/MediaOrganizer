"""Comprehensive tests for Windows path sanitization, MAX_PATH handling, and naming rules."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.core.paths import (
    check_path_warning,
    is_cloud_placeholder_attrs,
    is_subpath,
    sanitize_windows_name,
    to_display_path,
    to_extended_path,
    truncate_filename_to_budget,
)
from src.core.plugin_base import ExportContext, FileRecord, MetadataRecord
from src.plugins.media.strategies import (
    UNSORTED_NO_DATE_FOLDER,
    DateYearMonthStrategy,
    TemplateNamingStrategy,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('bad<>:"/\\|?*name', "bad_name"),
        ("trailing_dots...   ", "trailing_dots"),
        ("control\x00\x07char", "control_char"),
        ("CON", "CON_"),
        ("CON.jpg", "CON_.jpg"),
        ("PRN.txt", "PRN_.txt"),
        ("AUX", "AUX_"),
        ("NUL.png", "NUL_.png"),
        ("COM1.mp4", "COM1_.mp4"),
        ("LPT9.heic", "LPT9_.heic"),
        ("...", "item"),
        ("   ", "item"),
    ],
)
def test_sanitize_windows_name_edge_cases(raw: str, expected: str) -> None:
    assert sanitize_windows_name(raw) == expected


def test_unicode_and_emoji_names_preserved() -> None:
    assert sanitize_windows_name("旅行_📸_2024.jpg") == "旅行_📸_2024.jpg"
    assert sanitize_windows_name("Café_été.png") == "Café_été.png"


def test_extended_length_and_budget_truncation() -> None:
    long_dir = Path("C:/" + ("segment_" * 29))
    assert check_path_warning(long_dir / "photo.jpg", warn_len=240) is True
    name, was_trunc = truncate_filename_to_budget(long_dir, "super_long_photo_name_1234567890.jpg", 255)
    assert was_trunc is True
    assert name.endswith(".jpg")
    assert len(to_display_path(long_dir / name)) <= 255
    assert to_display_path(r"\\?\C:\Photos\img.jpg") == r"C:\Photos\img.jpg"
    assert to_display_path(r"\\?\UNC\nas\share\img.jpg") == r"\\nas\share\img.jpg"
    assert is_subpath(r"C:\Src\sub\a.jpg", r"C:\Src")
    assert not is_subpath(r"C:\SrcOther\a.jpg", r"C:\Src")
    if os.name == "nt":
        assert to_extended_path("C:\\" + "a" * 260 + "\\x.jpg").startswith("\\\\?\\")


def test_cloud_placeholder_attribute_detection() -> None:
    assert is_cloud_placeholder_attrs(0x00001000) is True  # FILE_ATTRIBUTE_OFFLINE
    assert is_cloud_placeholder_attrs(0x00040000) is True  # RECALL_ON_OPEN
    assert is_cloud_placeholder_attrs(0x00400000) is True  # RECALL_ON_DATA_ACCESS
    assert is_cloud_placeholder_attrs(0x00000020) is False  # FILE_ATTRIBUTE_ARCHIVE


def test_naming_rule_screen_prefix_and_no_duplicate_tokens() -> None:
    naming = TemplateNamingStrategy()
    ctx = ExportContext(Path("D:/Out"), "date_year_month", "{screen}{device}_{date}_{orig}", max_filename_length=120)

    # Normal camera photo follows {Device}_{YYYY-MM-DD_HHMMSS}_{OriginalStem}.{ext}
    rec = FileRecord(1, 1, r"C:\A\IMG_1001.jpg", "IMG_1001.jpg", "IMG_1001.jpg", ".jpg", "jpg", "photo", 10, 0, 0, 0)
    meta = MetadataRecord(capture_date="2024-08-15T14:30:22", normalized_device="Apple iPhone 15 Pro", is_screenshot=False)
    assert naming.build_filename(rec, meta, ctx) == "Apple_iPhone_15_Pro_2024-08-15_143022_IMG_1001.jpg"

    # Screenshot ALWAYS puts screen_ first, even with custom template order.
    shot_rec = FileRecord(2, 1, r"C:\A\capture.png", "capture.png", "capture.png", ".png", "png", "photo", 10, 0, 0, 0)
    shot_meta = MetadataRecord(capture_date="2024-08-15T14:30:22", normalized_device="Samsung Galaxy S23", is_screenshot=True)
    assert naming.build_filename(shot_rec, shot_meta, ctx).startswith("screen_Samsung_Galaxy_S23_2024-08-15_143022_")

    custom_ctx = ExportContext(Path("D:/Out"), "date_year_month", "{orig}_{device}", max_filename_length=120)
    assert naming.build_filename(shot_rec, shot_meta, custom_ctx).startswith("screen_")

    # No duplicate device or date tokens when already present in original stem.
    already = FileRecord(
        3,
        1,
        r"C:\A\Apple_iPhone_15_Pro_20240815_143022_trip.jpg",
        "Apple_iPhone_15_Pro_20240815_143022_trip.jpg",
        "Apple_iPhone_15_Pro_20240815_143022_trip.jpg",
        ".jpg",
        "jpg",
        "photo",
        10,
        0,
        0,
        0,
    )
    rendered = naming.build_filename(already, meta, ctx)
    assert rendered.lower().count("iphone") == 1
    assert rendered.count("2024-08-15") == 0  # date already in stem as 20240815

    # Missing leading "screen_" doubled prefix check
    scr_dup = FileRecord(4, 1, r"C:\A\screen_menu.png", "screen_menu.png", "screen_menu.png", ".png", "png", "photo", 10, 0, 0, 0)
    scr_out = naming.build_filename(scr_dup, shot_meta, ctx)
    assert scr_out.startswith("screen_") and "screen_screen_" not in scr_out.lower()


def test_naming_max_filename_length_fallback_and_unsorted_bucket() -> None:
    naming = TemplateNamingStrategy()
    long_stem = "my_very_descriptive_vacation_photo_" + ("x" * 90)
    rec = FileRecord(1, 1, rf"C:\A\{long_stem}.jpg", f"{long_stem}.jpg", f"{long_stem}.jpg", ".jpg", "jpg", "photo", 10, 0, 0, 0)
    meta = MetadataRecord(capture_date="2024-08-15T14:30:22", normalized_device="Canon EOS R5")
    ctx = ExportContext(Path("D:/Out"), "date_year_month", "{screen}{device}_{date}_{orig}", max_filename_length=60)
    result = naming.build_filename(rec, meta, ctx)
    assert len(result) <= 60
    assert result.endswith(".jpg")

    nodate = MetadataRecord(capture_date=None)
    folder = DateYearMonthStrategy().compute_relative_folder(rec, nodate, ctx)
    assert folder == Path(UNSORTED_NO_DATE_FOLDER)
