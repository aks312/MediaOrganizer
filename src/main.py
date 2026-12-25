"""MediaVault desktop application entry point (supports ``--self-test`` diagnostics)."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import sys
import tempfile
import threading
import traceback
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from src.core.config import SecretStore, load_config
from src.core.database import DatabaseManager
from src.core.logging_config import (
    append_crash_traceback,
    configure_logging,
    enable_crash_handler,
    get_logger,
)
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.main_window import MainWindow
from src.ui.theme import build_stylesheet


def run_self_test() -> int:
    """Verify frozen/dev runtime health, imports, SQLite migrations, tools, and QSS themes.

    Prints a JSON diagnostic payload to stdout and returns 0 when healthy.
    """
    required_imports = [
        "PySide6",
        "blake3",
        "PIL",
        "pillow_heif",
        "imagehash",
        "piexif",
        "keyring",
        "google.genai",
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
                db_ok = schema_version >= 5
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

    healthy = all(import_status.values()) and db_ok and themes_ok
    payload = {
        "status": "ok" if healthy else "error",
        "frozen": bool(getattr(sys, "frozen", False)),
        "python": sys.version.split()[0],
        "imports": import_status,
        "sqlite_wal_migrations_ok": db_ok,
        "schema_version": schema_version,
        "themes_ok": themes_ok,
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


def main(argv: list[str] | None = None) -> int:
    """Bootstrap configuration, logging, SQLite DB, media plugin, and PySide6 GUI."""
    parser = argparse.ArgumentParser(description="MediaVault local media organizer & deduplicator")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run headless runtime diagnostics, print JSON summary, and exit.",
    )
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()

    config = load_config()
    configure_logging(config.log_dir)
    enable_crash_handler(config.log_dir)
    _install_excepthook(config.log_dir)

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("MediaVault")
    app.setOrganizationName("MediaVault")

    db = DatabaseManager(config.db_path)
    plugin = MediaDomainPlugin(
        exiftool_override=config.exiftool_path,
        ffprobe_override=config.ffprobe_path,
        ffmpeg_override=config.ffmpeg_path,
        screenshot_threshold=config.screenshot_threshold,
    )
    secrets = SecretStore()

    window = MainWindow(config=config, db=db, plugin=plugin, secrets=secrets)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
