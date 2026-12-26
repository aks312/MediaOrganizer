"""Tests for SQLite v6 turbo upgrade: hot/cold zlib split, FTS5 search, and lock-free WAL reads."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import zlib
from pathlib import Path

from src.core.database import (
    _MIGRATION_V1,
    _MIGRATION_V2,
    _MIGRATION_V3,
    _MIGRATION_V4,
    _MIGRATION_V5,
    DatabaseManager,
)
from src.core.plugin_base import EnrichmentResult, FileRecord, MetadataRecord


def test_v5_to_v6_migration_compresses_raw_json_and_preserves_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v5.db"
    huge_exif = {"Make": "Samsung", "Model": "dm1q", "MakerNote": "Z" * 16_000}
    huge_json_str = json.dumps(huge_exif)

    conn = sqlite3.connect(str(db_path))
    try:
        for script in (_MIGRATION_V1, _MIGRATION_V2, _MIGRATION_V3, _MIGRATION_V4, _MIGRATION_V5):
            conn.executescript(script)
        for v in (1, 2, 3, 4, 5):
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, '2026-01-01', 'legacy')",
                (v,),
            )
        # Also simulate an explicit all_metadata_json column from legacy v5 fixtures.
        conn.execute("ALTER TABLE media_metadata ADD COLUMN all_metadata_json TEXT")
        conn.execute(
            "INSERT INTO source_folders(path, label, enabled, recursive, added_at) VALUES ('C:/Src', 'Src', 1, 1, '2026-01-01')"
        )
        conn.execute(
            """
            INSERT INTO files(source_folder_id, abs_path, rel_path, file_name, extension, file_type, category,
                              file_size, mtime_ns, ctime_ns, atime_ns, blake3_hash, updated_at)
            VALUES (1, 'C:/Src/pune_01.jpg', 'pune_01.jpg', 'pune_01.jpg', '.jpg', 'jpg', 'photo',
                    50000, 0, 0, 0, 'hv5_1', '2026-01-01')
            """
        )
        conn.execute(
            """
            INSERT INTO media_metadata(file_id, normalized_device, location_city, location_country,
                                       raw_exif_json, all_metadata_json, extracted_at)
            VALUES (1, 'Samsung_Galaxy_S23', 'Pune', 'India', ?, ?, '2026-01-01')
            """,
            (huge_json_str, huge_json_str),
        )
        conn.execute(
            """
            INSERT INTO ai_enrichment(blake3_hash, model_name, caption, tags_json, event_label, enriched_at)
            VALUES ('hv5_1', 'gemini-2.5-flash', 'Evening drive in Pune', '["pune","sunset"]', 'Pune Drive', '2026-01-01')
            """
        )
        conn.commit()
    finally:
        conn.close()

    db = DatabaseManager(db_path)
    try:
        assert db.has_fts5() is True
        with db.read_connection() as c:
            ver = c.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            assert ver == 8
            hot = c.execute("SELECT raw_exif_json, all_metadata_json FROM media_metadata WHERE file_id = 1").fetchone()
            assert hot["raw_exif_json"] == "{}"
            assert hot["all_metadata_json"] is None
            cold = c.execute("SELECT raw_json_zlib FROM media_raw_metadata WHERE file_id = 1").fetchone()
            assert cold is not None
            assert len(cold["raw_json_zlib"]) < len(huge_json_str) / 10
            assert json.loads(zlib.decompress(cold["raw_json_zlib"]).decode("utf-8")) == huge_exif

        # Lazy single-row decompression returns full metadata identically!
        det = db.get_file_detail(1)
        assert det is not None
        assert det["file_name"] == "pune_01.jpg"
        assert json.loads(det["raw_exif_json"]) == huge_exif
        assert json.loads(det["all_metadata_json"]) == huge_exif

        # FTS5 populated automatically during migration
        assert db.count_catalog(search="pune") == 1
        assert db.count_catalog(search="sunset") == 1
    finally:
        db.close_all()


def test_fts5_search_10000_rows_fast_and_safe(tmp_path: Path) -> None:
    total = 10_000
    db = DatabaseManager(tmp_path / "fts10k.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        records = [
            FileRecord(
                None,
                sid,
                str(tmp_path / "src" / f"item_{i:05d}.jpg"),
                f"item_{i:05d}.jpg",
                f"item_{i:05d}.jpg" if i != 7777 else "taj_mahal_golden.jpg",
                ".jpg",
                "jpg",
                "photo",
                2048 + i,
                0,
                0,
                0,
            )
            for i in range(total)
        ]
        for start in range(0, total, 2500):
            db.upsert_files_batch(records[start : start + 2500], sess)

        db.update_full_hashes([("h_7777", 7778)])
        db.upsert_metadata_batch(
            [
                (
                    7778,
                    MetadataRecord(
                        capture_date="2025-11-08T17:30:00",
                        normalized_device="Canon_EOS_R6_MarkII",
                        location_city="Agra",
                        location_state="Uttar Pradesh",
                        location_country="India",
                        raw_exif={"Make": "Canon", "Model": "EOS R6", "ISO": 100},
                    ),
                )
            ]
        )
        db.upsert_enrichment(
            EnrichmentResult(
                "h_7777",
                "gemini-2.5-flash",
                "Marble monument at sunset",
                ("monument", "heritage"),
                "travel",
                event_label="Agra Weekend",
            )
        )

        # Warm index query & time all 4 search dimensions (< 100 ms each).
        for term in ("taj_mahal", "Canon_EOS_R6", "Agra", "heritage"):
            t0 = time.perf_counter()
            rows = db.query_catalog(search=term, limit=50)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert len(rows) == 1 and rows[0]["file_name"] == "taj_mahal_golden.jpg"
            assert elapsed_ms < 100.0, f"FTS5 search for {term!r} took {elapsed_ms:.1f}ms"

        # Special FTS operator characters must NOT raise syntax errors!
        assert db.count_catalog(search='(foo-bar: "OR" NOT*)') == 0
        # 1-char query falls back cleanly to LIKE without crashing
        assert db.count_catalog(search="t") >= 1
        # Fast aggregate helpers
        ai_counts = db.get_ai_enrichment_counts()
        assert ai_counts["total_enriched"] == 1
        assert db.get_pending_ai_suggestions_count() == 1
        dash = db.get_dashboard_stats()
        assert dash["total_files"] == total
    finally:
        db.close_all()


def test_wal_concurrent_reads_do_not_block_during_write_tx(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "wal_conc.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [FileRecord(None, sid, str(tmp_path / "src" / "a.jpg"), "a.jpg", "a.jpg", ".jpg", "jpg", "photo", 100, 0, 0, 0)],
            sess,
        )

        writer_in_tx = threading.Event()
        release_writer = threading.Event()
        reader_finished = threading.Event()
        reader_result: dict[str, int] = {}

        def _writer() -> None:
            with db.transaction() as conn:
                conn.execute("UPDATE files SET file_size = 999 WHERE id = 1")
                writer_in_tx.set()
                release_writer.wait(timeout=3.0)

        def _reader() -> None:
            writer_in_tx.wait(timeout=3.0)
            # Must read committed snapshot immediately WITHOUT waiting for writer!
            reader_result["cnt"] = db.count_catalog()
            reader_finished.set()

        tw = threading.Thread(target=_writer)
        tr = threading.Thread(target=_reader)
        tw.start()
        tr.start()
        assert reader_finished.wait(timeout=1.5), "WAL reader blocked behind active write transaction!"
        assert reader_result["cnt"] == 1
        release_writer.set()
        tw.join(timeout=3.0)
        tr.join(timeout=3.0)
    finally:
        db.close_all()
