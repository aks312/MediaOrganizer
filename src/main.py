"""MediaVault desktop application entry point (supports ``--self-test`` diagnostics)."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import importlib
import json
import sys
import tempfile
import threading
import traceback
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from src.core.config import SecretStore, load_config
from src.core.database import DatabaseManager
from src.core.logging_config import (
    append_crash_traceback,
    configure_logging,
    enable_crash_handler,
    get_logger,
)
from src.core.paths import get_asset_path, resolve_instance_context
from src.core.profiles import ProfileManager, ProfileRecord
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.main_window import MainWindow
from src.ui.theme import build_stylesheet


def run_self_test(
    *,
    data_dir: Path | None = None,
    portable_mode: bool = False,
    instance_name: str = "",
    active_profile: str = "default",
    profiles_count: int = 1,
) -> int:
    """Verify frozen/dev runtime health, imports, SQLite migrations, tools, and QSS themes.

    Prints a JSON diagnostic payload to stdout and returns 0 when healthy.
    """
    resolved_dir = data_dir if data_dir is not None else resolve_instance_context()[0]
    required_imports = [
        "PySide6",
        "blake3",
        "PIL",
        "pillow_heif",
        "imagehash",
        "piexif",
        "keyring",
        "google.genai",
        "send2trash",
    ]
    import_status: dict[str, bool] = {}
    errors: list[str] = []

    for mod_name in required_imports:
        try:
            importlib.import_module(mod_name)
            import_status[mod_name] = True
        except Exception as exc:
            import_status[mod_name] = False
            errors.append(f"import {mod_name}: {exc}")

    db_ok = False
    fts5_ok = False
    schema_version = 0
    tools: dict[str, str | None] = {}
    themes_ok = False
    keyring_ok = False

    try:
        with tempfile.TemporaryDirectory(prefix="mv_selftest_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            cfg = load_config(tmp_path)
            db = DatabaseManager(cfg.db_path)
            try:
                with db.read_connection() as conn:
                    row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
                    schema_version = int(row[0] or 0)
                fts5_ok = db.has_fts5()
                db_ok = schema_version >= 8
            finally:
                db.close_all()

            plugin = MediaDomainPlugin(
                exiftool_override=cfg.exiftool_path,
                ffprobe_override=cfg.ffprobe_path,
                ffmpeg_override=cfg.ffmpeg_path,
            )
            try:
                tools = plugin.get_tool_status()
            finally:
                plugin.close()
    except Exception as exc:
        errors.append(f"runtime check: {exc}")

    try:
        light_qss = build_stylesheet("light")
        dark_qss = build_stylesheet("dark")
        themes_ok = len(light_qss) > 500 and len(dark_qss) > 500
    except Exception as exc:
        errors.append(f"theme check: {exc}")

    try:
        keyring_ok = SecretStore().keyring_available()
    except Exception as exc:
        errors.append(f"keyring check: {exc}")

    icon_ico = get_asset_path("mediavault.ico")
    icon_png = get_asset_path("mediavault.png")
    icon_ok = icon_ico.is_file() and icon_png.is_file()
    if not icon_ok:
        errors.append(f"icon assets missing: {icon_ico} / {icon_png}")

    healthy = all(import_status.values()) and db_ok and fts5_ok and themes_ok and icon_ok
    payload = {
        "status": "ok" if healthy else "error",
        "frozen": bool(getattr(sys, "frozen", False)),
        "python": sys.version.split()[0],
        "data_dir": str(resolved_dir),
        "portable_mode": bool(portable_mode),
        "instance_name": instance_name,
        "active_profile": active_profile,
        "profiles_count": int(profiles_count),
        "imports": import_status,
        "sqlite_wal_migrations_ok": db_ok,
        "schema_version": schema_version,
        "fts5_ok": fts5_ok,
        "themes_ok": themes_ok,
        "icon_ok": icon_ok,
        "keyring_available": keyring_ok,
        "tools": tools,
        "errors": errors,
    }
    if sys.stdout is not None:
        print(json.dumps(payload, indent=2), flush=True)
    return 0 if healthy else 1


def _install_excepthook(log_dir: Path) -> None:
    logger = get_logger("crash")

    def handle_exception(exc_type, exc_value, exc_tb) -> None:  # type: ignore[no-untyped-def]
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        formatted = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logger.critical("Unhandled exception:\n%s", formatted)
        append_crash_traceback(log_dir, f"Unhandled main-thread {exc_type.__name__}", formatted)
        app = QApplication.instance()
        if app is not None:
            with contextlib.suppress(Exception):
                QMessageBox.critical(
                    None,
                    "MediaVault Unexpected Error",
                    f"{exc_type.__name__}: {exc_value}\n\nDetails were saved to logs/crash.log.",
                )

    def handle_thread_exception(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        formatted = "".join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        )
        tname = getattr(args.thread, "name", "unknown")
        logger.critical("Unhandled thread exception (%s):\n%s", tname, formatted)
        append_crash_traceback(
            log_dir, f"Unhandled thread ({tname}) {args.exc_type.__name__}", formatted
        )

    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception


class AppSessionController:
    """Manages crash-proof ``MainWindow`` lifecycle and clean in-app profile switching."""

    def __init__(
        self,
        app: QApplication,
        profile_manager: ProfileManager | None,
        *,
        secrets: SecretStore | None = None,
        portable_mode: bool = False,
        override_data_dir: Path | None = None,
        override_name: str = "",
    ) -> None:
        self._app = app
        self._pm = profile_manager
        self._secrets = secrets or SecretStore()
        self._portable_mode = portable_mode
        self._override_data_dir = override_data_dir
        self._override_name = override_name.strip()
        self.current_window: MainWindow | None = None
        self.active_profile: ProfileRecord | None = None

    def _build_window(self, data_dir: Path, profile_rec: ProfileRecord | None) -> MainWindow:
        data_dir.mkdir(parents=True, exist_ok=True)
        config = load_config(data_dir)
        configure_logging(config.log_dir)
        enable_crash_handler(config.log_dir)
        _install_excepthook(config.log_dir)

        db = DatabaseManager(config.db_path)
        plugin = MediaDomainPlugin(
            exiftool_override=config.exiftool_path,
            ffprobe_override=config.ffprobe_path,
            ffmpeg_override=config.ffmpeg_path,
            screenshot_threshold=config.screenshot_threshold,
            detect_editing_presets=config.detect_editing_presets,
        )
        win = MainWindow(
            config=config,
            db=db,
            plugin=plugin,
            secrets=self._secrets,
            instance_name=self._override_name or (profile_rec.name if profile_rec else ""),
            portable_mode=self._portable_mode,
            profile_manager=self._pm if self._override_data_dir is None else None,
            active_profile_id=profile_rec.id if profile_rec else "default",
            on_switch_profile=self.switch_profile if self._pm is not None and self._override_data_dir is None else None,
        )
        self.current_window = win
        self.active_profile = profile_rec
        return win

    def start(self, profile_id_or_name: str | None = None) -> MainWindow:
        if self._override_data_dir is not None:
            win = self._build_window(self._override_data_dir, None)
            win.show()
            return win
        assert self._pm is not None
        if profile_id_or_name:
            rec = self._pm.get_profile(profile_id_or_name)
            if rec is None:
                raise ValueError(f"Profile '{profile_id_or_name}' not found.")
            self._pm.set_active_profile(rec.id)
        else:
            rec = self._pm.get_active_profile()
        target_dir = self._pm.resolve_data_dir(rec)
        win = self._build_window(target_dir, rec)
        win.show()
        return win

    def switch_profile(self, target_profile_id: str) -> bool:
        """Swap active ``MainWindow`` cleanly to ``target_profile_id`` with zero leaked threads/caches."""
        if self._pm is None:
            return False
        cur = self.current_window
        if cur is not None and cur._job_running:
            QMessageBox.information(
                cur,
                "Task In Progress",
                "A task is currently running. Please wait for it to finish or cancel it before switching profiles.",
            )
            return False

        target = self._pm.get_profile(target_profile_id)
        if target is None:
            return False
        if cur is not None and self.active_profile is not None and target.id == self.active_profile.id:
            return True

        self._pm.set_active_profile(target.id)
        prev_quit = self._app.quitOnLastWindowClosed()
        self._app.setQuitOnLastWindowClosed(False)
        try:
            if cur is not None:
                cur.teardown()
                cur.close()
                cur.deleteLater()
                self._app.processEvents()
            target_dir = self._pm.resolve_data_dir(target)
            new_win = self._build_window(target_dir, target)
            new_win.show()
            self._app.processEvents()
            return True
        finally:
            self._app.setQuitOnLastWindowClosed(prev_quit)


def main(argv: list[str] | None = None) -> int:
    """Bootstrap configuration, profile registry, logging, SQLite DB, and PySide6 GUI."""
    parser = argparse.ArgumentParser(description="MediaVault local media organizer & deduplicator")
    parser.add_argument(
        "--profile",
        default=None,
        help="Launch a specific named/ID profile from profiles.json (e.g., --profile sister).",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Override base data directory for mediavault.db, settings.json, and logs/.",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Optional instance/profile label displayed in the window title and sidebar.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run headless runtime diagnostics, print JSON summary, and exit.",
    )
    args = parser.parse_args(argv)
    base_dir, portable_mode, instance_name = resolve_instance_context(
        args.data_dir,
        args.name,
        create_dir=bool(args.data_dir),
    )

    if args.self_test:
        if args.data_dir:
            return run_self_test(
                data_dir=base_dir,
                portable_mode=portable_mode,
                instance_name=instance_name,
                active_profile=instance_name or "override",
                profiles_count=1,
            )
        pm_ro = ProfileManager(base_dir, create_if_missing=False)
        selected = pm_ro.get_profile(args.profile) if args.profile else pm_ro.get_active_profile()
        if selected is None:
            selected = pm_ro.get_active_profile()
        eff_dir = pm_ro.resolve_data_dir(selected)
        return run_self_test(
            data_dir=eff_dir,
            portable_mode=portable_mode,
            instance_name=instance_name or selected.name,
            active_profile=selected.id,
            profiles_count=len(pm_ro.list_profiles()),
        )

    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MediaVault.App.1")

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("MediaVault")
    app.setOrganizationName("MediaVault")

    icon_path = get_asset_path("mediavault.ico")
    if not icon_path.is_file():
        icon_path = get_asset_path("mediavault.png")
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))

    if args.data_dir:
        controller = AppSessionController(
            app,
            None,
            portable_mode=False,
            override_data_dir=base_dir,
            override_name=instance_name,
        )
    else:
        pm = ProfileManager(base_dir, create_if_missing=True)
        controller = AppSessionController(
            app,
            pm,
            portable_mode=portable_mode,
            override_name=instance_name if (portable_mode and not args.profile) else "",
        )

    try:
        controller.start(args.profile)
    except ValueError as exc:
        QMessageBox.critical(None, "Profile Not Found", str(exc))
        return 2
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
