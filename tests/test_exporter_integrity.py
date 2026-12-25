"""Integrity tests for SafeExporter 5-step ordering, XMP PreservedFileName, disk checks, and cancellation."""

from __future__ import annotations

import os
import shutil
import threading
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.database import DatabaseManager
from src.core.exporter import (
    SafeExporter,
    check_destination_free_space,
    cleanup_stale_mvtmp,
    validate_destination_root,
)
from src.core.hasher import TwoStageHasher, compute_blake3_file
from src.core.scanner import MediaScanner
from src.core.timestamps import apply_file_timestamps, datetime_to_unix_ns, read_file_timestamps
from src.plugins.media.pipeline import run_metadata_extraction
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image, snapshot_tree


def test_overlap_guard_both_directions(tmp_path: Path) -> None:
    src = tmp_path / "photos"
    src.mkdir()
    with pytest.raises(ValueError, match="cannot be inside"):
        validate_destination_root(src / "export", [str(src)])
    with pytest.raises(ValueError, match="cannot contain"):
        validate_destination_root(tmp_path, [str(src)])


def test_disk_space_preflight_blocks_insufficient_space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=100, used=90, free=10))
    with pytest.raises(OSError, match="Insufficient free disk space"):
        check_destination_free_space(tmp_path / "dest", required_bytes=50, safety_margin_bytes=10)


