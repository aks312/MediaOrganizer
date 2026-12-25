"""Offscreen PySide6 GUI smoke test verifying all 8 views instantiate and switch cleanly."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.main_window import MainWindow
from tests.conftest import make_test_image


def test_main_window_all_views_smoke(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path), theme="light")
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultSmokeTest")

    src = tmp_path / "src"
    make_test_image(src / "photo.jpg", exif_dt="2024:01:02 03:04:05")
    db.add_source_folder(str(src))

    window = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)
    try:
        assert window._stack.count() == 8
        for idx in range(8):
            window._nav.setCurrentRow(idx)
            app.processEvents()
        window.apply_theme("dark")
        app.processEvents()
        window.apply_theme("light")
        app.processEvents()
    finally:
        window.close()
        app.processEvents()
