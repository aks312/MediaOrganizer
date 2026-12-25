"""End-to-end pipeline safety test proving read-only sources, dedup, verification, and idempotency."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter, validate_destination_root
from src.core.hasher import TwoStageHasher, compute_blake3_file
from src.core.scanner import MediaScanner
from src.plugins.media.pipeline import run_metadata_extraction
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image, snapshot_tree


def test_full_pipeline_read_only_verified_and_idempotent(tmp_path: Path) -> None:
    src_a = tmp_path / "source_a"
    src_b = tmp_path / "source_b"
    dest = tmp_path / "export_out"

    # Unique EXIF photo
    make_test_image(
        src_a / "DCIM" / "IMG_0001.jpg",
        exif_dt="2024:08:15 10:20:30",
        make="Apple",
        model="iPhone15,2",
        with_camera_exposure=True,
    )
    # Exact duplicate of IMG_0001.jpg inside Source B
    (src_b / "Backup").mkdir(parents=True, exist_ok=True)
    (src_b / "Backup" / "IMG_0001_copy.jpg").write_bytes((src_a / "DCIM" / "IMG_0001.jpg").read_bytes())
    # Screenshot in Source A
    make_test_image(
        src_a / "Screenshots" / "Screenshot_2024-09-01.png",
        size=(1080, 1920),
        color=(20, 20, 20),
        pattern="checker",
        fmt="PNG",
    )
    # Junk file in Source A
    (src_a / "Thumbs.db").write_bytes(b"junk-thumbs-data")
    # Same-named but DIFFERENT content file in Source B to test collision rename
    make_test_image(
        src_b / "IMG_0001.jpg",
        color=(200, 50, 50),
        pattern="checker",
        exif_dt="2024:08:15 10:20:30",
    )

    snap_a_before = snapshot_tree(src_a)
    snap_b_before = snapshot_tree(src_b)

    db = DatabaseManager(tmp_path / "catalog.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src_a))
        db.add_source_folder(str(src_b))

        # Safety: refuse destination inside source folder
        with pytest.raises(ValueError, match="cannot be inside"):
            validate_destination_root(src_a / "inside", [str(src_a)])

        # 1. Scan
        scan_res = MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(
            db.list_source_folders()
        )
        assert scan_res.status == "completed"
        assert scan_res.junk_files == 1

        # 2. Dedup
        dedup_res = TwoStageHasher(db).run()
        assert dedup_res.status == "completed"
        assert dedup_res.duplicate_groups == 1

        # 3. Metadata & classification
        meta_res = run_metadata_extraction(db, plugin)
        assert meta_res.status == "completed"
        assert meta_res.processed_count == 4

        # 4. Dry-run preview plan
        exporter = SafeExporter(db, plugin)
        plan = exporter.build_export_plan(
            dest,
            strategy_name="date_year_month",
            naming_template="{date}_{orig}",
            skip_exact_duplicates=True,
            split_screenshots=True,
        )
        actions = {i.collision_action for i in plan}
        assert "skip_duplicate" in actions
        assert "rename_suffix" in actions  # colliding IMG_0001.jpg with different bytes!

        dry = exporter.execute_export(
            plan,
            dest,
            strategy_name="date_year_month",
            naming_template="{date}_{orig}",
            dry_run=True,
        )
        assert dry.is_dry_run is True
        assert dry.copied_count == 0
        assert not dest.exists()  # Dry run writes NOTHING to disk!

        # 5. Real verified export (explicit sidecar-only mode to verify exact raw byte match + .xmp)
        real = exporter.execute_export(
            plan,
            dest,
            strategy_name="date_year_month",
            naming_template="{date}_{orig}",
            dry_run=False,
            write_xmp_sidecars=True,
            embed_xmp_tags=False,
            preserve_timestamps=True,
        )
        assert real.status == "completed"
        assert real.copied_count == 3  # 4 media - 1 exact duplicate
        assert real.skipped_count == 1
        assert real.conflict_count == 1
        assert real.error_count == 0

        # Verify no stray .mvtmp files remain and every media file has a valid XMP sidecar
        all_out = [p for p in dest.rglob("*") if p.is_file()]
        assert not any(p.suffix == ".mvtmp" for p in all_out)
        media_out = [p for p in all_out if p.suffix.lower() in {".jpg", ".png"}]
        assert len(media_out) == 3
        for mfile in media_out:
            xmp = mfile.with_suffix(mfile.suffix + ".xmp")
            assert xmp.is_file()
            ET.parse(xmp)

        # Screenshot landed inside Screenshots/
        assert any("Screenshots" in p.parts for p in media_out if p.suffix.lower() == ".png")

        # Verify BLAKE3 integrity of copied files
        copied_hashes = {compute_blake3_file(p) for p in media_out}
        expected_hashes = {
            compute_blake3_file(src_a / "DCIM" / "IMG_0001.jpg"),
            compute_blake3_file(src_a / "Screenshots" / "Screenshot_2024-09-01.png"),
            compute_blake3_file(src_b / "IMG_0001.jpg"),
        }
        assert copied_hashes == expected_hashes

        # Verify idempotent re-plan skips all already-copied identical files
        replan = exporter.build_export_plan(
            dest,
            strategy_name="date_year_month",
            naming_template="{date}_{orig}",
            skip_exact_duplicates=True,
            split_screenshots=True,
        )
        assert all(i.collision_action in {"skip_duplicate", "skip_identical"} for i in replan)

        # CRITICAL: Verify both source directories are 100% untouched (no XMP, no mtime/byte drift)!
        assert snapshot_tree(src_a) == snap_a_before
        assert snapshot_tree(src_b) == snap_b_before
    finally:
        plugin.close()
        db.close_all()
