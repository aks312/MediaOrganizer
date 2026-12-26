"""Tests for per-source custom destinations and independent per-destination BLAKE3 dedup."""

from __future__ import annotations

from pathlib import Path

from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.hasher import TwoStageHasher
from src.core.scanner import MediaScanner
from src.plugins.media.plugin import MediaDomainPlugin


def test_per_source_custom_destination_and_independent_dedup(tmp_path: Path) -> None:
    src_a = tmp_path / "src_main"
    src_b = tmp_path / "src_sister"
    dest_main = tmp_path / "dest_main"
    dest_sister = tmp_path / "dest_sister"
    for p in (src_a, src_b, dest_main, dest_sister):
        p.mkdir()

    shared_bytes = b"shared-family-photo-" * 100
    unique_a_bytes = b"unique-main-photo-" * 100
    dup_b_bytes = b"sister-internal-dup-" * 100

    (src_a / "family.jpg").write_bytes(shared_bytes)
    (src_a / "mine.jpg").write_bytes(unique_a_bytes)
    (src_b / "family_copy.jpg").write_bytes(shared_bytes)
    (src_b / "sis_1.jpg").write_bytes(dup_b_bytes)
    (src_b / "sis_2.jpg").write_bytes(dup_b_bytes)

    db = DatabaseManager(tmp_path / "multi_dest.db")
    plugin = MediaDomainPlugin()
    try:
        id_a = db.add_source_folder(str(src_a))
        id_b = db.add_source_folder(str(src_b))
        db.set_source_custom_destination(id_b, str(dest_sister))

        scanner = MediaScanner(db, plugin.classifier, plugin.plugin_id)
        scanner.scan_sources(db.list_source_folders(enabled_only=True))
        TwoStageHasher(db).run()

        # Verify Catalog destination filters
        assert db.count_catalog(destination_filter="all", only_unique=False) == 5
        assert db.count_catalog(destination_filter="default", only_unique=False) == 2
        assert db.count_catalog(destination_filter=str(dest_sister), only_unique=False) == 3

        targets = db.list_export_targets(str(dest_main))
        assert len(targets) == 2
        default_t = next(t for t in targets if t["kind"] == "default")
        custom_t = next(t for t in targets if t["kind"] == "custom")
        assert default_t["source_ids"] == [id_a]
        assert custom_t["source_ids"] == [id_b]

        exporter = SafeExporter(db, plugin)
        # Export Source A -> Dest_Main (2 unique files: family.jpg + mine.jpg)
        plan_a = exporter.build_export_plan(
            dest_main,
            strategy_name="date_year_only",
            naming_template="{orig}",
            skip_exact_duplicates=True,
            source_folder_ids=[id_a],
        )
        sum_a = exporter.execute_export(
            plan_a,
            dest_main,
            strategy_name="date_year_only",
            naming_template="{orig}",
            dry_run=False,
            embed_xmp_tags=False,
            write_xmp_sidecars=False,
            preserve_timestamps=False,
        )
        assert sum_a.copied_count == 2
        assert sum_a.skipped_count == 0

        # Export Source B -> Dest_Sister: shared family photo MUST copy here too,
        # while internal duplicate sis_1/sis_2 inside Source B is deduplicated to 1 copy!
        plan_b = exporter.build_export_plan(
            dest_sister,
            strategy_name="date_year_only",
            naming_template="{orig}",
            skip_exact_duplicates=True,
            source_folder_ids=[id_b],
        )
        copy_b = [i for i in plan_b if i.collision_action in {"copy", "rename_suffix"}]
        skip_b = [i for i in plan_b if i.collision_action == "skip_duplicate"]
        assert len(copy_b) == 2
        assert len(skip_b) == 1

        sum_b = exporter.execute_export(
            plan_b,
            dest_sister,
            strategy_name="date_year_only",
            naming_template="{orig}",
            dry_run=False,
            embed_xmp_tags=False,
            write_xmp_sidecars=False,
            preserve_timestamps=False,
        )
        assert sum_b.copied_count == 2
        assert sum_b.skipped_count == 1

        # Both destinations physically contain the shared family photo!
        main_files = {p.name for p in dest_main.rglob("*.jpg")}
        sister_files = {p.name for p in dest_sister.rglob("*.jpg")}
        assert "family.jpg" in main_files and "mine.jpg" in main_files
        assert "family_copy.jpg" in sister_files
        assert len(sister_files) == 2
    finally:
        plugin.close()
        db.close_all()
