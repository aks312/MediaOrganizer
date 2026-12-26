"""Tests for multi-locked post-export duplicate cleanup (Recycle Bin only)."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.core.database import DatabaseManager
from src.core.hasher import TwoStageHasher, compute_blake3_file
from src.core.scanner import MediaScanner
from src.core.trash import verify_and_recycle_duplicates
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image


def _setup_dup_db(tmp_path: Path):
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    dest.mkdir()
    p_orig = make_test_image(src / "Camera" / "orig.jpg", color=(10, 20, 30))
    p_dup = src / "Backup" / "dup.jpg"
    p_dup.parent.mkdir(parents=True, exist_ok=True)
    p_dup.write_bytes(p_orig.read_bytes())

    db = DatabaseManager(tmp_path / "trash_test.db")
    plugin = MediaDomainPlugin()
    db.add_source_folder(str(src))
    MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
    TwoStageHasher(db).run()
    groups = db.list_dedup_groups("exact")
    assert len(groups) == 1
    keeper = next(m for m in groups[0]["members"] if m["is_keeper"])
    dup = next(m for m in groups[0]["members"] if not m["is_keeper"])
    return db, plugin, dest, keeper, dup


def test_duplicate_delete_blocked_before_export_and_without_confirm(tmp_path: Path) -> None:
    db, plugin, _dest, keeper, dup = _setup_dup_db(tmp_path)
    try:
        # Before export: zero eligible verified duplicates
        assert db.list_eligible_verified_duplicates() == []
        recycled_paths: list[str] = []

        # Lock 1: confirm_accepted=False must raise PermissionError
        with pytest.raises(PermissionError):
            verify_and_recycle_duplicates(db, [], confirm_accepted=False, trash_fn=lambda p: recycled_paths.append(str(p)))

        # Lock 2 & 3: even if forced into candidates list before export, MUST be blocked!
        fake_row = {
            "group_type": "exact",
            "is_keeper": 0,
            "file_id": dup["file_id"],
            "abs_path": dup["abs_path"],
            "file_size": dup["file_size"],
            "blake3_hash": dup["blake3_hash"],
        }
        summary = verify_and_recycle_duplicates(
            db, [fake_row], confirm_accepted=True, trash_fn=lambda p: recycled_paths.append(str(p))
        )
        assert summary.recycled_count == 0
        assert summary.skipped_count == 1
        assert recycled_paths == []

        # Lock 2: Keeper row MUST be blocked even if passed explicitly
        keeper_row = {**fake_row, "is_keeper": 1, "file_id": keeper["file_id"], "abs_path": keeper["abs_path"]}
        k_sum = verify_and_recycle_duplicates(
            db, [keeper_row], confirm_accepted=True, trash_fn=lambda p: recycled_paths.append(str(p))
        )
        assert k_sum.recycled_count == 0 and recycled_paths == []
    finally:
        plugin.close()
        db.close_all()


def test_duplicate_delete_blocked_when_dest_missing_and_succeeds_when_live(tmp_path: Path) -> None:
    db, plugin, dest, keeper, dup = _setup_dup_db(tmp_path)
    try:
        exported_file = dest / "orig.jpg"
        exported_file.write_bytes(Path(keeper["abs_path"]).read_bytes())
        digest = compute_blake3_file(exported_file)
        run_id = db.create_export_run(
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
            destination_root=str(dest),
            is_dry_run=False,
            write_xmp=False,
            preserve_timestamps=True,
            planned_count=1,
        )
        db.record_export_item(
            export_run_id=run_id,
            file_id=keeper["file_id"],
            source_path=keeper["abs_path"],
            destination_path=str(exported_file),
            collision_action="copy",
            status="copied",
            source_hash=digest,
            dest_hash=digest,
            verified_copy_hash_match=True,
            xmp_written=False,
        )

        # Simulate unplugged / moved destination drive -> MUST BLOCK!
        exported_moved = dest / "moved_away.jpg"
        exported_file.rename(exported_moved)
        eligible = db.list_eligible_verified_duplicates()
        assert len(eligible) == 1
        recycled_paths: list[str] = []
        blocked = verify_and_recycle_duplicates(
            db, eligible, confirm_accepted=True, trash_fn=lambda p: recycled_paths.append(str(p))
        )
        assert blocked.recycled_count == 0 and blocked.skipped_count == 1
        assert recycled_paths == []
        assert "missing or drive unavailable" in blocked.blocked_reasons[0]

        # Restore live exported copy -> SUCCEEDS (only non-keeper recycled, keeper untouched!)
        exported_moved.rename(exported_file)
        ok_sum = verify_and_recycle_duplicates(
            db, eligible, confirm_accepted=True, trash_fn=lambda p: recycled_paths.append(str(p))
        )
        assert ok_sum.status == "completed"
        assert ok_sum.recycled_count == 1
        assert recycled_paths == [dup["abs_path"]]

        # DB records deleted_after_export=1 for duplicate, 0 for keeper
        dup_det = db.get_file_detail(dup["file_id"])
        keeper_det = db.get_file_detail(keeper["file_id"])
        assert dup_det is not None and dup_det["deleted_after_export"] == 1
        assert dup_det["deleted_verified_dest"] == str(exported_file)
        assert keeper_det is not None and keeper_det["deleted_after_export"] == 0
        # Eligible list is now empty
        assert db.list_eligible_verified_duplicates() == []
    finally:
        plugin.close()
        db.close_all()


def test_duplicate_delete_supports_post_xmp_modified_dest(tmp_path: Path) -> None:
    db, plugin, dest, keeper, _dup = _setup_dup_db(tmp_path)
    try:
        orig_bytes = Path(keeper["abs_path"]).read_bytes()
        src_hash = compute_blake3_file(keeper["abs_path"])
        exported_file = dest / "orig_with_xmp.jpg"
        # Simulate embedded XMP slightly growing the exported copy bytes.
        exported_file.write_bytes(orig_bytes + b"XMP_PADDING_METADATA_BLOCK")
        post_xmp_hash = compute_blake3_file(exported_file)

        run_id = db.create_export_run(
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
            destination_root=str(dest),
            is_dry_run=False,
            write_xmp=True,
            preserve_timestamps=True,
            planned_count=1,
        )
        db.record_export_item(
            export_run_id=run_id,
            file_id=keeper["file_id"],
            source_path=keeper["abs_path"],
            destination_path=str(exported_file),
            collision_action="copy",
            status="copied",
            source_hash=src_hash,
            dest_hash=src_hash,
            verified_copy_hash_match=True,
            post_xmp_hash=post_xmp_hash,
            xmp_written=True,
        )
        recycled: list[str] = []
        eligible = db.list_eligible_verified_duplicates()
        summary = verify_and_recycle_duplicates(
            db, eligible, confirm_accepted=True, verify_hash=True, trash_fn=lambda p: recycled.append(str(p))
        )
        assert summary.recycled_count == 1 and len(recycled) == 1
    finally:
        plugin.close()
        db.close_all()
