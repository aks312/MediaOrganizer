"""Tests for brand icons, paginated DuplicatesView, junk filter dropdown, and v4/v5 additive migrations."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QApplication

from src.core.config import AppConfig, SecretStore
from src.core.database import (
    _MIGRATION_V1,
    _MIGRATION_V2,
    _MIGRATION_V3,
    _MIGRATION_V4,
    DatabaseManager,
)
from src.core.paths import get_asset_path
from src.core.plugin_base import FileRecord
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.main_window import MainWindow


def test_brand_icons_exist_and_mainwindow_sets_icon(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    ico = get_asset_path("mediavault.ico")
    png = get_asset_path("mediavault.png")
    assert ico.is_file() and ico.stat().st_size > 1000
    assert png.is_file() and png.stat().st_size > 1000
    assert not QIcon(str(ico)).isNull()
    assert not QPixmap(str(png)).isNull()

    cfg = AppConfig(data_dir=str(tmp_path))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultIconTest")
    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        assert not win.windowIcon().isNull()
        # Check Catalog junk dropdown modes (now includes Presets & Assets only)
        assert win._catalog._junk_combo.count() == 4
        assert win._catalog._junk_combo.itemData(0) == "hide"
        assert win._catalog._junk_combo.itemData(1) == "only"
        assert win._catalog._junk_combo.itemData(2) == "presets"
        assert win._catalog._junk_combo.itemData(3) == "all"
    finally:
        win.close()
        app.processEvents()


def test_paginated_duplicates_view_handles_450_groups(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultDupPageTest")

    sid = db.add_source_folder(str(tmp_path / "src"))
    sess = db.create_scan_session("media")
    records = []
    for g in range(450):
        for c in (0, 1):
            records.append(
                FileRecord(
                    None,
                    sid,
                    str(tmp_path / "src" / f"g{g:03d}_{c}.jpg"),
                    f"g{g:03d}_{c}.jpg",
                    f"g{g:03d}_{c}.jpg",
                    ".jpg",
                    "jpg",
                    "photo",
                    1024 + g,
                    0,
                    0,
                    0,
                )
            )
    db.upsert_files_batch(records, sess)
    all_files = db.fetch_non_junk_files()
    sizes = {int(f.id): f.file_size for f in all_files if f.id is not None}
    groups = []
    for i in range(0, len(all_files), 2):
        f0, f1 = all_files[i], all_files[i + 1]
        groups.append((f"hash_{i // 2:04d}", int(f0.id), [(int(f0.id), 0), (int(f1.id), 0)]))
    db.replace_dedup_groups("exact", groups, sizes)

    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        win._nav.setCurrentRow(4)
        win._duplicates.wait_for_refresh()
        # Page size is 200 -> 450 groups split into 200 / 200 / 50!
        assert win._duplicates._exact_list.count() == 200
        assert "Page 1 / 3 (450 groups)" in win._duplicates._exact_page_lbl.text()
        # Cleanup buttons strictly locked when zero exports exist
        assert win._duplicates._recycle_sel_btn.isEnabled() is False
        assert win._duplicates._recycle_all_btn.isEnabled() is False

        win._duplicates._step_page("exact", 2)
        win._duplicates.wait_for_refresh()
        assert win._duplicates._exact_list.count() == 50
        assert "Page 3 / 3" in win._duplicates._exact_page_lbl.text()
    finally:
        win.close()
        app.processEvents()


def test_v4_to_v5_and_iter005_v5_additive_migrations_preserve_data(tmp_path: Path) -> None:
    # Build a populated v4 database fixture manually (simulating pre-Iter-005 user DB).
    db_path = tmp_path / "legacy_v4.db"
    conn = sqlite3.connect(str(db_path))
    try:
        for script in (_MIGRATION_V1, _MIGRATION_V2, _MIGRATION_V3, _MIGRATION_V4):
            conn.executescript(script)
        for v in (1, 2, 3, 4):
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, '2026-01-01', 'legacy')",
                (v,),
            )
        conn.execute(
            "INSERT INTO source_folders(path, label, enabled, recursive, added_at) VALUES ('C:/Keep', 'Keep', 1, 1, '2026-01-01')"
        )
        conn.execute(
            """
            INSERT INTO files(source_folder_id, abs_path, rel_path, file_name, extension, file_type, category,
                              file_size, mtime_ns, ctime_ns, atime_ns, blake3_hash, updated_at)
            VALUES (1, 'C:/Keep/photo.jpg', 'photo.jpg', 'photo.jpg', '.jpg', 'jpg', 'photo',
                    5000, 0, 0, 0, 'legacy_hash_1', '2026-01-01')
            """
        )
        conn.execute(
            "INSERT INTO ai_enrichment(blake3_hash, model_name, caption, enriched_at) VALUES ('legacy_hash_1', 'gemini-2.5-flash', 'Saved caption', '2026-01-01')"
        )
        conn.commit()
    finally:
        conn.close()

    # Open through DatabaseManager -> MUST migrate v4 -> v8 non-destructively!
    db = DatabaseManager(db_path)
    try:
        with db.read_connection() as c:
            ver = c.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            assert ver == 8
            assert db.has_fts5() is True
            fcols = {r[1] for r in c.execute("PRAGMA table_info(files)").fetchall()}
            assert {"deleted_after_export", "deleted_at", "deleted_verified_dest"} <= fcols
            acols = {r[1] for r in c.execute("PRAGMA table_info(ai_enrichment)").fetchall()}
            assert "suggestions_applied" in acols
            row = c.execute("SELECT file_name, deleted_after_export FROM files").fetchone()
            assert row[0] == "photo.jpg" and row[1] == 0
            cap = c.execute("SELECT caption, suggestions_applied FROM ai_enrichment").fetchone()
            assert cap[0] == "Saved caption" and cap[1] == 0
            idxs = {r[1] for r in c.execute("SELECT type, name FROM sqlite_master WHERE type='index'").fetchall()}
            assert "idx_files_blake3_junk" in idxs
            assert "idx_export_items_hash_verified" in idxs
    finally:
        db.close_all()
