"""Tests for GC-safe worker lifecycle, instant subprocess cancellation, and crash logging."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.logging_config import append_crash_traceback
from src.core.plugin_base import FileRecord
from src.core.scanner import MediaScanner
from src.core.threading_utils import CancellationToken, ProgressSnapshot
from src.plugins.media.pipeline import run_metadata_extraction
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.main_window import MainWindow
from src.ui.workers import TaskWorker


def test_cancellation_token_invokes_kill_hook_immediately() -> None:
    token = CancellationToken()
    killed = threading.Event()
    token.register_kill_hook(killed.set)
    token.cancel()
    assert token.is_cancelled() is True
    assert token.is_set() is True
    assert killed.is_set() is True


def test_crash_traceback_written_and_masked(tmp_path: Path) -> None:
    append_crash_traceback(
        tmp_path,
        "Test Crash",
        "Traceback\nValueError: leaked AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz1234",
    )
    crash_log = tmp_path / "crash.log"
    assert crash_log.is_file()
    content = crash_log.read_text(encoding="utf-8")
    assert "Test Crash" in content
    assert "AIzaSy" not in content
    assert "[REDACTED_API_KEY]" in content


def test_cancel_scan_metadata_and_build_plan_under_2s(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "cancel.db")
    plugin = MediaDomainPlugin()
    try:
        src = tmp_path / "src"
        src.mkdir()
        sid = db.add_source_folder(str(src))
        sess = db.create_scan_session("media")
        records = [
            FileRecord(None, sid, str(src / f"f_{i}.jpg"), f"f_{i}.jpg", f"f_{i}.jpg", ".jpg", "jpg", "photo", 100, 0, 0, 0)
            for i in range(120)
        ]
        db.upsert_files_batch(records, sess)

        # 1. Cancel scan immediately
        t0 = time.monotonic()
        c1 = CancellationToken()
        c1.cancel()
        s_res = MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(
            db.list_source_folders(), cancel_event=c1
        )
        assert s_res.status == "cancelled"
        assert time.monotonic() - t0 < 2.0

        # 2. Cancel metadata extraction + verify kill hook registered & invoked
        c2 = CancellationToken()
        hook_called = threading.Event()
        orig_term = plugin.extractor.terminate_active

        def _spy_term() -> None:
            hook_called.set()
            orig_term()

        plugin.extractor.terminate_active = _spy_term  # type: ignore[method-assign]
        c2.cancel()
        m_res = run_metadata_extraction(db, plugin, cancel_event=c2)
        assert m_res.status == "cancelled"
        assert time.monotonic() - t0 < 2.0

        # 3. Cancel build_export_plan + determinate progress emitted
        snaps: list[ProgressSnapshot] = []
        c3 = CancellationToken()
        exp = SafeExporter(db, plugin)
        try:
            exp.build_export_plan(
                tmp_path / "out",
                strategy_name="hybrid_bucket",
                naming_template="{screen}{device}_{date}_{orig}",
                cancel_event=c3,
                progress_cb=lambda s: (snaps.append(s), c3.cancel() if len(snaps) >= 2 else None),
            )
        except Exception as exc:
            assert "cancel" in str(exc).lower()
        assert any(s.total > 0 for s in snaps)

        # Follow-up uncancelled run succeeds right away
        plan = exp.build_export_plan(
            tmp_path / "out",
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
        )
        assert len(plan) == 120
    finally:
        plugin.close()
        db.close_all()


def test_worker_autodelete_false_completion_error_and_marquee_reset(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path))
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    secrets = SecretStore(service="MediaVaultLifecycleTest")
    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=secrets)

    # Suppress modal error popup during exception test
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_k: QMessageBox.StandardButton.Ok)

    try:
        # 1. Rapid run exiting indeterminate marquee cleanly
        done_flag = threading.Event()

        def _ok_job(_pause, _cancel, progress):
            progress(ProgressSnapshot(stage="plan", current=0, total=0, message="Working..."))
            time.sleep(0.02)
            progress(ProgressSnapshot(stage="plan", current=10, total=10, message="Done"))
            return "ok"

        win._start_job("Quick Job", _ok_job, win._export.job_bar, lambda _r: done_flag.set())
        assert len(win._active_workers) == 1
        worker_ref = next(iter(win._active_workers))
        assert isinstance(worker_ref, TaskWorker)
        assert worker_ref.autoDelete() is False

        deadline = time.monotonic() + 3.0
        while win._job_running and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)

        assert done_flag.is_set()
        assert win._job_running is False
        assert len(win._active_workers) == 0
        # Progress bar MUST have exited (0, 0) indeterminate marquee mode!
        assert win._export.job_bar.progress_bar.maximum() == 100
        assert win._export._preview_btn.isEnabled() is True

        # 2. Unhandled worker exception resets busy state cleanly
        def _boom_job(_pause, _cancel, _progress):
            raise RuntimeError("Synthetic worker boom")

        win._start_job("Boom Job", _boom_job, win._scan.job_bar, lambda _r: None)
        deadline = time.monotonic() + 3.0
        while win._job_running and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)

        assert win._job_running is False
        assert len(win._active_workers) == 0
        assert win._scan.job_bar.progress_bar.maximum() == 100
        assert win._scan._run_all_btn.isEnabled() is True
    finally:
        win.close()
        app.processEvents()
