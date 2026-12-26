"""Tests for Lightroom/Photoshop preset junk detection and unified Sync & Rearrange Destination."""

from __future__ import annotations

import os
from pathlib import Path

from src.core.database import DatabaseManager
from src.core.hasher import compute_blake3_file
from src.core.plugin_base import FileRecord, MetadataRecord
from src.core.rearranger import DestinationRearranger
from src.plugins.media.junk_filter import detect_editing_preset_or_asset, detect_junk
from src.plugins.media.plugin import MediaDomainPlugin


def test_dng_presets_and_editing_assets_vs_real_camera_raw() -> None:
    # Real camera DNG with optical EXIF MUST be protected!
    real_raw = {"Make": "Apple", "Model": "iPhone 15 Pro", "ExposureTime": 0.01, "ISO": 100}
    assert detect_editing_preset_or_asset(Path(r"D:\DCIM\IMG_0012.DNG"), 25_000_000, width=4032, height=3024, raw_exif=real_raw) == (False, "")

    # Preset DNG by name / Adobe software + small size
    assert detect_editing_preset_or_asset(Path(r"D:\Downloads\Moody_LR_Preset.dng"), 1_200_000, raw_exif={}) == (True, "editing_preset_or_asset")
    assert detect_editing_preset_or_asset(
        Path(r"D:\Downloads\warm_tone.dng"),
        900_000,
        width=800,
        height=600,
        raw_exif={"Software": "Adobe Lightroom Classic 13.0"},
    ) == (True, "editing_preset_or_asset")

    # Explicit editing assets & asset folders
    for asset_path in (
        r"D:\Edit\banner.psd",
        r"D:\Edit\film.cube",
        r"D:\Edit\vintage.lrtemplate",
        r"D:\Edit\brushes.abr",
        r"D:\Lightroom Presets\sunset.xmp",
        r"D:\Design Assets\sparkle_overlay.png",
        r"D:\Textures\grain.jpg",
    ):
        is_p, reason = detect_junk(Path(asset_path), 100_000, detect_presets=True)
        assert is_p is True and reason == "editing_preset_or_asset", asset_path

    # Respects toggle disabled
    assert detect_junk(Path(r"D:\Downloads\Moody_LR_Preset.dng"), 1_200_000, detect_presets=False) == (False, "")


def test_sync_and_rearrange_moves_and_recycles_newly_marked_junk(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    src.mkdir()
    dest.mkdir()

    good_src = src / "vacation.jpg"
    good_src.write_bytes(b"good-photo-bytes" * 40)
    preset_src = src / "moody_preset.dng"
    preset_src.write_bytes(b"preset-dng-bytes" * 40)

    old_good_dest = dest / "Camera_Roll" / "Unknown" / "2024" / "vacation.jpg"
    old_good_dest.parent.mkdir(parents=True)
    old_good_dest.write_bytes(good_src.read_bytes())

    old_preset_dest = dest / "RAW" / "Unknown" / "2024" / "moody_preset.dng"
    old_preset_dest.parent.mkdir(parents=True)
    old_preset_dest.write_bytes(preset_src.read_bytes())
    old_preset_sc = old_preset_dest.with_suffix(".dng.xmp")
    old_preset_sc.write_text("<xmp/>", encoding="utf-8")

    h_good = compute_blake3_file(good_src)
    h_preset = compute_blake3_file(preset_src)

    db = DatabaseManager(tmp_path / "sync.db")
    plugin = MediaDomainPlugin()
    try:
        sid = db.add_source_folder(str(src))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(None, sid, str(good_src), "vacation.jpg", "vacation.jpg", ".jpg", "jpg", "photo", good_src.stat().st_size, 0, 0, 0, blake3_hash=h_good),
                FileRecord(None, sid, str(preset_src), "moody_preset.dng", "moody_preset.dng", ".dng", "dng", "raw", preset_src.stat().st_size, 0, 0, 0, blake3_hash=h_preset, is_junk=True, junk_reason="editing_preset_or_asset"),
            ],
            sess,
        )
        rows = {f.file_name: f for f in db.fetch_files_by_ids([1, 2])}
        f_good, f_preset = rows["vacation.jpg"], rows["moody_preset.dng"]
        db.upsert_metadata_batch(
            [
                (int(f_good.id), MetadataRecord(capture_date="2024-07-04T12:00:00", normalized_device="Canon EOS M200", device_platform="Camera", device_source="metadata")),
                (int(f_preset.id), MetadataRecord(capture_date="2024-07-04T12:00:00", normalized_device="Unknown")),
            ]
        )
        run_id = db.create_export_run(
            strategy_name="bucket_device_year",
            naming_template="{orig}",
            destination_root=str(dest),
            is_dry_run=False,
            write_xmp=True,
            preserve_timestamps=True,
            planned_count=2,
        )
        db.record_export_item(
            export_run_id=run_id,
            file_id=int(f_good.id),
            source_path=str(good_src),
            destination_path=str(old_good_dest),
            collision_action="copy",
            status="copied",
            source_hash=h_good,
            dest_hash=h_good,
            verified_copy_hash_match=True,
        )
        db.record_export_item(
            export_run_id=run_id,
            file_id=int(f_preset.id),
            source_path=str(preset_src),
            destination_path=str(old_preset_dest),
            collision_action="copy",
            status="copied",
            source_hash=h_preset,
            dest_hash=h_preset,
            verified_copy_hash_match=True,
            sidecar_path=str(old_preset_sc),
            xmp_written=True,
        )

        rearranger = DestinationRearranger(db, plugin)
        plan = rearranger.build_sync_plan(
            dest,
            strategy_name="bucket_device_year",
            naming_template="{orig}",
            group_by_platform=True,
        )
        assert plan.move_count == 1
        assert plan.recycle_junk_count == 1
        assert plan.recycle_junk_bytes == preset_src.stat().st_size

        recycled_paths: list[str] = []

        def fake_trash(p: str | Path) -> None:
            recycled_paths.append(str(p))
            os.remove(p)

        summary = rearranger.execute_sync_plan(plan, recycle_junk=True, trash_fn=fake_trash)
        assert summary.status == "completed"
        assert summary.moved_count == 1
        assert summary.recycled_junk_count == 1
        assert summary.error_count == 0

        # Good file moved under Camera_Roll/Camera/Canon EOS M200/2024/
        assert (dest / "Camera_Roll" / "Camera" / "Canon EOS M200" / "2024" / "vacation.jpg").is_file()
        assert not old_good_dest.exists()
        # Both preset dest copy AND companion .xmp sidecar sent to mocked Recycle Bin
        assert str(old_preset_dest) in recycled_paths
        assert str(old_preset_sc) in recycled_paths
        # Sources MUST remain 100% untouched!
        assert good_src.is_file()
        assert preset_src.is_file()

        # export_items status updated to removed_junk
        with db.read_connection() as c:
            st_row = c.execute("SELECT status FROM export_items WHERE file_id = ?", (int(f_preset.id),)).fetchone()
            assert st_row["status"] == "removed_junk"
    finally:
        plugin.close()
        db.close_all()
