"""Main MediaVault PySide6 window with sidebar navigation and background job manager."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QThreadPool, QTimer
from PySide6.QtGui import QCloseEvent, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.logging_config import get_logger
from src.core.paths import get_asset_path
from src.core.profiles import ProfileManager
from src.core.threading_utils import CancellationToken, PauseController, ProgressSnapshot
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.theme import build_stylesheet, resolve_theme_mode
from src.ui.views.ai_view import AiEnrichView
from src.ui.views.catalog_view import CatalogView
from src.ui.views.dashboard_view import DashboardView
from src.ui.views.devices_view import DevicesView
from src.ui.views.duplicates_view import DuplicatesView
from src.ui.views.export_view import ExportView
from src.ui.views.logs_view import LogsView
from src.ui.views.scan_view import ScanView
from src.ui.views.settings_view import SettingsView
from src.ui.widgets.common import JobControlBar
from src.ui.widgets.profile_dialog import ManageProfilesDialog
from src.ui.workers import QtLogBridge, TaskWorker

logger = get_logger(__name__)

_NAV_ITEMS = (
    "Dashboard",
    "Scan & Sources",
    "Library Catalog",
    "Devices",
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
        *,
        instance_name: str = "",
        portable_mode: bool = False,
        profile_manager: ProfileManager | None = None,
        active_profile_id: str = "default",
        on_switch_profile: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._config = config
        self._db = db
        self._plugin = plugin
        self._secrets = secrets
        self._profile_manager = profile_manager
        self._active_profile_id = active_profile_id
        self._on_switch_profile = on_switch_profile
        self._portable_mode = bool(portable_mode)
        self._torn_down = False
        if profile_manager is not None and not instance_name.strip():
            rec = profile_manager.get_profile(active_profile_id)
            self._instance_name = rec.name if rec is not None else "Default (My Media)"
        else:
            self._instance_name = instance_name.strip()

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(2, self._config.worker_threads))
        self._query_pool = QThreadPool(self)
        self._query_pool.setMaxThreadCount(4)
        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(2)

        self._active_workers: set[TaskWorker] = set()
        self._active_cancel: CancellationToken | None = None
        self._active_pause: PauseController | None = None
        self._active_bar: JobControlBar | None = None
        self._active_job_title: str = ""
        self._active_job_on_done: Callable[[object], None] | None = None
        self._active_job_worker: TaskWorker | None = None
        self._job_running = False
        self._job_cancelled = False
        self._job_failed = False
        self._closing = False

        if self._instance_name:
            self.setWindowTitle(
                f"MediaVault [{self._instance_name}] — Local Media Organizer & Deduplicator"
            )
        elif self._portable_mode:
            self.setWindowTitle("MediaVault [Portable] — Local Media Organizer & Deduplicator")
        else:
            self.setWindowTitle("MediaVault — Local Media Organizer & Deduplicator")
        icon_path = get_asset_path("mediavault.ico")
        if not icon_path.is_file():
            icon_path = get_asset_path("mediavault.png")
        if icon_path.is_file():
            self.setWindowIcon(QIcon(str(icon_path)))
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

        brand_row = QHBoxLayout()
        brand_row.setSpacing(8)
        png_path = get_asset_path("mediavault.png")
        if png_path.is_file():
            logo_lbl = QLabel()
            logo_pix = QPixmap(str(png_path)).scaled(
                28,
                28,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            logo_lbl.setPixmap(logo_pix)
            logo_lbl.setFixedSize(28, 28)
            brand_row.addWidget(logo_lbl)
        brand = QLabel("MediaVault")
        brand.setObjectName("brandTitle")
        brand_row.addWidget(brand, 1)
        brand_sub = QLabel("Local Media Organizer v0.1")
        brand_sub.setObjectName("brandSubtitle")
        sb.addLayout(brand_row)
        sb.addWidget(brand_sub)
        self._profile_box: QFrame | None = None
        self._profile_combo: QComboBox | None = None
        self._profile_badge: QLabel | None = None
        if self._profile_manager is not None:
            active_rec = self._profile_manager.get_profile(self._active_profile_id)
            is_non_default = bool(active_rec and not active_rec.is_default)
            pbox = QFrame()
            pbox.setObjectName("profileBoxActive" if is_non_default else "profileBox")
            pl = QVBoxLayout(pbox)
            pl.setContentsMargins(8, 6, 8, 8)
            pl.setSpacing(5)
            pl_lbl = QLabel("ACTIVE LIBRARY")
            pl_lbl.setObjectName("profileLabel")
            pl_lbl.setToolTip(
                "Each library profile has its own completely separate database, sources, settings, and export history."
            )
            pl.addWidget(pl_lbl)

            prow = QHBoxLayout()
            prow.setSpacing(4)
            pcombo = QComboBox()
            pcombo.setObjectName("profileCombo")
            pcombo.setToolTip(
                "Switch between isolated MediaVault libraries. Your Gemini API key stays shared across all profiles."
            )
            pcombo.currentIndexChanged.connect(self._on_profile_combo_changed)
            manage_btn = QPushButton("Manage...")
            manage_btn.setObjectName("profileManageBtn")
            manage_btn.setToolTip(
                "Create, rename, switch, or safely delete isolated MediaVault library profiles."
            )
            manage_btn.clicked.connect(self._open_manage_profiles)
            prow.addWidget(pcombo, 1)
            prow.addWidget(manage_btn)
            pl.addLayout(prow)
            sb.addWidget(pbox)
            self._profile_box = pbox
            self._profile_combo = pcombo
            self._reload_profile_combo()
        elif self._instance_name or self._portable_mode:
            badge_text = (
                f"Profile: {self._instance_name}" if self._instance_name else "Portable Mode"
            )
            self._profile_badge = QLabel(badge_text)
            self._profile_badge.setObjectName("badgeOk")
            self._profile_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._profile_badge.setToolTip(f"Isolated data folder: {self._config.data_dir}")
            sb.addWidget(self._profile_badge)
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
        self._dashboard = DashboardView(
            self._db,
            self._plugin,
            self._secrets,
            self._navigate,
            query_pool=self._query_pool,
        )
        self._scan = ScanView(
            self._db,
            self._config,
            self._plugin,
            self._start_job,
            self._toggle_pause,
            self._cancel_job,
            self._refresh_all,
            on_open_reset=lambda: self._navigate(8),
        )
        self._catalog = CatalogView(
            self._db,
            self._thumb_pool,
            config=self._config,
            plugin=self._plugin,
            secrets=self._secrets,
            query_pool=self._query_pool,
            start_job=self._start_job,
            pause_job=self._toggle_pause,
            cancel_job=self._cancel_job,
            on_data_changed=self._refresh_all,
        )
        self._devices = DevicesView(
            self._db,
            self._config,
            self._secrets,
            self._start_job,
            self._toggle_pause,
            self._cancel_job,
            self._refresh_all,
            plugin=self._plugin,
            on_open_export=lambda: self._navigate(6),
            on_inspect_device=self._inspect_device,
            query_pool=self._query_pool,
        )
        self._duplicates = DuplicatesView(
            self._db,
            self._config,
            self._start_job,
            self._toggle_pause,
            self._cancel_job,
            self._refresh_all,
            query_pool=self._query_pool,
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
            query_pool=self._query_pool,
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
        self._logs = LogsView(self._db, self._config, query_pool=self._query_pool)
        self._settings = SettingsView(
            self._config,
            self._plugin,
            self._secrets,
            self.apply_theme,
            self._refresh_all,
            db=self._db,
            is_job_running=lambda: self._job_running,
            on_data_reset=self._on_data_reset,
            profile_name=self._instance_name or "Default (My Media)",
            on_manage_profiles=self._open_manage_profiles if self._profile_manager is not None else None,
        )

        for view in (
            self._dashboard,
            self._scan,
            self._catalog,
            self._devices,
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
        if getattr(self._db, "last_migration_elapsed_sec", 0.0) > 0.05:
            self.statusBar().showMessage(
                f"Ready — upgraded catalog database to v8 in {self._db.last_migration_elapsed_sec:.2f}s."
            )
        else:
            self.statusBar().showMessage("Ready — source folders are strictly read-only.")
        logger.info("MediaVault GUI initialized (DB: %s)", self._config.db_path)

    def _reload_profile_combo(self) -> None:
        if self._profile_manager is None or self._profile_combo is None:
            return
        self._profile_combo.blockSignals(True)
        self._profile_combo.clear()
        sel_idx = 0
        for idx, rec in enumerate(self._profile_manager.list_profiles()):
            self._profile_combo.addItem(rec.name, rec.id)
            if rec.id == self._active_profile_id:
                sel_idx = idx
        if self._profile_combo.count() > 0:
            self._profile_combo.setCurrentIndex(sel_idx)
        self._profile_combo.blockSignals(False)

    def _refresh_profile_title(self) -> None:
        if self._profile_manager is not None:
            rec = self._profile_manager.get_profile(self._active_profile_id)
            if rec is not None:
                self._instance_name = rec.name
                self._settings.set_profile_name(rec.name)
        if self._instance_name:
            self.setWindowTitle(
                f"MediaVault [{self._instance_name}] — Local Media Organizer & Deduplicator"
            )
        elif self._portable_mode:
            self.setWindowTitle("MediaVault [Portable] — Local Media Organizer & Deduplicator")
        else:
            self.setWindowTitle("MediaVault — Local Media Organizer & Deduplicator")

    def _request_profile_switch(self, target_profile_id: str) -> None:
        if not target_profile_id or target_profile_id == self._active_profile_id:
            return
        if self._job_running:
            self._reload_profile_combo()
            QMessageBox.information(
                self,
                "Task In Progress",
                "A task is currently running. Please wait for it to finish or cancel it before switching profiles.",
            )
            return
        if self._on_switch_profile is not None:
            QTimer.singleShot(0, lambda pid=target_profile_id: self._on_switch_profile(pid))

    def _on_profile_combo_changed(self, _index: int) -> None:
        if self._profile_combo is None:
            return
        target_id = str(self._profile_combo.currentData() or "")
        if target_id and target_id != self._active_profile_id:
            self._request_profile_switch(target_id)

    def _open_manage_profiles(self) -> None:
        if self._profile_manager is None:
            return
        dlg = ManageProfilesDialog(
            self._profile_manager,
            self._active_profile_id,
            is_job_running=lambda: self._job_running,
            parent=self,
        )
        dlg.exec()
        self._reload_profile_combo()
        self._refresh_profile_title()
        if dlg.switch_target_id and dlg.switch_target_id != self._active_profile_id:
            self._request_profile_switch(dlg.switch_target_id)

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
            self._devices.refresh()
        elif index == 4:
            self._duplicates.refresh()
        elif index == 5:
            self._ai.refresh()
        elif index == 7:
            self._logs.refresh()
        elif index == 8:
            self._settings.refresh()

    def _on_data_reset(self, _factory: bool) -> None:
        self._export.clear_plan()
        self._catalog._preview.clear_cache()
        self._catalog._preview.show_record(None)
        self._refresh_all()

    def _inspect_device(self, device_name: str) -> None:
        self._navigate(2)
        self._catalog.filter_by_device(device_name)

    def _refresh_all(self) -> None:
        self._dashboard.refresh()
        self._scan.refresh()
        self._catalog.refresh_devices()
        self._catalog.refresh()
        self._devices.refresh()
        self._duplicates.refresh()
        self._ai.refresh()
        self._export.refresh_targets()
        self._logs.refresh()

    def _set_views_busy(self, busy: bool) -> None:
        self._job_running = busy
        self._scan.set_busy(busy)
        self._catalog.set_busy(busy)
        self._devices.set_busy(busy)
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
        self._job_failed = False
        self._set_views_busy(True)
        bar.set_running(True, paused=False)
        bar.update_progress(0, 100, f"Starting {title}...")
        self.statusBar().showMessage(f"Running: {title}...")
        logger.info("Started background job: %s", title)

        worker = TaskWorker(fn, pause, cancel)
        # Retain strong reference until main-thread queued finished slot completes (prevents Qt GC crash).
        self._active_workers.add(worker)
        self._active_job_title = title
        self._active_job_on_done = on_done
        self._active_job_worker = worker
        worker.signals.progress.connect(self._on_job_progress, Qt.ConnectionType.QueuedConnection)
        worker.signals.cancelled.connect(self._on_job_cancelled_slot, Qt.ConnectionType.QueuedConnection)
        worker.signals.result.connect(self._on_job_result_slot, Qt.ConnectionType.QueuedConnection)
        worker.signals.error.connect(self._on_job_error_slot, Qt.ConnectionType.QueuedConnection)
        worker.signals.finished.connect(self._on_job_finished_slot, Qt.ConnectionType.QueuedConnection)
        self._pool.start(worker)

    def _on_job_cancelled_slot(self) -> None:
        self._on_job_cancelled(self._active_job_title)

    def _on_job_result_slot(self, result: object) -> None:
        if self._active_job_on_done is not None:
            self._on_job_result(self._active_job_title, result, self._active_job_on_done)

    def _on_job_error_slot(self, err: str) -> None:
        self._on_job_error(self._active_job_title, err)

    def _on_job_finished_slot(self) -> None:
        self._on_job_finished(self._active_job_title, self._active_job_worker)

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
        self._job_failed = True
        logger.error("Job '%s' failed: %s", title, err)
        if self._active_bar is not None:
            self._active_bar.reset_idle(f"{title} failed")
        QMessageBox.critical(self, f"{title} Failed", f"An error occurred:\n{err}")

    def _on_job_finished(self, title: str, worker: TaskWorker | None = None) -> None:
        if worker is not None:
            self._active_workers.discard(worker)
        bar = self._active_bar
        was_cancelled = self._job_cancelled
        was_failed = self._job_failed
        self._active_pause = None
        self._active_cancel = None
        self._active_bar = None
        self._job_cancelled = False
        self._job_failed = False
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
            elif was_failed:
                bar.progress_bar.setValue(0)
                bar.status_label.setText(f"{title} failed")
            else:
                bar.progress_bar.setValue(100)
                cur_txt = bar.status_label.text().strip()
                if not cur_txt or cur_txt.startswith(("Starting", "Running", "Cancelling")):
                    bar.status_label.setText(f"{title} complete")
        self.statusBar().showMessage(
            f"Cancelled: {title}"
            if was_cancelled
            else (f"Failed: {title}" if was_failed else f"Finished: {title}")
        )

    def teardown(self) -> None:
        """Idempotently cancel/drain all worker pools, close ExifTool, logs, and SQLite."""
        if self._torn_down:
            return
        self._torn_down = True
        self._closing = True
        if self._active_cancel is not None:
            self._active_cancel.cancel()
            if self._active_pause is not None:
                self._active_pause.resume()
        for view in (
            self._dashboard,
            self._catalog,
            self._devices,
            self._duplicates,
            self._ai,
            self._logs,
        ):
            view._refresh_req_id += 1
        self._pool.clear()
        self._query_pool.clear()
        self._thumb_pool.clear()
        self._pool.waitForDone(5000)
        self._query_pool.waitForDone(5000)
        self._thumb_pool.waitForDone(3000)
        for view in (
            self._dashboard,
            self._catalog,
            self._devices,
            self._duplicates,
            self._ai,
            self._logs,
        ):
            view._active_loaders.clear()
        self._catalog._preview._active_thumb_workers.clear()
        self._catalog._preview.clear_cache()
        self._active_workers.clear()
        logging.getLogger("mediavault").removeHandler(self._log_bridge.handler)
        self._plugin.close()
        self._db.close_all()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self.teardown()
        event.accept()
