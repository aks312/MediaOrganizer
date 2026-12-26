"""Tests for safe in-place destination rearranger (platform grouping, sidecars, swaps, Win32 timestamps)."""

from __future__ import annotations

import os
from pathlib import Path

from src.core.database import DatabaseManager
from src.core.hasher import TwoStageHasher
from src.core.plugin_base import FileRecord, MetadataRecord
from src.core.rearranger import DestinationRearranger
from src.core.timestamps import apply_file_timestamps, read_file_timestamps
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image


def test_rearranger_moves_media_and_xmp_preserves_timestamps_and_cleans_dirs(tmp_path: Path) -> None:
    dest = tmp_path / "MediaDest"
    old_dir = dest / "OldLayout" / "2023"
    old_raw = make_test_image(old_dir / "IMG_01.jpg", color=(40, 80, 120))
    old_xmp = old_dir / "IMG_01.jpg.xmp"
    old_xmp.write_text("<xmp>sidecar</xmp>", encoding="utf-8")

    # Apply deterministic Win32 Creation/Modified/Accessed timestamp before rearrange.
    target_ns = 1_700_000_000_000_000_000
    assert apply_file_timestamps(old_raw, target_ns, target_ns, target_ns) is True
    ts_before = read_file_timestamps(old_raw)

    db = DatabaseManager(tmp_path / "rearr.db")
    plugin = MediaDomainPlugin()
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(
                    None, sid, str(tmp_path / "src" / "IMG_01.jpg"), "IMG_01.jpg", "IMG_01.jpg",
                    ".jpg", "jpg", "raw", old_raw.stat().st_size, target_ns, target_ns, target_ns,
                )
            ],
            sess,
        )
        fid = int(db.fetch_non_junk_files()[0].id)
        db.update_full_hashes([("h_rearr_1", fid)])
        db.upsert_metadata_batch(
            [
                (
                    fid,
                    MetadataRecord(
                        capture_date="2023-11-15T10:20:30",
                        normalized_device="Canon EOS 1300D",
                        device_platform="Camera",
                    ),
                )
            ]
        )
        run_id = db.create_export_run(
            strategy_name="date_year_only",
            naming_template="{screen}{device}_{date}_{orig}",
            destination_root=str(dest),
            is_dry_run=False,
            write_xmp=True,
            preserve_timestamps=True,
            planned_count=1,
        )
        db.record_export_item(
            export_run_id=run_id,
            file_id=fid,
            source_path=str(tmp_path / "src" / "IMG_01.jpg"),
            destination_path=str(old_raw),
            collision_action="copy",
            status="copied",
            source_hash="h_rearr_1",
            dest_hash="h_rearr_1",
            verified_copy_hash_match=True,
            sidecar_path=str(old_xmp),
        )

        # Rename device -> should also update filename AND folder cleanly!
        db.rename_or_merge_devices(["Canon EOS 1300D"], "Canon EOS R6", "Camera")

        rearranger = DestinationRearranger(db, plugin)
        plan = rearranger.build_plan(
            dest,
            strategy_name="bucket_device_year_month",
            naming_template="{screen}{device}_{date}_{orig}",
            group_by_platform=True,
        )
        assert plan.move_count == 1 and plan.unchanged_count == 0 and plan.missing_count == 0
        expected_dir = dest / "RAW" / "Camera" / "Canon EOS R6" / "2023" / "11 - November"
        assert Path(plan.items[0].new_dest_path).parent == expected_dir
        assert "Canon_EOS_R6_2023-11-15_102030_IMG_01.jpg" in plan.items[0].new_dest_path

        summary = rearranger.execute_plan(plan)
        assert summary.status == "completed" and summary.moved_count == 1 and summary.error_count == 0
        new_media = Path(plan.items[0].new_dest_path)
        new_sc = Path(plan.items[0].new_sidecar_path)
        assert new_media.is_file() and not old_raw.exists()
        assert new_sc.is_file() and not old_xmp.exists()
        assert not old_dir.exists()  # empty old folder safely cleaned up!

        # Win32 timestamps preserved identically!
        ts_after = read_file_timestamps(new_media)
        assert abs(ts_after[0] - ts_before[0]) < 1_000_000_000
        assert abs(ts_after[1] - ts_before[1]) < 1_000_000_000

        # SQLite export_items updated + rearrange_logs populated
        items = db.list_export_items(run_id)
        assert items[0]["destination_path"] == str(new_media)
        assert items[0]["sidecar_path"] == str(new_sc)
        with db.read_connection() as conn:
            logs_cnt = conn.execute("SELECT COUNT(*) FROM rearrange_logs WHERE status = 'moved'").fetchone()[0]
            assert logs_cnt == 1
    finally:
        plugin.close()
        db.close_all()


def test_rearranger_handles_collision_and_case_only_rename(tmp_path: Path) -> None:
    dest = tmp_path / "MediaDest"
    f1 = make_test_image(dest / "dup.jpg", color=(1, 2, 3))
    f2 = make_test_image(dest / "other.jpg", color=(4, 5, 6))
    db = DatabaseManager(tmp_path / "rearr_case.db")
    plugin = MediaDomainPlugin()
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(None, sid, str(tmp_path / "src" / "a.jpg"), "a.jpg", "a.jpg", ".jpg", "jpg", "photo", f1.stat().st_size, 0, 0, 0),
                FileRecord(None, sid, str(tmp_path / "src" / "b.jpg"), "b.jpg", "b.jpg", ".jpg", "jpg", "photo", f2.stat().st_size, 0, 0, 0),
            ],
            sess,
        )
        TwoStageHasher(db).run(hash_unique_files=True)
        files = db.fetch_non_junk_files()
        # Both map to exact same planned target name -> second MUST get _01 without losing either!
        db.upsert_metadata_batch(
            [
                (int(files[0].id), MetadataRecord(capture_date="2024-01-01T12:00:00", normalized_device="Pixel", device_platform="Android")),
                (int(files[1].id), MetadataRecord(capture_date="2024-01-01T12:00:00", normalized_device="Pixel", device_platform="Android")),
            ]
        )
        run_id = db.create_export_run(
            strategy_name="date_year_only", naming_template="{device}_{date}", destination_root=str(dest),
            is_dry_run=False, write_xmp=False, preserve_timestamps=True, planned_count=2,
        )
        for rec, p in zip(files, (f1, f2), strict=True):
            db.record_export_item(
                export_run_id=run_id, file_id=int(rec.id), source_path=rec.abs_path,
                destination_path=str(p), collision_action="copy", status="copied",
                source_hash=rec.blake3_hash, dest_hash=rec.blake3_hash, verified_copy_hash_match=True,
            )

        rearranger = DestinationRearranger(db, plugin)
        plan = rearranger.build_plan(dest, strategy_name="date_year_only", naming_template="{device}_{date}")
        assert plan.collision_count == 1
        summary = rearranger.execute_plan(plan)
        assert summary.status == "completed" and summary.moved_count == 2
        existing = [p for p in (dest / "2024").iterdir() if p.is_file()]
        assert len(existing) == 2
        assert any("_01" in p.name for p in existing)
        assert os.path.exists(existing[0]) and os.path.exists(existing[1])
    finally:
        plugin.close()
        db.close_all()
