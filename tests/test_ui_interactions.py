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

        for idx in range(8):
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
        app.processEvents()
        # Only 250 rows loaded per page, NOT all 2,000!
        assert win._catalog._model.rowCount() == 250
        assert win._catalog._total_count == 2000
        first_row = win._catalog._model.row_at(0)
        assert first_row is not None and "raw_exif_json" not in first_row

        # Advance page & filter search
        win._catalog._next_page()
        assert win._catalog._page_index == 1
        win._catalog._search.setText("photo_1999")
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
