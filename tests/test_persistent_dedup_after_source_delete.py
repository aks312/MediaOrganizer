"""End-to-end test proving permanent dedup memory survives archiving and physically deleting Source A."""

from __future__ import annotations

import shutil
from pathlib import Path

from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.hasher import TwoStageHasher
from src.core.scanner import MediaScanner
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image


def test_persistent_dedup_after_source_archive_and_disk_delete(tmp_path: Path) -> None:
    src_a = tmp_path / "SourceA"
    src_b = tmp_path / "SourceB"
    dest = tmp_path / "Dest"
    img_a1 = make_test_image(src_a / "trip_1.jpg", color=(15, 45, 90))
    img_a2 = make_test_image(src_a / "trip_2.jpg", color=(80, 120, 40))

    db = DatabaseManager(tmp_path / "persist_dedup.db")
    plugin = MediaDomainPlugin()
    exporter = SafeExporter(db, plugin)
    try:
        # Step 1: Scan + Hash + Export Source A
        sid_a = db.add_source_folder(str(src_a))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run(hash_unique_files=True)
        plan_a = exporter.build_export_plan(
            dest, strategy_name="hybrid_bucket", naming_template="{screen}{device}_{date}_{orig}"
        )
        sum_a = exporter.execute_export(
            plan_a, dest, strategy_name="hybrid_bucket", naming_template="{screen}{device}_{date}_{orig}", dry_run=False
        )
        assert sum_a.copied_count == 2
        assert db.count_historical_exported_hashes() == 2

        # Step 2: Archive Source A AND physically delete Source A from disk!
        db.archive_source_folder(sid_a)
        assert db.list_source_folders(enabled_only=True) == []
        assert len(db.list_source_folders(include_archived=True)) == 1
        # Copy bytes into Source B before deleting Source A.
        src_b.mkdir()
        (src_b / "dup_of_1.jpg").write_bytes(img_a1.read_bytes())
        (src_b / "dup_of_2.jpg").write_bytes(img_a2.read_bytes())
        make_test_image(src_b / "brand_new.jpg", color=(200, 30, 30))
        shutil.rmtree(src_a)
        assert not src_a.exists()

        # Step 3: Add Source B -> Scan -> Hash -> Plan Export
        db.add_source_folder(str(src_b))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run(hash_unique_files=True)
        plan_b = exporter.build_export_plan(
            dest, strategy_name="hybrid_bucket", naming_template="{screen}{device}_{date}_{orig}"
        )
        copies = [p for p in plan_b if p.collision_action in {"copy", "rename_suffix"}]
        skips = [p for p in plan_b if p.collision_action == "skip_duplicate"]
        assert len(copies) == 1 and Path(copies[0].source_path).name == "brand_new.jpg"
        assert len(skips) == 2
        assert all("Historical" in s.reason or "Exact BLAKE3" in s.reason for s in skips)

        # Verify offline/missing active source logs non-fatal warning and keeps records intact!
        sid_off = db.add_source_folder(str(tmp_path / "UnpluggedDrive"))
        scan_off = MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(
            [{"id": sid_off, "path": str(tmp_path / "UnpluggedDrive"), "enabled": 1, "recursive": 1}]
        )
        assert scan_off.status == "completed" and scan_off.errors == 1
    finally:
        plugin.close()
        db.close_all()
