"""Tests for hardened junk rules, instant DB-only re-check, bulk edits & targeted metadata re-scan."""

from __future__ import annotations

from pathlib import Path

from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.plugin_base import FileRecord, MetadataRecord
from src.plugins.media.junk_filter import detect_junk, recheck_classification_rules_db_only
from src.plugins.media.pipeline import run_metadata_extraction
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image


def test_junk_hard_guards_protect_screenshots_and_real_camera_photos() -> None:
    # Rule 1: Screenshots NEVER junk (even inside .thumbnails or cache folder!)
    is_junk, reason = detect_junk(
        Path(r"C:\Photos\.thumbnails\Screenshot_2025-10-01_120000.png"),
        file_size=120_000,
    )
    assert is_junk is False and reason == ""

    is_junk2, _ = detect_junk(
        Path(r"C:\Photos\cache\weird_name.png"),
        file_size=2000,
        is_screenshot=True,
    )
    assert is_junk2 is False

    # Rule 2: Real camera photo (EXIF Make/Model OR >=320x320 & >=50 KiB) protected from loose 'cache'/'temp' folders
    is_junk3, _ = detect_junk(
        Path(r"C:\Photos\temp\IMG_1001.jpg"),
        file_size=12_000,
        raw_exif={"Make": "Canon", "Model": "EOS R5"},
    )
    assert is_junk3 is False

    is_junk4, _ = detect_junk(
        Path(r"C:\Photos\cache\holiday.jpg"),
        file_size=80 * 1024,
        width=1080,
        height=720,
    )
    assert is_junk4 is False

    # Genuine junk is still flagged with clear human-readable reasons
    assert detect_junk(Path(r"C:\Photos\zero.jpg"), 0) == (True, "zero_byte")
    assert detect_junk(Path(r"C:\Photos\Thumbs.db"), 4096) == (True, "os_artifact")
    j_hid, r_hid = detect_junk(Path(r"C:\Photos\.thumbnails\t.jpg"), 4096)
    assert j_hid is True and "hidden_cache_dir" in r_hid
    j_tmp, r_tmp = detect_junk(Path(r"C:\Photos\dl.part"), 4096)
    assert j_tmp is True and "temp_pattern" in r_tmp
    j_tiny, r_tiny = detect_junk(Path(r"C:\Photos\favicon_16.png"), 512)
    assert j_tiny is True and r_tiny == "tiny_thumbnail"


def test_instant_db_only_recheck_rescues_false_positives_without_disk(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "recheck.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "nonexistent_src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(None, sid, str(tmp_path / "nonexistent_src" / "cache" / "DSC_0001.jpg"), "cache/DSC_0001.jpg", "DSC_0001.jpg", ".jpg", "jpg", "photo", 120_000, 0, 0, 0, is_junk=True, junk_reason="hidden_cache_dir:cache"),
                FileRecord(None, sid, str(tmp_path / "nonexistent_src" / ".thumbnails" / "Screenshot_2025-11-01.png"), ".thumbnails/Screenshot_2025-11-01.png", "Screenshot_2025-11-01.png", ".png", "png", "photo", 90_000, 0, 0, 0, is_junk=True, junk_reason="hidden_cache_dir:.thumbnails"),
                FileRecord(None, sid, str(tmp_path / "nonexistent_src" / "Thumbs.db"), "Thumbs.db", "Thumbs.db", ".db", "other", "junk", 4096, 0, 0, 0, is_junk=True, junk_reason="os_metadata"),
            ],
            sess,
        )
        rows = {r["file_name"]: int(r["id"]) for r in db.fetch_existing_for_rule_recheck()}
        db.upsert_metadata_batch(
            [
                (rows["DSC_0001.jpg"], MetadataRecord(camera_make="Samsung", camera_model="dm1q", normalized_device="dm1q", width=4000, height=3000, raw_exif={"Make": "Samsung", "Model": "dm1q"})),
            ]
        )

        # Runs purely against SQLite (source folder does not even exist on disk!).
        summary = recheck_classification_rules_db_only(db)
        assert summary.total_checked == 3
        assert summary.rescued_from_junk == 2
        assert summary.devices_normalized == 1

        dsc = db.get_file_detail(rows["DSC_0001.jpg"])
        shot = db.get_file_detail(rows["Screenshot_2025-11-01.png"])
        thumbs = db.get_file_detail(rows["Thumbs.db"])
        assert dsc is not None and dsc["is_junk"] == 0 and dsc["normalized_device"] == "Samsung_Galaxy_S23"
        assert shot is not None and shot["is_junk"] == 0 and shot["is_screenshot"] == 1
        assert thumbs is not None and thumbs["is_junk"] == 1 and thumbs["junk_reason"] == "os_artifact"
    finally:
        db.close_all()


def test_bulk_actions_and_targeted_metadata_rescan(tmp_path: Path) -> None:
    src = tmp_path / "src"
    p1 = make_test_image(src / "a.jpg", exif_dt="2025:02:03 04:05:06")
    p2 = make_test_image(src / "b.jpg", exif_dt="2025:02:04 04:05:06")
    db = DatabaseManager(tmp_path / "bulk.db")
    plugin = MediaDomainPlugin()
    try:
        sid = db.add_source_folder(str(src))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(None, sid, str(p1), "a.jpg", "a.jpg", ".jpg", "jpg", "photo", p1.stat().st_size, 0, 0, 0, is_junk=True, junk_reason="hidden_cache_dir:cache"),
                FileRecord(None, sid, str(p2), "b.jpg", "b.jpg", ".jpg", "jpg", "photo", p2.stat().st_size, 0, 0, 0, is_junk=False),
            ],
            sess,
        )
        rows = {r["file_name"]: int(r["id"]) for r in db.fetch_existing_for_rule_recheck()}
        assert db.fetch_file_ids_for_recheck("junk") == [rows["a.jpg"]]

        # Targeted metadata re-scan ONLY processes requested ID (never b.jpg)
        db.apply_bulk_classification([rows["a.jpg"]], is_junk=False)
        res = run_metadata_extraction(db, plugin, target_file_ids=[rows["a.jpg"]])
        assert res.processed_count == 1
        assert db.get_metadata_map([rows["a.jpg"]]) != {}
        assert db.get_metadata_map([rows["b.jpg"]]) == {}

        # Bulk mark screenshot -> recalculate only affected ID -> lands in Screenshots/2025/02
        db.apply_bulk_classification([rows["a.jpg"]], is_junk=False, is_screenshot=True)
        SafeExporter(db, plugin).recalc_planned_paths_for_ids(
            [rows["a.jpg"]],
            tmp_path / "dest",
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
        )
        det = db.get_file_detail(rows["a.jpg"])
        assert det is not None and det["is_junk"] == 0 and det["is_screenshot"] == 1
        assert "Screenshots/2025/02" in det["export_bucket"]
    finally:
        plugin.close()
        db.close_all()
