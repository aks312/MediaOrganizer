"""Tests for safe in-app Profile Switcher (ProfileManager, AppSessionController, isolation & locks)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.core.config import SecretStore, load_config, save_config
from src.core.database import DatabaseManager
from src.core.plugin_base import FileRecord
from src.core.profiles import DEFAULT_PROFILE_ID, ProfileManager
from src.main import AppSessionController, run_self_test


def _seed_sample_file(db: DatabaseManager, src_dir: Path, name: str) -> None:
    src_dir.mkdir(parents=True, exist_ok=True)
    p = src_dir / name
    p.write_bytes(b"img-bytes-" + name.encode("utf-8"))
    sid = db.add_source_folder(str(src_dir))
    sess = db.create_scan_session("media")
    db.upsert_files_batch(
        [FileRecord(None, sid, str(p), name, name, ".jpg", "jpg", "photo", p.stat().st_size, 0, 0, 0)],
        sess,
    )


def test_zero_impact_bootstrap_preserves_default_db(tmp_path: Path) -> None:
    base = tmp_path / "MediaVault"
    base.mkdir()
    db_path = base / "mediavault.db"
    db = DatabaseManager(db_path)
    try:
        _seed_sample_file(db, tmp_path / "my_src", "mine_01.jpg")
    finally:
        db.close_all()

    cfg = load_config(base)
    cfg.theme = "dark"
    save_config(cfg)

    pm = ProfileManager(base)
    assert pm.registry_path.is_file()
    assert pm.active_profile_id == DEFAULT_PROFILE_ID
    default_rec = pm.get_active_profile()
    assert default_rec.is_default is True
    assert default_rec.data_dir is None
    assert pm.resolve_data_dir(default_rec) == base.resolve()

    # Original DB rows & settings remain 100% intact and untouched
    reopened = DatabaseManager(pm.resolve_data_dir(default_rec) / "mediavault.db")
    try:
        assert reopened.count_catalog(only_unique=False) == 1
        assert load_config(base).theme == "dark"
    finally:
        reopened.close_all()


def test_complete_data_isolation_default_and_custom_dirs(tmp_path: Path) -> None:
    base = tmp_path / "MediaVault"
    custom_dir = tmp_path / "Sister_Custom_Vault"
    pm = ProfileManager(base)

    # Seed default DB
    d_db = DatabaseManager(pm.resolve_data_dir(DEFAULT_PROFILE_ID) / "mediavault.db")
    try:
        _seed_sample_file(d_db, tmp_path / "src_default", "default_only.jpg")
    finally:
        d_db.close_all()

    # Create isolated profiles (default profiles/<slug> and custom path)
    sis = pm.create_profile("Sister")
    work = pm.create_profile("Work Archive", custom_dir=custom_dir)

    assert sis.id == "sister"
    assert pm.resolve_data_dir(sis) == (base / "profiles" / "sister").resolve()
    assert pm.resolve_data_dir(work) == custom_dir.resolve()

    sis_db = DatabaseManager(pm.resolve_data_dir(sis) / "mediavault.db")
    try:
        assert sis_db.count_catalog(only_unique=False) == 0
        _seed_sample_file(sis_db, tmp_path / "src_sis", "sis_a.jpg")
        _seed_sample_file(sis_db, tmp_path / "src_sis", "sis_b.jpg")
        assert sis_db.count_catalog(only_unique=False) == 2
    finally:
        sis_db.close_all()

    sis_cfg = load_config(pm.resolve_data_dir(sis))
    sis_cfg.theme = "light"
    save_config(sis_cfg)

    # Default DB & settings MUST remain 100% untouched
    d_check = DatabaseManager(pm.resolve_data_dir(DEFAULT_PROFILE_ID) / "mediavault.db")
    try:
        assert d_check.count_catalog(only_unique=False) == 1
        assert load_config(pm.resolve_data_dir(DEFAULT_PROFILE_ID)).theme == "system"
    finally:
        d_check.close_all()

    # Rename never moves DB folder
    old_dir = pm.resolve_data_dir(sis)
    renamed = pm.rename_profile(sis.id, "Sister Photos")
    assert renamed.name == "Sister Photos"
    assert pm.resolve_data_dir(renamed) == old_dir


def test_clean_ui_switch_cycle_and_active_job_guard(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    blocked_msgs: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _parent, title, text, *_a, **_kw: blocked_msgs.append(f"{title}: {text}") or QMessageBox.StandardButton.Ok,
    )

    app = QApplication.instance() or QApplication([])
    base = tmp_path / "MediaVault"
    pm = ProfileManager(base)
    d_db = DatabaseManager(pm.resolve_data_dir(DEFAULT_PROFILE_ID) / "mediavault.db")
    try:
        _seed_sample_file(d_db, tmp_path / "src_def", "hero.jpg")
    finally:
        d_db.close_all()
    sis = pm.create_profile("Sister")

    ctrl = AppSessionController(app, pm, secrets=SecretStore(service="MediaVaultProfTest"))
    win = ctrl.start()
    try:
        win._catalog.wait_for_refresh()
        assert "[Default (My Media)]" in win.windowTitle()
        assert win._catalog._total_count == 1
        assert win._profile_combo is not None
        assert win._profile_combo.count() == 2

        # Active job guard blocks switching cleanly (non-blocking mocked dialog)
        win._job_running = True
        assert ctrl.switch_profile(sis.id) is False
        assert any("currently running" in m for m in blocked_msgs)
        assert ctrl.active_profile is not None and ctrl.active_profile.id == DEFAULT_PROFILE_ID
        win._job_running = False

        # Switch Default -> Sister
        assert ctrl.switch_profile(sis.id) is True
        win_sis = ctrl.current_window
        assert win_sis is not None
        win_sis._catalog.wait_for_refresh()
        assert "[Sister]" in win_sis.windowTitle()
        assert win_sis._catalog._total_count == 0
        assert str(pm.resolve_data_dir(sis) / "mediavault.db") in win_sis._settings._db_lbl.text()

        # Non-default profile gets distinct accent box objectName
        assert win_sis._profile_box is not None
        assert win_sis._profile_box.objectName() == "profileBoxActive"

        # Switch Sister -> Default (original row reappears, zero thread leak/crash)
        assert ctrl.switch_profile(DEFAULT_PROFILE_ID) is True
        win_back = ctrl.current_window
        assert win_back is not None
        win_back._catalog.wait_for_refresh()
        assert "[Default (My Media)]" in win_back.windowTitle()
        assert win_back._catalog._total_count == 1
    finally:
        if ctrl.current_window is not None:
            ctrl.current_window.close()
            app.processEvents()


def test_delete_profile_safety_locks_preserve_user_media(tmp_path: Path) -> None:
    base = tmp_path / "MediaVault"
    pm = ProfileManager(base)
    media_dir = tmp_path / "precious_photos"
    media_dir.mkdir()
    photo = media_dir / "keep_me.jpg"
    photo.write_bytes(b"precious-data")

    # Cannot delete built-in default or currently active profile
    with pytest.raises(ValueError, match="Default"):
        pm.delete_profile(DEFAULT_PROFILE_ID)

    sis = pm.create_profile("Sister")
    pm.set_active_profile(sis.id)
    with pytest.raises(ValueError, match="active"):
        pm.delete_profile(sis.id)

    # Custom folder containing user media + catalog DB -> ONLY catalog artifacts removed
    custom_vault = tmp_path / "mixed_custom"
    custom_vault.mkdir()
    user_pic = custom_vault / "family.jpg"
    user_pic.write_bytes(b"never-delete")
    custom_prof = pm.create_profile("Mixed", custom_dir=custom_vault)
    (custom_vault / "mediavault.db").write_bytes(b"db")
    (custom_vault / "settings.json").write_text("{}", encoding="utf-8")

    trashed: list[str] = []

    def fake_trash(p: str | Path) -> None:
        trashed.append(str(p))
        pp = Path(p)
        if pp.is_dir():
            shutil.rmtree(pp)
        elif pp.exists():
            pp.unlink()

    pm.delete_profile(custom_prof.id, delete_catalog_files=True, trash_fn=fake_trash)
    assert pm.get_profile("mixed") is None
    assert user_pic.is_file()  # User media MUST NEVER be touched!
    assert photo.is_file()
    assert not (custom_vault / "mediavault.db").exists()
    assert not (custom_vault / "settings.json").exists()

    # Delete inactive default-path profile
    pm.set_active_profile(DEFAULT_PROFILE_ID)
    sis_dir = pm.resolve_data_dir(sis)
    pm.delete_profile(sis.id, delete_catalog_files=True, trash_fn=fake_trash)
    assert pm.get_profile("sister") is None
    assert not sis_dir.exists()
    assert photo.is_file()


def test_self_test_profile_fields(tmp_path: Path, capsys) -> None:
    rc = run_self_test(
        data_dir=tmp_path,
        active_profile="sister",
        profiles_count=2,
        instance_name="Sister",
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["active_profile"] == "sister"
    assert payload["profiles_count"] == 2
    assert payload["data_dir"] == str(tmp_path)
