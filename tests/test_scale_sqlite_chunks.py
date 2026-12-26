"""Scale tests exceeding SQLite's 32,766 SQLITE_MAX_VARIABLE_NUMBER limit (35,000+ rows)."""

from __future__ import annotations

from pathlib import Path

from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.plugin_base import EnrichmentResult, FileRecord, MetadataRecord
from src.plugins.media.ai_enricher import get_pending_ai_suggestions
from src.plugins.media.plugin import MediaDomainPlugin


def test_35000_rows_no_too_many_sql_variables(tmp_path: Path) -> None:
    total_rows = 35_000
    db = DatabaseManager(tmp_path / "scale35k.db")
    plugin = MediaDomainPlugin()
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        records = [
            FileRecord(
                id=None,
                source_folder_id=sid,
                abs_path=str(tmp_path / "src" / f"f_{i:06d}.jpg"),
                rel_path=f"f_{i:06d}.jpg",
                file_name=f"f_{i:06d}.jpg",
                extension=".jpg",
                file_type="jpg",
                category="photo",
                file_size=1024 + (i % 5000),
                mtime_ns=1_700_000_000_000_000_000,
                ctime_ns=1_700_000_000_000_000_000,
                atime_ns=1_700_000_000_000_000_000,
            )
            for i in range(total_rows)
        ]
        # Insert in fast batches.
        for start in range(0, total_rows, 5000):
            db.upsert_files_batch(records[start : start + 5000], sess)

        all_ids = list(range(1, total_rows + 1))

        # Insert metadata for a sample plus verify chunked lookup of ALL 35,000 IDs.
        db.upsert_metadata_batch(
            [
                (i, MetadataRecord(capture_date="2025-05-01T12:00:00", normalized_device="Apple iPhone 15"))
                for i in range(1, 3501)
            ]
        )
        db.update_full_hashes([(f"h_{i}", i) for i in range(1, 51)])
        db.upsert_enrichment(
            EnrichmentResult(
                "h_1", "gemini-2.5-flash", "UI screenshot", ("ui",), "screenshot_ui", is_screenshot_ai=True
            )
        )

        # Must NEVER raise sqlite3.OperationalError: too many SQL variables!
        fetched = db.fetch_files_by_ids(all_ids)
        assert len(fetched) == total_rows

        meta_map = db.get_metadata_map(all_ids)
        assert len(meta_map) == 3500

        bundle = get_pending_ai_suggestions(db)
        assert len(bundle.screenshots) == 1

        exporter = SafeExporter(db, plugin)
        updated = exporter.recalc_planned_paths_for_ids(
            all_ids[:1000],
            tmp_path / "dest",
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
        )
        assert updated == 1000

        plan = exporter.build_export_plan(
            tmp_path / "dest",
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
            persist_planned_paths=False,
        )
        assert len(plan) == total_rows
    finally:
        plugin.close()
        db.close_all()
