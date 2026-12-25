"""Main MediaVault PySide6 window with sidebar navigation and background job manager."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.logging_config import get_logger
from src.core.threading_utils import CancellationToken, PauseController, ProgressSnapshot
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.theme import build_stylesheet, resolve_theme_mode
from src.ui.views.ai_view import AiEnrichView
from src.ui.views.catalog_view import CatalogView
from src.ui.views.dashboard_view import DashboardView
from src.ui.views.duplicates_view import DuplicatesView
from src.ui.views.export_view import ExportView
from src.ui.views.logs_view import LogsView
from src.ui.views.scan_view import ScanView
from src.ui.views.settings_view import SettingsView
from src.ui.widgets.common import JobControlBar
from src.ui.workers import QtLogBridge, TaskWorker

logger = get_logger(__name__)

_NAV_ITEMS = (
    "Dashboard",
    "Scan & Sources",
    "Library Catalog",
    "Duplicates",
    "AI Enrich",
    "Preview & Export",
    "Logs & History",
    "Settings",
)


class MainWindow(QMainWindow):
    """Single-window sidebar shell coordinating core engine, media plugin, and workers."""

    def __init__(
        self,
        config: AppConfig,
        db: DatabaseManager,
        plugin: MediaDomainPlugin,
        secrets: SecretStore,
    ) -> None:
        super().__init__()
        self._config = config
        self._db = db
        self._plugin = plugin
        self._secrets = secrets

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(2, self._config.worker_threads))
        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(2)

        self._active_workers: set[TaskWorker] = set()
        self._active_cancel: CancellationToken | None = None
        self._active_pause: PauseController | None = None
        self._active_bar: JobControlBar | None = None
        self._job_running = False
        self._job_cancelled = False
        self._closing = False

        self.setWindowTitle("MediaVault — Local Media Organizer & Deduplicator")
        self.resize(1340, 840)
        self.setMinimumSize(1024, 680)

        root = QWidget()
        root.setObjectName("rootContent")
        self.setCentralWidget(root)
        main_layout = QHBoxLayout(root)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Sidebar
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(220)
        sb = QVBoxLayout(sidebar)
        sb.setContentsMargins(14, 20, 14, 16)
        sb.setSpacing(10)

        brand = QLabel("MediaVault")
        brand.setObjectName("brandTitle")
        brand_sub = QLabel("Local Media Organizer v0.1")
        brand_sub.setObjectName("brandSubtitle")
        sb.addWidget(brand)
        sb.addWidget(brand_sub)
        sb.addSpacing(8)

        self._nav = QListWidget()
        self._nav.setObjectName("navList")
        self._nav.addItems(_NAV_ITEMS)
        self._nav.setCurrentRow(0)
        self._nav.currentRowChanged.connect(self._on_nav_changed)
        sb.addWidget(self._nav, 1)

        ro_box = QFrame()
        ro_box.setObjectName("readOnlyBadge")
        ro_l = QVBoxLayout(ro_box)
        ro_l.setContentsMargins(10, 8, 10, 8)
        ro_txt = QLabel("READ-ONLY SOURCES\nOriginals are never altered")
        ro_txt.setObjectName("readOnlyText")
        ro_txt.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ro_l.addWidget(ro_txt)
        sb.addWidget(ro_box)

        # Stacked views
        self._stack = QStackedWidget()
        self._dashboard = DashboardView(self._db, self._plugin, self._secrets, self._navigate)
        self._scan = ScanView(
            self._db,
            self._config,
            self._plugin,
            self._start_job,
            self._toggle_pause,
            self._cancel_job,
            self._refresh_all,
            on_open_reset=lambda: self._navigate(7),
        )
        self._catalog = CatalogView(
            self._db,
            self._thumb_pool,
            config=self._config,
            plugin=self._plugin,
            on_data_changed=self._refresh_all,
        )
        self._duplicates = DuplicatesView(
            self._db,
            self._config,
            self._start_job,
            self._toggle_pause,
            self._cancel_job,
            self._refresh_all,
        )
        self._ai = AiEnrichView(
            self._db,
            self._config,
            self._secrets,
            self._start_job,
            self._toggle_pause,
            self._cancel_job,
            self._refresh_all,
            plugin=self._plugin,
        )
        self._export = ExportView(
            self._db,
            self._config,
            self._plugin,
            self._start_job,
            self._toggle_pause,
            self._cancel_job,
            self._refresh_all,
        )
        self._logs = LogsView(self._db, self._config)
        self._settings = SettingsView(
            self._config,
            self._plugin,
            self._secrets,
            self.apply_theme,
            self._refresh_all,
            db=self._db,
            is_job_running=lambda: self._job_running,
            on_data_reset=self._on_data_reset,
        )

        for view in (
            self._dashboard,
            self._scan,
            self._catalog,
            self._duplicates,
            self._ai,
            self._export,
            self._logs,
            self._settings,
        ):
            self._stack.addWidget(view)

        main_layout.addWidget(sidebar)
        main_layout.addWidget(self._stack, 1)

        # Bridge Python logs into the LogsView live console
        self._log_bridge = QtLogBridge(self)
        self._log_bridge.log_emitted.connect(self._logs.append_log)
        logging.getLogger("mediavault").addHandler(self._log_bridge.handler)

        self.apply_theme(self._config.theme)
        self.statusBar().showMessage("Ready — source folders are strictly read-only.")
        logger.info("MediaVault GUI initialized (DB: %s)", self._config.db_path)

    def apply_theme(self, setting: str) -> None:
        mode = resolve_theme_mode(setting)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_stylesheet(mode))

    def _navigate(self, index: int) -> None:
        self._nav.setCurrentRow(index)

    def _on_nav_changed(self, index: int) -> None:
        self._stack.setCurrentIndex(index)
        if index == 0:
            self._dashboard.refresh()
        elif index == 2:
            self._catalog.refresh_devices()
            self._catalog.refresh()
        elif index == 3:
            self._duplicates.refresh()
        elif index == 4:
            self._ai.refresh()
        elif index == 6:
            self._logs.refresh()
        elif index == 7:
            self._settings.refresh()

    def _on_data_reset(self, _factory: bool) -> None:
        self._export.clear_plan()
        self._catalog._preview.clear_cache()
        self._catalog._preview.show_record(None)
        self._refresh_all()

    def _refresh_all(self) -> None:
        self._dashboard.refresh()
        self._scan.refresh()
        self._catalog.refresh_devices()
        self._catalog.refresh()
        self._duplicates.refresh()
        self._ai.refresh()
        self._logs.refresh()

    def _set_views_busy(self, busy: bool) -> None:
        self._job_running = busy
        self._scan.set_busy(busy)
        self._duplicates.set_busy(busy)
        self._ai.set_busy(busy)
        self._export.set_busy(busy)

    def _start_job(
        self,
        title: str,
        fn: Callable[[PauseController, CancellationToken, Callable[[ProgressSnapshot], None]], Any],
        bar: JobControlBar,
        on_done: Callable[[object], None],
    ) -> None:
        if self._job_running:
            QMessageBox.information(
                self,
                "Job In Progress",
                "Another background task is currently running. Wait for it to finish or cancel it first.",
            )
            return

        pause = PauseController()
        cancel = CancellationToken()
        self._active_pause = pause
        self._active_cancel = cancel
        self._active_bar = bar
        self._job_cancelled = False
        self._set_views_busy(True)
        bar.set_running(True, paused=False)
        bar.update_progress(0, 100, f"Starting {title}...")
        self.statusBar().showMessage(f"Running: {title}...")
        logger.info("Started background job: %s", title)

        worker = TaskWorker(fn, pause, cancel)
        # Retain strong reference until main-thread finished slot completes (prevents Qt GC crash).
        self._active_workers.add(worker)
        worker.signals.progress.connect(self._on_job_progress)
        worker.signals.cancelled.connect(lambda: self._on_job_cancelled(title))
        worker.signals.result.connect(lambda res: self._on_job_result(title, res, on_done))
        worker.signals.error.connect(lambda err: self._on_job_error(title, err))
        worker.signals.finished.connect(lambda w=worker: self._on_job_finished(title, w))
        self._pool.start(worker)

    def _toggle_pause(self) -> None:
        if self._active_pause is None or self._active_bar is None:
            return
        paused = self._active_pause.toggle()
        self._active_bar.set_running(True, paused=paused)
        self.statusBar().showMessage("Paused." if paused else "Resumed.")

    def _cancel_job(self) -> None:
        if self._active_cancel is not None:
            self._job_cancelled = True
            self._active_cancel.cancel()
            if self._active_pause is not None:
                self._active_pause.resume()
            if self._active_bar is not None:
                self._active_bar.status_label.setText("Cancelling...")
            self.statusBar().showMessage("Cancelling current job...")

    def _on_job_cancelled(self, title: str) -> None:
        self._job_cancelled = True
        logger.info("Background job cancelled: %s", title)
        if not self._closing and self._active_bar is not None:
            self._active_bar.reset_idle(f"{title} cancelled")

    def _on_job_progress(self, snap: object) -> None:
        if self._closing:
            return
        if isinstance(snap, ProgressSnapshot) and self._active_bar is not None:
            self._active_bar.update_progress(snap.current, snap.total, snap.message)

    def _on_job_result(self, title: str, result: object, on_done: Callable[[object], None]) -> None:
        if self._closing:
            return
        logger.info("Completed background job: %s", title)
        try:
            on_done(result)
        except Exception as exc:
            logger.exception("Error updating UI after %s: %s", title, exc)

    def _on_job_error(self, title: str, err: str) -> None:
        if self._closing:
            return
        logger.error("Job '%s' failed: %s", title, err)
        if self._active_bar is not None:
            self._active_bar.reset_idle(f"{title} failed")
        QMessageBox.critical(self, f"{title} Failed", f"An error occurred:\n{err}")

    def _on_job_finished(self, title: str, worker: TaskWorker | None = None) -> None:
        if worker is not None:
            self._active_workers.discard(worker)
        bar = self._active_bar
        was_cancelled = self._job_cancelled
        self._active_pause = None
        self._active_cancel = None
        self._active_bar = None
        self._job_cancelled = False
        if self._closing:
            return
        self._set_views_busy(False)
        if bar is not None:
            # Always exit indeterminate marquee mode (0, 0) cleanly!
            bar.progress_bar.setRange(0, 100)
            bar.set_running(False)
            if was_cancelled:
                bar.progress_bar.setValue(0)
                bar.status_label.setText(f"{title} cancelled")
            elif bar.progress_bar.value() >= 100:
                bar.status_label.setText(f"{title} complete")
        self.statusBar().showMessage(
            f"Cancelled: {title}" if was_cancelled else f"Finished: {title}"
        )

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self._closing = True
        if self._active_cancel is not None:
            self._active_cancel.cancel()
            if self._active_pause is not None:
                self._active_pause.resume()
        self._pool.clear()
        self._thumb_pool.clear()
        self._pool.waitForDone(5000)
        self._thumb_pool.waitForDone(2000)
        self._active_workers.clear()
        logging.getLogger("mediavault").removeHandler(self._log_bridge.handler)
        self._plugin.close()
        self._db.close_all()
        event.accept()
