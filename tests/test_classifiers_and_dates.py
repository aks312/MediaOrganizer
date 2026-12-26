"""Tests for screenshot scoring, device detection, junk filtering, and date resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.plugins.media.date_resolver import (
    parse_date_from_filename,
    parse_metadata_datetime,
    resolve_capture_date,
)
from src.plugins.media.device_detector import detect_device, normalize_device_name
from src.plugins.media.junk_filter import detect_junk
from src.plugins.media.screenshot_detector import classify_screenshot


def test_screenshot_scorer_clear_ambiguous_and_camera() -> None:
    # Clear screenshot
    is_shot, score, sigs = classify_screenshot(
        Path(r"C:\Pictures\Screenshots\Screenshot_2024-08-15.png"),
        category="photo",
        width=1080,
        height=2400,
        raw_exif={},
    )
    assert is_shot is True and score >= 0.75 and "filename_pattern" in sigs

    # Clear camera photo with exposure metadata
    is_cam, cam_score, _ = classify_screenshot(
        Path(r"C:\DCIM\IMG_2024.JPG"),
        category="photo",
        width=4032,
        height=3024,
        raw_exif={"ExposureTime": 0.004, "FNumber": 1.8, "ISO": 64},
    )
    assert is_cam is False and cam_score == 0.0

    # Ambiguous band (0.35 - 0.75): PNG at screen resolution without EXIF or filename hint
    is_amb, amb_score, _ = classify_screenshot(
        Path(r"C:\Random\image_01.png"),
        category="photo",
        width=1080,
        height=1920,
        raw_exif={},
    )
    assert 0.35 <= amb_score <= 0.75
    assert is_amb is False  # below default 0.60 threshold

    # iOS IMG_xxxx.PNG WITHOUT camera EXIF vs WITH camera EXIF
    ios_shot, ios_score, _ = classify_screenshot(
        Path(r"C:\DCIM\IMG_4321.PNG"),
        category="photo",
        width=1179,
        height=2556,
        raw_exif={},
    )
    assert ios_shot is True and ios_score >= 0.60

    ios_cam, ios_cam_score, _ = classify_screenshot(
        Path(r"C:\DCIM\IMG_4321.PNG"),
        category="photo",
        width=1179,
        height=2556,
        raw_exif={"ExposureTime": 0.01, "FNumber": 2.0},
    )
    assert ios_cam is False and ios_cam_score < 0.2

    # WhatsApp PNG without EXIF (borderline/low unless combined with screenshot clues)
    wa_shot, wa_score, _ = classify_screenshot(
        Path(r"C:\WhatsApp Images\IMG-20240815-WA0009.png"),
        category="photo",
        width=900,
        height=900,
        raw_exif={},
    )
    assert wa_shot is False and wa_score < 0.60


@pytest.mark.parametrize(
    ("make", "model", "expected"),
    [
        ("Apple", "iPhone15,2", "Apple iPhone 14 Pro"),
        ("Apple", "iPhone16,2", "Apple iPhone 15 Pro Max"),
        ("Samsung", "SM-S918B", "Samsung Galaxy S23 Ultra"),
        ("Canon", "Canon EOS R6", "Canon EOS R6"),
        ("Sony", "ILCE-7M4", "Sony ILCE-7M4"),
        (None, None, "Unknown"),
    ],
)
def test_device_normalization(make: str | None, model: str | None, expected: str) -> None:
    assert normalize_device_name(make, model) == expected


def test_device_folder_fallback_and_apps() -> None:
    from src.plugins.media.device_detector import detect_device_ex

    assert detect_device(r"D:\Photos\Pixel 8 Pro\IMG_1.jpg", {}, {})[2:] == ("Google Pixel 8 Pro", "folder_hint")
    wa = detect_device_ex(r"D:\Media\WhatsApp Images\IMG-1.jpg", {}, {})
    assert wa.normalized_device == "Unknown" and wa.capture_app == "WhatsApp" and wa.device_source == "app_only"
    assert detect_device(r"D:\Misc\photo.jpg", {}, {})[2:] == ("Unknown", "none")


@pytest.mark.parametrize(
    ("path", "size", "hidden", "system", "expected_junk"),
    [
        ("C:/a/photo.jpg", 0, False, False, True),
        ("C:/a/Thumbs.db", 1024, False, False, True),
        ("C:/a/.DS_Store", 2048, True, False, True),
        ("C:/a/._IMG_01.jpg", 4096, True, False, True),
        ("C:/a/@eaDir/IMG_01.jpg", 50_000, False, False, True),
        ("C:/a/.thumbnails/123.jpg", 50_000, False, False, True),
        ("C:/a/file.tmp", 1024, False, False, True),
        ("C:/a/favicon_16.png", 900, False, False, True),
        ("C:/a/sys.jpg", 50_000, False, True, True),
        ("C:/a/real.jpg", 50_000, False, False, False),
    ],
)
def test_junk_filter_matrix(path: str, size: int, hidden: bool, system: bool, expected_junk: bool) -> None:
    assert detect_junk(Path(path), size, is_hidden=hidden, is_system=system)[0] is expected_junk


def test_date_resolution_hierarchy_and_epoch_rejection() -> None:
    # 1. EXIF beats filename and FS
    dt, src, conf = resolve_capture_date(
        file_name="IMG_20210101_000000.jpg",
        raw_exif={"DateTimeOriginal": "2024:07:04 20:15:30"},
        raw_ffprobe={},
        ctime_ns=1_700_000_000_000_000_000,
        mtime_ns=1_700_000_000_000_000_000,
    )
    assert (dt, src, conf) == ("2024-07-04T20:15:30", "DateTimeOriginal", "high")

    # 2. Filename beats FS when EXIF is bogus
    dt2, src2, conf2 = resolve_capture_date(
        file_name="IMG_20230510_081500.jpg",
        raw_exif={"DateTimeOriginal": "1970:01:01 00:00:00"},
        raw_ffprobe={},
        ctime_ns=1_720_000_000_000_000_000,
        mtime_ns=1_720_000_000_000_000_000,
    )
    assert (dt2, src2, conf2) == ("2023-05-10T08:15:00", "filename", "medium")

    # 3. Earliest valid FS timestamp beats later FS timestamp
    dt3, src3, conf3 = resolve_capture_date(
        file_name="random.jpg",
        raw_exif={},
        raw_ffprobe={},
        ctime_ns=1_600_000_000_000_000_000,
        mtime_ns=1_700_000_000_000_000_000,
    )
    assert dt3 is not None and src3 == "fs_ctime" and conf3 == "low"

    # 4. All bogus/1970 epoch dates resolve to (None, 'none', 'none') -> Unsorted_NoDate
    dt4, src4, conf4 = resolve_capture_date(
        file_name="mystery.jpg",
        raw_exif={"DateTimeOriginal": "0000:00:00 00:00:00"},
        raw_ffprobe={},
        ctime_ns=0,
        mtime_ns=86_400_000_000_000,  # 1970-01-02
    )
    assert (dt4, src4, conf4) == (None, "none", "none")
    assert parse_metadata_datetime("1904:01:01 00:00:00") is None
    assert parse_date_from_filename("Screenshot_2024-09-12-13-45-01.png") is not None


def test_windows_snipping_tool_datetime_and_device() -> None:
    dt, src, conf = resolve_capture_date(
        file_name="Screenshot 2026-12-24 185427.png",
        raw_exif={},
        raw_ffprobe={},
        ctime_ns=0,
        mtime_ns=0,
    )
    assert dt == "2026-12-24T18:54:27"
    assert src == "filename"
    assert conf == "medium"

    dt_us, _, _ = resolve_capture_date(
        file_name="Screenshot_2026-12-24_185427.png",
        raw_exif={},
        raw_ffprobe={},
        ctime_ns=0,
        mtime_ns=0,
    )
    assert dt_us == "2026-12-24T18:54:27"

    _, _, dev, dev_src = detect_device(r"C:\Pictures\Screenshots\Screenshot 2026-12-24 185427.png", {}, {})
    assert dev == "WindowsPC"
    assert dev_src == "filename_pattern"