def test_export_order_xmp_preserved_filename_and_win32_timestamps(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    img = make_test_image(src / "ORIGINAL_CAM_99.jpg", exif_dt="2024:04:05 09:10:11", make="Apple", model="iPhone15,2")

    # Apply distinct historical Creation and Modified timestamps on source
    c_ns = datetime_to_unix_ns(datetime(2022, 3, 14, 15, 9, 26, tzinfo=UTC))
    m_ns = datetime_to_unix_ns(datetime(2023, 6, 1, 12, 0, 0, tzinfo=UTC))
    apply_file_timestamps(img, c_ns, m_ns, m_ns)
    before_snap = snapshot_tree(src)

    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run()
        run_metadata_extraction(db, plugin)

        exporter = SafeExporter(db, plugin)
        plan = exporter.build_export_plan(dest, strategy_name="date_year_month", naming_template="{screen}{device}_{date}_{orig}")
        summary = exporter.execute_export(
            plan,
            dest,
            strategy_name="date_year_month",
            naming_template="{screen}{device}_{date}_{orig}",
            dry_run=False,
            write_xmp_sidecars=True,
            embed_xmp_tags=False,
            preserve_timestamps=True,
            disk_space_margin_bytes=1024,
        )
        assert summary.copied_count == 1
        assert summary.error_count == 0

        items = db.list_export_items(summary.run_id)
        assert len(items) == 1
        rec = items[0]
        assert rec["verified_copy_hash_match"] == 1
        assert rec["post_xmp_hash"] == rec["dest_hash"]
        assert rec["xmp_written"] == 1
        assert rec["timestamps_applied"] == 1

        dest_file = Path(rec["destination_path"])
        sidecar = Path(rec["sidecar_path"])
        assert dest_file.is_file() and sidecar.is_file()
        assert compute_blake3_file(dest_file) == compute_blake3_file(img)

        # Verify XMP PreservedFileName read-back
        xml_txt = ET.tostring(ET.parse(sidecar).getroot(), encoding="unicode")
        assert "PreservedFileName" in xml_txt
        assert "ORIGINAL_CAM_99.jpg" in xml_txt

        # Verify Win32 Creation & Modified preserved on destination AND sidecar
        got_c, got_m, _ = read_file_timestamps(dest_file)
        assert abs(got_m - m_ns) < 2_000_000_000
        if os.name == "nt":
            assert abs(got_c - c_ns) < 2_000_000_000
            sc_c, sc_m, _ = read_file_timestamps(sidecar)
            assert abs(sc_c - c_ns) < 2_000_000_000
            assert abs(sc_m - m_ns) < 2_000_000_000

        # Source untouched
        assert snapshot_tree(src) == before_snap
    finally:
        plugin.close()
        db.close_all()


def test_embedded_xmp_records_post_xmp_hash_without_false_failure(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    make_test_image(src / "emb.jpg", exif_dt="2024:05:06 07:08:09")

    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()

    # Simulate an embedded ExifTool XMP write that appends bytes to the destination copy.
    def _fake_embed(
        destination_path: Path,
        _m,
        _e=None,
        *,
        embed_tags=False,
        original_filename="",
        write_sidecar=True,
        sidecar_for_raw=True,
        write_ai_xmp=True,
    ):
        with destination_path.open("ab") as fh:
            fh.write(b"<!--XMP:" + original_filename.encode("utf-8") + b"-->")
        return True, None, True

    plugin.extractor.write_destination_metadata_ex = _fake_embed  # type: ignore[method-assign]
    try:
        db.add_source_folder(str(src))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run()
        run_metadata_extraction(db, plugin)

        exporter = SafeExporter(db, plugin)
        plan = exporter.build_export_plan(dest, strategy_name="date_year_month", naming_template="{screen}{device}_{date}_{orig}")
        summary = exporter.execute_export(
            plan,
            dest,
            strategy_name="date_year_month",
            naming_template="{screen}{device}_{date}_{orig}",
            dry_run=False,
            write_xmp_sidecars=False,
            embed_xmp_tags=True,
            disk_space_margin_bytes=1024,
        )
        assert summary.copied_count == 1
        rec = db.list_export_items(summary.run_id)[0]
        assert rec["verified_copy_hash_match"] == 1
        assert rec["post_xmp_hash"] is not None
        assert rec["post_xmp_hash"] != rec["source_hash"]
    finally:
        plugin.close()
        db.close_all()


def test_stale_mvtmp_cleanup_and_cancel_resume(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    make_test_image(src / "p1.jpg", color=(10, 20, 30))
    make_test_image(src / "p2.jpg", color=(40, 50, 60))

    stale = dest / "2024" / "01" / "orphan.jpg.mvtmp"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"partial")
    assert cleanup_stale_mvtmp(dest, source_paths=[str(src)]) == 1
    assert not stale.exists()

    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run()
        run_metadata_extraction(db, plugin)

        exporter = SafeExporter(db, plugin)
        plan = exporter.build_export_plan(dest, strategy_name="date_year_month", naming_template="{screen}{device}_{date}_{orig}")
        cancel = threading.Event()
        cancel.set()
        cancelled = exporter.execute_export(
            plan,
            dest,
            strategy_name="date_year_month",
            naming_template="{screen}{device}_{date}_{orig}",
            dry_run=False,
            cancel_event=cancel,
            disk_space_margin_bytes=1024,
        )
        assert cancelled.status == "cancelled"
        assert not list(dest.rglob("*.mvtmp"))

        # Resuming after cancel completes cleanly
        resumed = exporter.execute_export(
            plan,
            dest,
            strategy_name="date_year_month",
            naming_template="{screen}{device}_{date}_{orig}",
            dry_run=False,
            disk_space_margin_bytes=1024,
        )
        assert resumed.status == "completed"
        assert resumed.copied_count == 2
    finally:
        plugin.close()
        db.close_all()


def test_hybrid_bucket_raw_avi_sidecar_and_resumable_skip(tmp_path: Path) -> None:
    from src.core.plugin_base import FileRecord, MetadataRecord
    from src.plugins.media.strategies import UNSORTED_NO_DATE_FOLDER, HybridBucketStrategy

    strat = HybridBucketStrategy()
    from src.core.plugin_base import ExportContext

    ctx = ExportContext(tmp_path / "out", "hybrid_bucket", "{screen}{device}_{date}_{orig}")
    cam = FileRecord(1, 1, r"C:\DCIM\IMG_1.jpg", "IMG_1.jpg", "IMG_1.jpg", ".jpg", "jpg", "photo", 10, 0, 0, 0)
    raw = FileRecord(2, 1, r"C:\DCIM\IMG_2.cr3", "IMG_2.cr3", "IMG_2.cr3", ".cr3", "cr3", "raw", 10, 0, 0, 0)
    wa = FileRecord(3, 1, r"C:\WhatsApp Images\IMG_3.jpg", "IMG_3.jpg", "IMG_3.jpg", ".jpg", "jpg", "photo", 10, 0, 0, 0)
    shot = FileRecord(4, 1, r"C:\Screenshots\s.png", "s.png", "s.png", ".png", "png", "photo", 10, 0, 0, 0)
    m_date = MetadataRecord(capture_date="2025-11-10T12:00:00", normalized_device="Apple iPhone 15")
    m_shot = MetadataRecord(capture_date="2025-11-10T12:00:00", normalized_device="WindowsPC", is_screenshot=True)
    m_none = MetadataRecord(capture_date=None)

    assert strat.compute_relative_folder(cam, m_date, ctx) == Path("Camera_Roll/2025/11 - November")
    assert strat.compute_relative_folder(raw, m_date, ctx) == Path("RAW/2025/11 - November")
    assert strat.compute_relative_folder(wa, m_date, ctx) == Path("Social_Apps/2025/11 - November")
    assert strat.compute_relative_folder(shot, m_shot, ctx) == Path("Screenshots/2025/11 - November")
    assert strat.compute_relative_folder(cam, m_none, ctx) == Path(UNSORTED_NO_DATE_FOLDER)

    # Embedded XMP default writes NO sidecar for JPEG when embed succeeds, but emits sidecar for .avi/.cr3
    from src.plugins.media.metadata import MediaMetadataExtractor

    extractor = MediaMetadataExtractor()
    try:
        avi = tmp_path / "clip.avi"
        avi.write_bytes(b"AVI_DUMMY")
        ok_avi, sc_avi, mod_avi = extractor.write_destination_metadata_ex(
            avi, m_date, embed_tags=True, original_filename="orig.avi", write_sidecar=False, sidecar_for_raw=True
        )
        assert ok_avi is True and sc_avi is not None and sc_avi.is_file() and mod_avi is False

        cr3 = tmp_path / "raw.cr3"
        cr3.write_bytes(b"RAW_DUMMY")
        ok_cr3, sc_cr3, mod_cr3 = extractor.write_destination_metadata_ex(
            cr3, m_date, embed_tags=True, original_filename="orig.cr3", write_sidecar=False, sidecar_for_raw=True
        )
        assert ok_cr3 is True and sc_cr3 is not None and sc_cr3.is_file() and mod_cr3 is False
    finally:
        extractor.close()

    # Resumable export skips already-verified destination files on second run
    src = tmp_path / "src_res"
    dest = tmp_path / "dest_res"
    make_test_image(src / "r1.jpg", exif_dt="2025:11:10 12:00:00")
    db = DatabaseManager(tmp_path / "res.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run(hash_unique_files=True)
        run_metadata_extraction(db, plugin)
        exporter = SafeExporter(db, plugin)
        plan = exporter.build_export_plan(dest, strategy_name="hybrid_bucket", naming_template="{screen}{device}_{date}_{orig}")
        r1 = exporter.execute_export(
            plan,
            dest,
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
            dry_run=False,
            write_xmp_sidecars=False,
            embed_xmp_tags=False,
            resume_skip_verified=True,
            disk_space_margin_bytes=1024,
        )
        assert r1.copied_count == 1
        r2 = exporter.execute_export(
            plan,
            dest,
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
            dry_run=False,
            write_xmp_sidecars=False,
            embed_xmp_tags=False,
            resume_skip_verified=True,
            disk_space_margin_bytes=1024,
        )
        assert r2.copied_count == 0 and r2.skipped_count == 1
        assert db.list_export_items(r2.run_id)[0]["collision_action"] == "skip_verified_resume"
    finally:
        plugin.close()
        db.close_all()
