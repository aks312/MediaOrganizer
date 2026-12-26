"""Offscreen PySide6 UI interaction, scale/pagination, override propagation, and shutdown tests."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.plugin_base import FileRecord, MetadataRecord
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.main_window import MainWindow
from src.ui.workers import ThumbnailLruCache
from tests.conftest import make_test_image


def test_ui_all_views_themes_and_source_management(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path), theme="light")
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultUiTest")

    src = tmp_path / "src"
    make_test_image(src / "sample.jpg", exif_dt="2024:03:04 05:06:07")

    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        fid = db.add_source_folder(str(src))
        win._scan.refresh()
        assert win._scan._table.rowCount() == 1
        db.remove_source_folder(fid)
        win._scan.refresh()
        assert win._scan._table.rowCount() == 0

        for idx in range(9):
            win._nav.setCurrentRow(idx)
            app.processEvents()
        win.apply_theme("dark")
        app.processEvents()
        win.apply_theme("light")
        app.processEvents()
    finally:
        win.close()
        app.processEvents()


def test_catalog_pagination_2000_rows_and_low_memory_model(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path), default_destination=str(tmp_path / "out"))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultScaleTest")

    src = tmp_path / "src"
    src.mkdir()
    sid = db.add_source_folder(str(src))
    sess = db.create_scan_session("media")
    records = [
        FileRecord(
            id=None,
            source_folder_id=sid,
            abs_path=str(src / f"photo_{i:04d}.jpg"),
            rel_path=f"photo_{i:04d}.jpg",
            file_name=f"photo_{i:04d}.jpg",
            extension=".jpg",
            file_type="jpg",
            category="photo",
            file_size=1024 + i,
            mtime_ns=1_700_000_000_000_000_000,
            ctime_ns=1_700_000_000_000_000_000,
            atime_ns=1_700_000_000_000_000_000,
        )
        for i in range(2000)
    ]
    db.upsert_files_batch(records, sess)
    files = db.fetch_non_junk_files()
    # Attach large raw_exif_json blobs to confirm CatalogTableModel does NOT load them.
    heavy_exif = {"MakerNote": "X" * 1024, "Note": "heavy"}
    db.upsert_metadata_batch(
        [
            (
                f.id or 0,
                MetadataRecord(
                    capture_date="2024-06-15T12:00:00",
                    normalized_device="Apple iPhone 15",
                    raw_exif=heavy_exif,
                ),
            )
            for f in files
        ]
    )

    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        win._nav.setCurrentRow(2)
        win._catalog.wait_for_refresh()
        # Only 250 rows loaded per page, NOT all 2,000!
        assert win._catalog._model.rowCount() == 250
        assert win._catalog._total_count == 2000
        first_row = win._catalog._model.row_at(0)
        assert first_row is not None and "raw_exif_json" not in first_row

        # Advance page & filter search (trigger debounced search immediately)
        win._catalog._next_page()
        win._catalog.wait_for_refresh()
        assert win._catalog._page_index == 1
        win._catalog._search.setText("photo_1999")
        win._catalog._search_timer.stop()
        win._catalog._reset_and_refresh()
        win._catalog.wait_for_refresh()
        assert win._catalog._model.rowCount() == 1
    finally:
        win.close()
        app.processEvents()


def test_manual_override_recalculates_planned_export_path(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    src = tmp_path / "src"
    dest = tmp_path / "out"
    img = make_test_image(src / "ambig.png", fmt="PNG", size=(1080, 1920))

    cfg = AppConfig(data_dir=str(tmp_path), default_destination=str(dest), split_screenshots=True)
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultOverrideTest")

    sid = db.add_source_folder(str(src))
    sess = db.create_scan_session("media")
    db.upsert_files_batch(
        [
            FileRecord(
                id=None,
                source_folder_id=sid,
                abs_path=str(img),
                rel_path="ambig.png",
                file_name="ambig.png",
                extension=".png",
                file_type="png",
                category="photo",
                file_size=img.stat().st_size,
                mtime_ns=1_700_000_000_000_000_000,
                ctime_ns=1_700_000_000_000_000_000,
                atime_ns=1_700_000_000_000_000_000,
            )
        ],
        sess,
    )
    fid = db.fetch_non_junk_files()[0].id or 0
    db.upsert_metadata_batch(
        [(fid, MetadataRecord(capture_date="2024-08-10T10:00:00", normalized_device="Unknown", is_screenshot=False))]
    )

    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        win._catalog.recalculate_planned_paths()
        before = db.get_file_detail(fid)
        assert before is not None and "Screenshots" not in before["export_bucket"]

        # Trigger override via PreviewPane controls -> screenshot + custom device + new date
        win._catalog._preview.show_record(before)
        win._catalog._preview._ov_shot.setChecked(True)
        win._catalog._preview._ov_device.setText("Google Pixel 9")
        win._catalog._preview._ov_date.setText("2025-01-02T03:04:05")
        win._catalog._preview._save_override()

        after = db.get_file_detail(fid)
        assert after is not None
        assert after["is_screenshot"] == 1
        assert "Screenshots/2025/01" in after["export_bucket"]
        assert "screen_Google_Pixel_9_2025-01-02_030405_ambig.png" in after["planned_export_path"]
    finally:
        win.close()
        app.processEvents()


def test_lru_thumbnail_cache_cap_and_safe_close_with_active_worker(tmp_path: Path) -> None:
    cache = ThumbnailLruCache(max_items=8)
    for i in range(20):
        img = QImage(4, 4, QImage.Format.Format_RGBA8888)
        cache.put(f"p{i}", img)
    assert len(cache) == 8
    assert cache.get("p0") is None
    assert cache.get("p19") is not None

    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultCloseTest")
    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)

    stopped = threading.Event()

    def _long_job(_pause, cancel, _progress):
        for _ in range(100):
            if cancel.is_set():
                stopped.set()
                return "cancelled"
            time.sleep(0.02)
        return "done"

    win._start_job("Long Test Job", _long_job, win._scan.job_bar, lambda _r: None)
    app.processEvents()
    win.close()
    app.processEvents()
    assert stopped.is_set()


def test_unique_catalog_default_copies_badge_lazy_tree_and_reset_refresh(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QGroupBox, QPushButton

    from src.core.hasher import TwoStageHasher
    from src.core.plugin_base import ExportPlanItem
    from src.core.scanner import MediaScanner
    from src.ui.views.export_view import build_export_tree_index

    app = QApplication.instance() or QApplication([])
    src = tmp_path / "src"
    p1 = make_test_image(src / "a.jpg", color=(30, 80, 150))
    p2 = src / "b_copy.jpg"
    p2.write_bytes(p1.read_bytes())

    cfg = AppConfig(data_dir=str(tmp_path), default_destination=str(tmp_path / "out"))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultUniqueUiTest")
    db.add_source_folder(str(src))
    MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
    TwoStageHasher(db).run()

    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        # Default catalog shows ONLY 1 unique canonical item with Copies == 2
        win._catalog.refresh()
        win._catalog.wait_for_refresh()
        assert win._catalog._total_count == 1
        row0 = win._catalog._model.row_at(0)
        assert row0 is not None and row0["copy_count"] == 2

        # Toggle "Show duplicate copies" -> shows both rows
        win._catalog._show_copies_chk.setChecked(True)
        win._catalog.wait_for_refresh()
        assert win._catalog._total_count == 2

        # Dashboard shows unique vs scanned metrics
        stats = db.get_dashboard_stats()
        assert stats["unique_media_count"] == 1 and stats["media_count"] == 2

        # Lazy Folder Tree index rolls up 2,000 items cleanly & renders only top level initially
        big_plan = [
            ExportPlanItem(
                file_id=i,
                source_path=rf"C:\Src\img_{i}.jpg",
                destination_path=str(tmp_path / "out" / "Camera_Roll" / "2025" / "11 - November" / f"img_{i}.jpg"),
                source_size=1024,
                source_hash=None,
                collision_action="copy",
            )
            for i in range(2000)
        ]
        root_node = build_export_tree_index(big_plan, str(tmp_path / "out"))
        assert root_node.file_count == 2000
        assert root_node.total_bytes == 2000 * 1024

        win._export._on_plan_ready(big_plan)
        assert win._export._tree.topLevelItemCount() == 1
        top = win._export._tree.topLevelItem(0)
        assert "2,000 file(s)" in top.text(1)

        # Verify plain QLabels have NO literal "&&", while mnemonic widgets escape "&" as "&&".
        from PySide6.QtWidgets import QCheckBox, QLabel

        for lbl in win.findChildren(QLabel):
            assert "&&" not in lbl.text(), f"Literal '&&' rendered in QLabel: {lbl.text()!r}"
        for w in win.findChildren(QPushButton) + win.findChildren(QGroupBox) + win.findChildren(QCheckBox):
            txt = w.title() if isinstance(w, QGroupBox) else w.text()
            cleaned = txt.replace("&&", "")
            assert "&" not in cleaned, f"Unescaped ampersand in mnemonic widget text: {txt!r}"

        # Android / Samsung codename normalization check
        from src.plugins.media.device_detector import normalize_device_name

        assert normalize_device_name("Samsung", "dm1q") == "Samsung_Galaxy_S23"
        assert normalize_device_name("Samsung", "dm2q") == "Samsung_Galaxy_S23_Plus"
        assert normalize_device_name("Samsung", "dm3q") == "Samsung_Galaxy_S23_Ultra"
        assert normalize_device_name("Samsung", "e1q") == "Samsung_Galaxy_S24"
        assert normalize_device_name("Samsung", "e3q") == "Samsung_Galaxy_S24_Ultra"
        assert normalize_device_name("Google", "husky") == "Google_Pixel_8_Pro"

        # Verify disabled Cancel button uses muted disabled QSS (not active bright red #DC2626/#EF4444)
        from src.ui.theme import build_stylesheet

        for mode in ("light", "dark"):
            qss = build_stylesheet(mode)
            assert "QPushButton#dangerBtn:disabled" in qss
            disabled_block = qss.split("QPushButton#dangerBtn:disabled", 1)[1].split("}", 1)[0]
            assert "#DC2626" not in disabled_block and "#EF4444" not in disabled_block

        # Verify every primary action button & checkbox across the UI has a plain-English tooltip
        for btn in win.findChildren(QPushButton):
            assert btn.toolTip().strip() != "", f"Missing tooltip on button: {btn.text()!r}"
        for chk in win.findChildren(QCheckBox):
            assert chk.toolTip().strip() != "", f"Missing tooltip on checkbox: {chk.text()!r}"

        # Verify Sample File column populates in AIEnrichView
        from src.core.plugin_base import EnrichmentResult

        db.upsert_enrichment(
            EnrichmentResult(
                blake3_hash=db.fetch_non_junk_files()[0].blake3_hash or "h0",
                model_name="gemini-2.5-flash",
                caption="Sample test caption",
                tags=("test",),
            )
        )
        win._ai.refresh()
        win._ai.wait_for_refresh()
        assert win._ai._model.rowCount() >= 1
        sample_idx = win._ai._model.index(0, 0)
        assert win._ai._model.data(sample_idx) in {"a.jpg", "b_copy.jpg"}

        # Verify Devices tab renders asynchronously + ExportView has platform dropdown & Rearrange button
        win._nav.setCurrentRow(3)
        win._devices.wait_for_refresh()
        assert win._export._platform_combo.count() == 2
        assert win._export._platform_combo.toolTip().strip() != ""
        assert win._export._rearrange_btn.toolTip().strip() != ""

        # Reset UI refresh clears export tree & catalog state immediately
        db.clear_catalog(keep_ai_cache=True)
        win._on_data_reset(False)
        win._catalog.wait_for_refresh()
        assert win._export._tree.topLevelItemCount() == 0
        assert win._catalog._total_count == 0
    finally:
        win.close()
        app.processEvents()


def test_iter009_v7_to_v8_migration_and_ui_polish(tmp_path: Path) -> None:
    import sqlite3

    from src.core.database import (
        _MIGRATION_V1,
        _MIGRATION_V2,
        _MIGRATION_V3,
        _MIGRATION_V4,
        _MIGRATION_V5,
    )

    app = QApplication.instance() or QApplication([])
    db_path = tmp_path / "mediavault.db"
    conn = sqlite3.connect(str(db_path))
    try:
        for script in (_MIGRATION_V1, _MIGRATION_V2, _MIGRATION_V3, _MIGRATION_V4, _MIGRATION_V5):
            conn.executescript(script)
        for v in (1, 2, 3, 4, 5, 6, 7):
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, '2026-01-01', 'legacy')",
                (v,),
            )
        conn.execute(
            "INSERT INTO source_folders(path, label, enabled, recursive, added_at) VALUES ('C:/Src', 'Src', 1, 1, '2026-01-01')"
        )
        conn.execute(
            """
            INSERT INTO files(source_folder_id, abs_path, rel_path, file_name, extension, file_type, category,
                              file_size, mtime_ns, ctime_ns, atime_ns, blake3_hash, updated_at)
            VALUES (1, 'C:/Src/keep.jpg', 'keep.jpg', 'keep.jpg', '.jpg', 'jpg', 'photo',
                    5000, 0, 0, 0, 'hv7_1', '2026-01-01')
            """
        )
        conn.execute(
            """
            INSERT INTO export_runs(strategy_name, naming_template, destination_root, is_dry_run,
                                    write_xmp, preserve_timestamps, started_at, status, planned_count)
            VALUES ('hybrid_bucket', '{orig}', 'H:/Media', 0, 1, 1, '2026-01-01', 'completed', 1)
            """
        )
        conn.execute(
            """
            INSERT INTO export_items(export_run_id, file_id, source_path, destination_path,
                                     collision_action, status, source_hash, verified_copy_hash_match, processed_at)
            VALUES (1, 1, 'C:/Src/keep.jpg', 'H:/Media/keep.jpg', 'copy', 'copied', 'hv7_1', 1, '2026-01-01')
            """
        )
        conn.commit()
    finally:
        conn.close()

    cfg = AppConfig(data_dir=str(tmp_path))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultIter009Test")
    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        with db.read_connection() as c:
            ver = c.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            assert ver == 8
            ei = c.execute("SELECT dest_root FROM export_items WHERE id = 1").fetchone()
            assert ei["dest_root"] == "H:/Media"

        # ExportView filename format is wide enough & target dropdown exists
        assert win._export._tmpl_edit.minimumWidth() >= 220
        assert win._export._target_combo.count() >= 1
        assert "Sync" in win._export._rearrange_btn.text()

        # DevicesView status bar resets cleanly after a no-progress job completes
        win._nav.setCurrentRow(3)
        win._devices.wait_for_refresh()
        win._start_job("Resolve Devices with AI", lambda _p, _c, _pr: [], win._devices.job_bar, lambda _r: win._devices.job_bar.reset_idle("AI resolve complete — no suggestions"))
        win._pool.waitForDone(3000)
        app.processEvents()
        assert "Starting" not in win._devices.job_bar.status_label.text()

        # Double-clicking a device row opens Library Catalog filtered to that device
        assert win._devices._table.rowCount() >= 1
        win._devices._on_row_double_clicked(0, 0)
        win._catalog.wait_for_refresh()
        assert win._nav.currentRow() == 2
        assert win._catalog._dev_combo.currentText() == "Unknown"
    finally:
        win.close()
        app.processEvents()
