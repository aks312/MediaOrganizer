"""Tests for isolated instances (--data-dir, --name) and automatic portable.flag mode."""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.core.config import AppConfig, SecretStore, load_config, save_config
from src.core.database import DatabaseManager
from src.core.logging_config import configure_logging
from src.core.paths import detect_portable_mode, get_default_data_dir, resolve_instance_context
from src.main import run_self_test
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.main_window import MainWindow


def test_default_launch_uses_localappdata(tmp_path: Path, monkeypatch) -> None:
    empty_root = tmp_path / "app_default"
    empty_root.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalApp"))
    resolved, is_portable, name = resolve_instance_context(app_root=empty_root)
    assert is_portable is False
    assert name == ""
    assert resolved == get_default_data_dir()
    assert resolved == (tmp_path / "LocalApp" / "MediaVault")


def test_data_dir_isolates_db_settings_and_logs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalApp"))
    default_dir = get_default_data_dir()
    isolated = tmp_path / "Sister_Media_Catalog"

    resolved, is_portable, name = resolve_instance_context(
        str(isolated),
        "Sister",
        app_root=tmp_path / "app",
        create_dir=True,
    )
    assert resolved == isolated.resolve()
    assert is_portable is False
    assert name == "Sister"
    assert isolated.is_dir()

    cfg = load_config(resolved)
    cfg.theme = "dark"
    save_config(cfg)
    configure_logging(cfg.log_dir)
    db = DatabaseManager(cfg.db_path)
    try:
        assert cfg.db_path == resolved / "mediavault.db"
        assert cfg.config_path == resolved / "settings.json"
        assert cfg.log_dir == resolved / "logs"
        assert cfg.db_path.is_file()
        assert cfg.config_path.is_file()
        assert (cfg.log_dir / "mediavault.log").is_file()
        # Default %LOCALAPPDATA%\MediaVault MUST remain untouched!
        assert not default_dir.exists()
    finally:
        db.close_all()


def test_portable_flag_empty_and_with_label(tmp_path: Path) -> None:
    app_root = tmp_path / "portable_app"
    app_root.mkdir()
    flag = app_root / "portable.flag"

    # Empty portable.flag -> portable mode, <app_root>/data, empty label
    flag.write_text("", encoding="utf-8")
    assert detect_portable_mode(app_root) == (True, app_root / "data", "")
    resolved, is_portable, name = resolve_instance_context(app_root=app_root)
    assert is_portable is True
    assert resolved == (app_root / "data").resolve()
    assert name == ""

    # Labeled portable.flag -> first non-empty line becomes default instance name
    flag.write_text("\n  Sister Media  \nignored second line\n", encoding="utf-8")
    resolved2, is_portable2, name2 = resolve_instance_context(app_root=app_root)
    assert is_portable2 is True
    assert resolved2 == (app_root / "data").resolve()
    assert name2 == "Sister Media"

    # Explicit --name overrides portable.flag label
    _r3, p3, n3 = resolve_instance_context(name_arg="Guest", app_root=app_root)
    assert p3 is True and n3 == "Guest"

    # Explicit --data-dir overrides portable.flag directory
    custom_dir = tmp_path / "override_dir"
    r4, p4, n4 = resolve_instance_context(str(custom_dir), "Custom", app_root=app_root)
    assert p4 is False and r4 == custom_dir.resolve() and n4 == "Custom"


def test_mainwindow_displays_instance_label_and_db_path(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultIsoTest")
    win = MainWindow(
        config=cfg,
        db=db,
        plugin=plugin,
        secrets=secrets,
        instance_name="Sister Media",
        portable_mode=False,
    )
    try:
        assert "[Sister Media]" in win.windowTitle()
        assert win._profile_badge is not None
        assert win._profile_badge.text() == "Profile: Sister Media"
        assert str(cfg.db_path) in win._settings._db_lbl.text()
    finally:
        win.close()
        app.processEvents()

    # Empty name + portable_mode=True -> Portable Mode badge
    cfg2 = AppConfig(data_dir=str(tmp_path / "p2"))
    db2 = DatabaseManager(cfg2.db_path)
    win2 = MainWindow(
        config=cfg2,
        db=db2,
        plugin=MediaDomainPlugin(),
        secrets=SecretStore(service="MediaVaultIsoTest"),
        instance_name="",
        portable_mode=True,
    )
    try:
        assert "[Portable]" in win2.windowTitle()
        assert win2._profile_badge is not None
        assert win2._profile_badge.text() == "Portable Mode"
    finally:
        win2.close()
        app.processEvents()


def test_self_test_reports_instance_fields(tmp_path: Path, capsys) -> None:
    custom = tmp_path / "st_custom"
    custom.mkdir()
    rc = run_self_test(data_dir=custom, portable_mode=True, instance_name="TestProfile")
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["data_dir"] == str(custom)
    assert payload["portable_mode"] is True
    assert payload["instance_name"] == "TestProfile"
