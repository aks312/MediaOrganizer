"""Tests for throttled progress emissions, stale request_id discarding, and async paginated UI."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.plugin_base import EnrichmentResult, FileRecord
from src.core.threading_utils import ProgressSnapshot, ThrottledProgressEmitter
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.main_window import MainWindow


def test_throttled_progress_emitter_caps_rate_and_preserves_final_100() -> None:
    received: list[ProgressSnapshot] = []
    emitter = ThrottledProgressEmitter(received.append, min_interval_ms=100)

    for i in range(1, 1001):
        emitter(ProgressSnapshot(stage="scan", current=i, total=1000, message=f"{i}/1000"))

    assert len(received) <= 15, f"Expected <= 15 throttled emissions, got {len(received)}"
    assert received[-1].current == 1000
    assert received[-1].percent == 100.0


def test_async_tab_switches_stale_request_discard_and_ai_pagination(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path), default_destination=str(tmp_path / "out"))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultAsyncUiTest")

    sid = db.add_source_folder(str(tmp_path / "src"))
    sess = db.create_scan_session("media")
    records = [
        FileRecord(
            None,
            sid,
            str(tmp_path / "src" / f"p_{i:03d}.jpg"),
            f"p_{i:03d}.jpg",
            f"p_{i:03d}.jpg",
            ".jpg",
            "jpg",
            "photo",
            1000 + i,
            0,
            0,
            0,
        )
        for i in range(320)
    ]
    db.upsert_files_batch(records, sess)
    files = db.fetch_non_junk_files()
    db.update_full_hashes([(f"ha_{i:03d}", int(f.id)) for i, f in enumerate(files)])
    for i in range(320):
        db.upsert_enrichment(
            EnrichmentResult(
                f"ha_{i:03d}", "gemini-2.5-flash", f"Caption {i}", ("tag",), "travel"
            )
        )

    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        # Switch quickly across Dashboard, Catalog, Duplicates, AI Enrich
        for idx in (0, 2, 4, 5):
            win._nav.setCurrentRow(idx)
            app.processEvents()

        win._dashboard.wait_for_refresh()
        win._catalog.wait_for_refresh()
        win._duplicates.wait_for_refresh()
        win._ai.wait_for_refresh()

        # Verify AI Enrich table is paginated at 250 rows/page (320 -> 250 on page 1, 70 on page 2)
        assert win._ai._model.rowCount() == 250
        assert "Page 1 / 2 (320 records)" in win._ai._page_lbl.text()
        win._ai._next_page()
        win._ai.wait_for_refresh()
        assert win._ai._model.rowCount() == 70
        assert "Page 2 / 2 (320 records)" in win._ai._page_lbl.text()

        # Verify stale request_id payloads are silently discarded on Catalog, Dashboard & AI!
        cat_before = win._catalog._total_count
        win._catalog._on_loaded(
            0,
            {"devices": None, "total": 99999, "total_pages": 1, "page_index": 0, "rows": []},
        )
        assert win._catalog._total_count == cat_before

        dash_before = win._dashboard._card_media._value.text()
        win._dashboard._on_loaded(
            0,
            {
                "tools": {"exiftool": None, "ffprobe": None, "ffmpeg": None},
                "key_info": (None, "none"),
                "stats": {"unique_media_count": 99999, "media_count": 99999, "photo_count": 0, "video_count": 0, "raw_count": 0, "junk_count": 0, "unique_bytes": 0, "total_bytes": 0, "sources_count": 0, "exact_groups": 0, "dup_copy_count": 0, "exact_reclaimable": 0, "near_groups": 0, "phash_count": 0, "screenshot_count": 0, "meta_count": 0},
                "ai_stats": {"total_enriched": 0, "photos_enriched": 0, "videos_enriched": 0, "raw_enriched": 0, "screenshots_enriched": 0, "remaining": 0, "failed_count": 0},
                "sessions": [],
            },
        )
        assert win._dashboard._card_media._value.text() == dash_before

        ai_before = win._ai._total_enriched_rows
        win._ai._on_loaded(
            0,
            {
                "key_present": False,
                "key_src": "none",
                "ai_stats": {"total_enriched": 0, "photos_enriched": 0, "videos_enriched": 0, "raw_enriched": 0, "screenshots_enriched": 0, "remaining": 0, "failed_count": 0},
                "suggestions_count": 0,
                "total_rows": 0,
                "total_pages": 1,
                "page_index": 0,
                "formatted": [],
            },
        )
        assert win._ai._total_enriched_rows == ai_before
    finally:
        win.close()
        app.processEvents()
