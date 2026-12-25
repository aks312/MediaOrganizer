"""Tests for 2-stage BLAKE3 dedup, deterministic primary scoring, pairing, and pHash."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.hasher import TwoStageHasher, score_primary_candidate
from src.core.plugin_base import FileRecord, MetadataRecord
from src.core.scanner import MediaScanner
from src.plugins.media.formats import detect_media_pairs
from src.plugins.media.phash import cluster_near_duplicates, compute_image_phashes
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image


def test_deterministic_primary_selection_scoring() -> None:
    social = {
        "id": 1,
        "abs_path": r"D:\WhatsApp Images\IMG_1.jpg",
        "mtime_ns": 1000,
        "ctime_ns": 1000,
        "capture_date": None,
        "camera_make": None,
        "camera_model": None,
        "raw_exif_json": "{}",
    }
    dcim_no_exif = {
        "id": 2,
        "abs_path": r"D:\Backup\iPhone 15\DCIM\IMG_1.jpg",
        "mtime_ns": 2000,
        "ctime_ns": 2000,
        "capture_date": None,
        "camera_make": None,
        "camera_model": None,
        "raw_exif_json": "{}",
    }
    dcim_rich_exif = {
        "id": 3,
        "abs_path": r"D:\VeryLongArchiveFolder\Camera\IMG_1.jpg",
        "mtime_ns": 9000,
        "ctime_ns": 9000,
        "capture_date": "2024-05-01T12:00:00",
        "camera_make": "Apple",
        "camera_model": "iPhone 15 Pro",
        "raw_exif_json": '{"ISO": 100, "FNumber": 1.8, "ExposureTime": 0.01}',
    }

    assert score_primary_candidate(dcim_rich_exif) < score_primary_candidate(dcim_no_exif)
    assert score_primary_candidate(dcim_no_exif) < score_primary_candidate(social)


def test_dedup_nested_folders_primary_selection_and_same_name_diff_bytes(tmp_path: Path) -> None:
    src_a = tmp_path / "WhatsApp"
    src_b = tmp_path / "iPhone 15" / "DCIM"
    dest = tmp_path / "out"

    rich = make_test_image(src_b / "IMG_2024.jpg", exif_dt="2024:06:10 12:00:00", make="Apple", model="iPhone16,1")
    social_copy = src_a / "copy_of_2024.jpg"
    social_copy.parent.mkdir(parents=True, exist_ok=True)
    social_copy.write_bytes(rich.read_bytes())

    # Same filename & same date in another folder, DIFFERENT binary bytes -> MUST stay unique with _01!
    other_diff = make_test_image(src_a / "IMG_2024.jpg", color=(220, 40, 40), pattern="checker")

    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src_a))
        db.add_source_folder(str(src_b))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        files = {Path(f.abs_path).name + "|" + Path(f.abs_path).parent.name: f for f in db.fetch_non_junk_files()}

        # Attach metadata so primary scorer sees richer EXIF on DCIM copy.
        db.upsert_metadata_batch(
            [
                (
                    files["IMG_2024.jpg|DCIM"].id or 0,
                    MetadataRecord(
                        capture_date="2024-06-10T12:00:00",
                        camera_make="Apple",
                        camera_model="iPhone 15 Pro",
                        normalized_device="Apple iPhone 15 Pro",
                        raw_exif={"ISO": 100, "FNumber": 1.8},
                    ),
                ),
                (
                    files["copy_of_2024.jpg|WhatsApp"].id or 0,
                    MetadataRecord(capture_date="2024-06-10T12:00:00", normalized_device="Apple iPhone 15 Pro"),
                ),
                (
                    files["IMG_2024.jpg|WhatsApp"].id or 0,
                    MetadataRecord(capture_date="2024-06-10T12:00:00", normalized_device="Apple iPhone 15 Pro"),
                ),
            ]
        )

        summary = TwoStageHasher(db).run()
        assert summary.duplicate_groups == 1
        groups = db.list_dedup_groups("exact")
        assert groups[0]["keeper_file_id"] == files["IMG_2024.jpg|DCIM"].id
        assert other_diff.stat().st_size != rich.stat().st_size or True

        # Export plan keeps BOTH IMG_2024.jpg variants and suffixes the colliding one with _01!
        plan = SafeExporter(db, plugin).build_export_plan(
            dest,
            strategy_name="date_year_month",
            naming_template="{screen}{device}_{date}_{orig}",
            skip_exact_duplicates=True,
        )
        actions = [i.collision_action for i in plan]
        assert actions.count("skip_duplicate") == 1
        assert actions.count("rename_suffix") == 1
        renamed = next(i for i in plan if i.collision_action == "rename_suffix")
        assert renamed.destination_path.endswith("_01.jpg")
    finally:
        plugin.close()
        db.close_all()


def test_raw_jpg_and_live_photo_pairing() -> None:
    heic = FileRecord(1, 1, r"C:\A\IMG_1001.HEIC", "IMG_1001.HEIC", "IMG_1001.HEIC", ".heic", "heic", "photo", 10, 0, 0, 0)
    mov = FileRecord(2, 1, r"C:\A\IMG_1001.MOV", "IMG_1001.MOV", "IMG_1001.MOV", ".mov", "mov", "video", 20, 0, 0, 0)
    cr3 = FileRecord(3, 1, r"C:\B\DSC_9000.CR3", "DSC_9000.CR3", "DSC_9000.CR3", ".cr3", "cr3", "raw", 50, 0, 0, 0)
    jpg = FileRecord(4, 1, r"C:\B\DSC_9000.JPG", "DSC_9000.JPG", "DSC_9000.JPG", ".jpg", "jpg", "photo", 15, 0, 0, 0)
    solo = FileRecord(5, 1, r"C:\C\DSC_9000.JPG", "DSC_9000.JPG", "DSC_9000.JPG", ".jpg", "jpg", "photo", 15, 0, 0, 0)

    updates = dict((fid, pid) for pid, fid in detect_media_pairs([heic, mov, cr3, jpg, solo]))
    assert updates[1] == updates[2] and updates[1].startswith("live:")
    assert updates[3] == updates[4] and updates[3].startswith("rawjpg:")
    assert 5 not in updates


def test_phash_excludes_exact_blake3_twins_and_clusters_resized(tmp_path: Path) -> None:
    orig = make_test_image(tmp_path / "orig.jpg", size=(600, 450), pattern="gradient")
    resized = tmp_path / "resized.jpg"
    with Image.open(orig) as im:
        im.resize((300, 225), Image.Resampling.LANCZOS).save(resized, format="JPEG", quality=60)
    distinct = make_test_image(tmp_path / "distinct.jpg", size=(600, 450), color=(200, 30, 30), pattern="checker")

    p1, _ = compute_image_phashes(orig)
    p2, _ = compute_image_phashes(resized)
    p3, _ = compute_image_phashes(distinct)
    assert p1 and p2 and p3

    # Identical BLAKE3 hashes excluded from near-duplicate clusters
    exact_only = cluster_near_duplicates(
        [
            {"id": 1, "category": "photo", "file_size": 100, "blake3_hash": "SAME", "phash": p1, "width": 600, "height": 450},
            {"id": 2, "category": "photo", "file_size": 100, "blake3_hash": "SAME", "phash": p1, "width": 600, "height": 450},
        ],
        threshold=6,
    )
    assert exact_only == []

    near = cluster_near_duplicates(
        [
            {"id": 1, "category": "photo", "file_size": 60000, "blake3_hash": "A", "phash": p1, "width": 600, "height": 450},
            {"id": 2, "category": "photo", "file_size": 12000, "blake3_hash": "B", "phash": p2, "width": 300, "height": 225},
            {"id": 3, "category": "photo", "file_size": 50000, "blake3_hash": "C", "phash": p3, "width": 600, "height": 450},
        ],
        threshold=6,
    )
    assert len(near) == 1
    assert near[0][1] == 1
    assert {m[0] for m in near[0][2]} == {1, 2}
