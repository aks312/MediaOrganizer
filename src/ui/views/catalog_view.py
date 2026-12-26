"""Paginated, filterable Library Catalog view with bulk actions, targeted re-check & overrides."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, QThreadPool, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.plugin_base import DomainPlugin
from src.plugins.media.ai_enricher import GeminiEnricher
from src.plugins.media.junk_filter import recheck_classification_rules_db_only
from src.plugins.media.pipeline import run_metadata_extraction
from src.ui.models import CatalogTableModel
from src.ui.widgets.common import JobControlBar, PreviewPane
from src.ui.widgets.recheck_dialog import RecheckCategoryDialog
from src.ui.workers import AsyncQueryLoader

DEFAULT_PAGE_SIZE = 250


class CatalogView(QWidget):
    """Filterable, paginated catalog browser with bulk actions, targeted re-check & inspector."""

    def __init__(
        self,
        db: DatabaseManager,
        thread_pool: QThreadPool,
        *,
        config: AppConfig | None = None,
        plugin: DomainPlugin | None = None,
        secrets: SecretStore | None = None,
        query_pool: QThreadPool | None = None,
        start_job: Callable[..., None] | None = None,
        pause_job: Callable[[], None] | None = None,
        cancel_job: Callable[[], None] | None = None,
        on_data_changed: Callable[[], None] | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._plugin = plugin
        self._secrets = secrets
        self._query_pool = query_pool or QThreadPool(self)
        self._start_job = start_job
        self._on_data_changed = on_data_changed
        self._page_size = max(10, page_size)
        self._page_index = 0
        self._total_count = 0
        self._busy = False
        self._refresh_req_id = 0
        self._last_applied_req_id = 0
        self._active_loaders: set[AsyncQueryLoader] = set()
        self._devices_dirty = True

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._reset_and_refresh)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(10)

        header = QHBoxLayout()
        tbox = QVBoxLayout()
        title = QLabel("Library Catalog")
        title.setObjectName("pageTitle")
        self._count_lbl = QLabel("0 items")
        self._count_lbl.setObjectName("pageSubtitle")
        tbox.addWidget(title)
        tbox.addWidget(self._count_lbl)
        header.addLayout(tbox, 1)

        self._refresh_lbl = QLabel("")
        self._refresh_lbl.setObjectName("pageSubtitle")
        header.addWidget(self._refresh_lbl)

        self._recheck_rules_btn = QPushButton("Re-check Junk && Screenshot Rules (Instant)")
        self._recheck_rules_btn.setToolTip(
            "Re-evaluate hardened junk, screenshot, and device-name rules using data already in SQLite (zero disk reads)."
        )
        self._recheck_rules_btn.clicked.connect(self._recheck_rules_instant)
        header.addWidget(self._recheck_rules_btn)

        self._recheck_cat_btn = QPushButton("Re-check Category...")
        self._recheck_cat_btn.setToolTip(
            "Re-scan metadata or run AI strictly on one slice (Junk, Screenshots, Unknown Device, Missing Date, or low-confidence)."
        )
        self._recheck_cat_btn.clicked.connect(self._open_recheck_category)
        header.addWidget(self._recheck_cat_btn)

        csv_btn = QPushButton("Export CSV Report")
        csv_btn.setToolTip("Save the catalog (including resolved offline locations) to a spreadsheet CSV file.")
        csv_btn.clicked.connect(self._export_csv)
        header.addWidget(csv_btn)
        layout.addLayout(header)

        # Filters bar
        filt = QHBoxLayout()
        filt.setSpacing(8)
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search filename, path, device, city/state/country, or AI tag...")
        self._search.textChanged.connect(lambda _t: self._search_timer.start())
        filt.addWidget(self._search, 2)

        self._cat_combo = QComboBox()
        self._cat_combo.addItems(["All", "photo", "video", "raw"])
        self._cat_combo.setToolTip("Filter catalog rows by media type.")
        self._cat_combo.currentTextChanged.connect(self._reset_and_refresh)
        filt.addWidget(self._cat_combo)

        self._dev_combo = QComboBox()
        self._dev_combo.addItem("All Devices")
        self._dev_combo.setToolTip("Filter catalog rows by camera or phone name.")
        self._dev_combo.currentTextChanged.connect(self._reset_and_refresh)
        filt.addWidget(self._dev_combo)

        self._junk_combo = QComboBox()
        self._junk_combo.addItem("Hide junk (default)", "hide")
        self._junk_combo.addItem("Junk only", "only")
        self._junk_combo.addItem("Presets & Assets only", "presets")
        self._junk_combo.addItem("All including junk", "all")
        self._junk_combo.setToolTip("Choose whether to hide junk, inspect junk or presets/editing assets, or show everything.")
        self._junk_combo.currentIndexChanged.connect(self._reset_and_refresh)
        filt.addWidget(self._junk_combo)

        self._dest_combo = QComboBox()
        self._dest_combo.addItem("All Destinations", "all")
        self._dest_combo.addItem("Default Destination", "default")
        self._dest_combo.setToolTip("Filter catalog rows by assigned export destination (Default or custom per-source folder).")
        self._dest_combo.currentIndexChanged.connect(self._reset_and_refresh)
        filt.addWidget(self._dest_combo)

        self._shot_chk = QCheckBox("Screenshots only")
        self._shot_chk.setToolTip("Show only files detected or manually marked as screenshots.")
        self._shot_chk.toggled.connect(self._reset_and_refresh)
        filt.addWidget(self._shot_chk)

        self._dup_chk = QCheckBox("Duplicates only")
        self._dup_chk.setToolTip("Show only items that belong to a duplicate group.")
        self._dup_chk.toggled.connect(self._reset_and_refresh)
        filt.addWidget(self._dup_chk)

        self._show_copies_chk = QCheckBox("Show duplicate copies")
        self._show_copies_chk.setChecked(False)
        self._show_copies_chk.setToolTip("Show every source occurrence instead of collapsing exact duplicates onto one row.")
        self._show_copies_chk.toggled.connect(self._reset_and_refresh)
        filt.addWidget(self._show_copies_chk)
        layout.addLayout(filt)

        # Contextual bulk action toolbar (visible when 1+ rows are selected)
        self._bulk_bar = QFrame()
        self._bulk_bar.setObjectName("card")
        bl = QHBoxLayout(self._bulk_bar)
        bl.setContentsMargins(10, 6, 10, 6)
        bl.setSpacing(8)
        self._bulk_lbl = QLabel("0 selected")
        self._bulk_lbl.setObjectName("sectionTitle")
        bl.addWidget(self._bulk_lbl)

        self._bulk_not_junk_btn = QPushButton("Not Junk")
        self._bulk_not_junk_btn.setToolTip("Clear junk status on all selected files and update planned export paths.")
        self._bulk_not_junk_btn.clicked.connect(lambda: self._apply_bulk(is_junk=False))
        bl.addWidget(self._bulk_not_junk_btn)

        self._bulk_mark_shot_btn = QPushButton("Mark Screenshot")
        self._bulk_mark_shot_btn.setToolTip("Mark all selected files as screenshots and update planned export paths.")
        self._bulk_mark_shot_btn.clicked.connect(lambda: self._apply_bulk(is_screenshot=True))
        bl.addWidget(self._bulk_mark_shot_btn)

        self._bulk_not_shot_btn = QPushButton("Not Screenshot")
        self._bulk_not_shot_btn.setToolTip("Unmark screenshot status on all selected files and update planned export paths.")
        self._bulk_not_shot_btn.clicked.connect(lambda: self._apply_bulk(is_screenshot=False))
        bl.addWidget(self._bulk_not_shot_btn)

        self._bulk_rescan_btn = QPushButton("Re-scan Metadata (Selected)")
        self._bulk_rescan_btn.setToolTip("Re-read EXIF/GPS/video metadata from disk strictly for the selected files.")
        self._bulk_rescan_btn.clicked.connect(self._bulk_rescan_metadata)
        bl.addWidget(self._bulk_rescan_btn)

        self._bulk_ai_btn = QPushButton("Re-check with AI (Selected)")
        self._bulk_ai_btn.setToolTip(
            "Force metadata-only Gemini AI enrichment strictly for the selected files (no photos/videos leave your PC)."
        )
        self._bulk_ai_btn.clicked.connect(self._bulk_recheck_ai)
        bl.addWidget(self._bulk_ai_btn)
        bl.addStretch(1)
        self._bulk_bar.setVisible(False)
        layout.addWidget(self._bulk_bar)

        self.job_bar = JobControlBar()
        if pause_job is not None:
            self.job_bar.pause_clicked.connect(pause_job)
        if cancel_job is not None:
            self.job_bar.cancel_clicked.connect(cancel_job)
        self.job_bar.setVisible(start_job is not None)
        layout.addWidget(self.job_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._model = CatalogTableModel()
        self._table = QTableView()
        self._table.setModel(self._model)
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.setColumnWidth(0, 220)
        self._table.setColumnWidth(3, 120)
        self._table.setColumnWidth(5, 150)
        self._table.selectionModel().currentRowChanged.connect(self._on_row_selected)
        self._table.selectionModel().selectionChanged.connect(self._on_selection_changed)

        self._preview = PreviewPane(
            thread_pool,
            db=self._db,
            on_override_saved=self._handle_override_saved,
        )
        self._preview.setMinimumWidth(310)
        splitter.addWidget(self._table)
        splitter.addWidget(self._preview)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

        # Pagination footer
        pager = QHBoxLayout()
        self._prev_btn = QPushButton("← Previous")
        self._prev_btn.setToolTip("Go to the previous page of catalog items.")
        self._prev_btn.clicked.connect(self._prev_page)
        self._page_lbl = QLabel("Page 1 / 1")
        self._page_lbl.setObjectName("pageSubtitle")
        self._next_btn = QPushButton("Next →")
        self._next_btn.setToolTip("Go to the next page of catalog items.")
        self._next_btn.clicked.connect(self._next_page)
        pager.addWidget(self._prev_btn)
        pager.addWidget(self._page_lbl)
        pager.addWidget(self._next_btn)
        pager.addStretch(1)
        layout.addLayout(pager)

        self.refresh_devices()
        self.refresh()

    def _reset_and_refresh(self) -> None:
        self._page_index = 0
        self.refresh()

    def _prev_page(self) -> None:
        if self._page_index > 0:
            self._page_index -= 1
            self.refresh()

    def _next_page(self) -> None:
        max_page = max(0, (self._total_count - 1) // self._page_size)
        if self._page_index < max_page:
            self._page_index += 1
            self.refresh()

    def refresh_devices(self) -> None:
        # Mark devices & custom destinations dirty so the next background refresh reloads them off the UI thread.
        self._devices_dirty = True

    def filter_by_device(self, device_name: str) -> None:
        """Jump straight to showing items for one specific device (e.g., ``Unknown``)."""
        target = (device_name or "Unknown").strip()
        self._search.blockSignals(True)
        self._search.clear()
        self._search.blockSignals(False)
        self._shot_chk.blockSignals(True)
        self._shot_chk.setChecked(False)
        self._shot_chk.blockSignals(False)
        self._dup_chk.blockSignals(True)
        self._dup_chk.setChecked(False)
        self._dup_chk.blockSignals(False)
        self._dev_combo.blockSignals(True)
        idx = self._dev_combo.findText(target)
        if idx < 0:
            self._dev_combo.addItem(target)
            idx = self._dev_combo.findText(target)
        self._dev_combo.setCurrentIndex(max(0, idx))
        self._dev_combo.blockSignals(False)
        self._page_index = 0
        self.refresh()

    def refresh(self) -> None:
        self._refresh_req_id += 1
        req_id = self._refresh_req_id
        self._refresh_lbl.setText("Refreshing...")

        dev = self._dev_combo.currentText()
        junk_mode = str(self._junk_combo.currentData() or "hide")
        dest_mode = str(self._dest_combo.currentData() or "all")
        kwargs = {
            "search": self._search.text(),
            "category": self._cat_combo.currentText(),
            "junk_filter": junk_mode,
            "destination_filter": dest_mode,
            "only_screenshots": self._shot_chk.isChecked(),
            "only_duplicates": self._dup_chk.isChecked(),
            "only_unique": not self._show_copies_chk.isChecked(),
            "device": "" if dev == "All Devices" else dev,
        }
        page_idx = self._page_index
        page_size = self._page_size
        need_devices = self._devices_dirty

        def _fetch() -> dict[str, object]:
            devices = self._db.list_distinct_devices() if need_devices else None
            custom_dests = self._db.list_distinct_destinations() if need_devices else None
            total = self._db.count_catalog(**kwargs)
            total_pages = max(1, (total + page_size - 1) // page_size)
            clamped_page = min(page_idx, total_pages - 1)
            rows = self._db.query_catalog(
                **kwargs,
                limit=page_size,
                offset=clamped_page * page_size,
            )
            return {
                "devices": devices,
                "custom_dests": custom_dests,
                "total": total,
                "total_pages": total_pages,
                "page_index": clamped_page,
                "rows": rows,
            }

        loader = AsyncQueryLoader(req_id, _fetch)
        self._active_loaders.add(loader)
        loader.signals.loaded.connect(self._on_loaded, Qt.ConnectionType.QueuedConnection)
        loader.signals.failed.connect(self._on_load_failed, Qt.ConnectionType.QueuedConnection)
        loader.signals.finished.connect(self._on_loader_finished, Qt.ConnectionType.QueuedConnection)
        self._query_pool.start(loader)

    def _on_loader_finished(self, loader: object) -> None:
        self._active_loaders.discard(loader)  # type: ignore[arg-type]

    def wait_for_refresh(self, timeout_ms: int = 5000) -> bool:
        ok = self._query_pool.waitForDone(timeout_ms)
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        return ok

    def _on_load_failed(self, req_id: int, _err: str) -> None:
        if req_id == self._refresh_req_id:
            self._refresh_lbl.setText("")

    def _on_loaded(self, req_id: int, payload: object) -> None:
        if req_id != self._refresh_req_id or not isinstance(payload, dict):
            return
        self._last_applied_req_id = req_id
        self._refresh_lbl.setText("")

        devices = payload["devices"]
        if isinstance(devices, list):
            self._devices_dirty = False
            current = self._dev_combo.currentText()
            self._dev_combo.blockSignals(True)
            self._dev_combo.clear()
            self._dev_combo.addItem("All Devices")
            for d in devices:
                self._dev_combo.addItem(d)
            idx = self._dev_combo.findText(current)
            if idx >= 0:
                self._dev_combo.setCurrentIndex(idx)
            self._dev_combo.blockSignals(False)

        custom_dests = payload.get("custom_dests")
        if isinstance(custom_dests, list):
            cur_dest = str(self._dest_combo.currentData() or "all")
            self._dest_combo.blockSignals(True)
            self._dest_combo.clear()
            self._dest_combo.addItem("All Destinations", "all")
            self._dest_combo.addItem("Default Destination", "default")
            for cd in custom_dests:
                self._dest_combo.addItem(f"Custom: {cd}", cd)
            d_idx = self._dest_combo.findData(cur_dest)
            if d_idx >= 0:
                self._dest_combo.setCurrentIndex(d_idx)
            self._dest_combo.blockSignals(False)

        self._total_count = int(payload["total"])
        total_pages = int(payload["total_pages"])
        self._page_index = int(payload["page_index"])
        rows = payload["rows"]
        self._model.set_rows(rows)
        self._count_lbl.setText(
            f"Showing {len(rows):,} of {self._total_count:,} matching item(s) (page size {self._page_size})"
        )
        self._page_lbl.setText(f"Page {self._page_index + 1} / {total_pages}")
        self._prev_btn.setEnabled(self._page_index > 0)
        self._next_btn.setEnabled(self._page_index + 1 < total_pages)
        self._update_bulk_bar()

    def _selected_file_ids(self) -> list[int]:
        sel = self._table.selectionModel().selectedRows()
        ids: list[int] = []
        for idx in sel:
            row = self._model.row_at(idx.row())
            if row and row.get("id") is not None:
                ids.append(int(row["id"]))
        return ids

    def _on_selection_changed(self, _selected, _deselected) -> None:
        self._update_bulk_bar()

    def _update_bulk_bar(self) -> None:
        ids = self._selected_file_ids()
        self._bulk_bar.setVisible(bool(ids))
        self._bulk_lbl.setText(f"{len(ids):,} selected")
        can_jobs = not self._busy and self._start_job is not None
        self._bulk_rescan_btn.setEnabled(can_jobs and self._plugin is not None)
        self._bulk_ai_btn.setEnabled(can_jobs and self._secrets is not None)

    def _apply_bulk(
        self,
        *,
        is_junk: bool | None = None,
        is_screenshot: bool | None = None,
    ) -> None:
        ids = self._selected_file_ids()
        if not ids:
            return
        updated = self._db.apply_bulk_classification(
            ids, is_junk=is_junk, is_screenshot=is_screenshot
        )
        self.recalculate_planned_paths(file_ids=ids)
        self.refresh_devices()
        self.refresh()
        if self._on_data_changed is not None:
            self._on_data_changed()
        self._count_lbl.setText(f"{self._count_lbl.text()} — updated {updated:,} file(s)")

    def _recheck_rules_instant(self) -> None:
        thresh = self._config.screenshot_threshold if self._config is not None else 0.60
        detect_presets = self._config.detect_editing_presets if self._config is not None else True
        summary = recheck_classification_rules_db_only(
            self._db, screenshot_threshold=thresh, detect_presets=detect_presets
        )
        if summary.affected_file_ids:
            self.recalculate_planned_paths(file_ids=summary.affected_file_ids)
        self.refresh_devices()
        self.refresh()
        if self._on_data_changed is not None:
            self._on_data_changed()
        QMessageBox.information(
            self,
            "Rules Re-checked",
            f"Checked {summary.total_checked:,} item(s) directly from SQLite (zero disk reads).\n\n"
            f"• Rescued from Junk: {summary.rescued_from_junk:,}\n"
            f"• Newly marked Junk: {summary.newly_marked_junk:,}\n"
            f"  - Presets/editing assets: {summary.presets_marked_junk:,}\n"
            f"• Screenshots updated: {summary.screenshots_updated:,}\n"
            f"• Devices normalized: {summary.devices_normalized:,}",
        )

    def _bulk_rescan_metadata(self) -> None:
        ids = self._selected_file_ids()
        if not ids or self._start_job is None or self._plugin is None:
            return
        plugin = self._plugin

        def task(pause, cancel, progress):
            return run_metadata_extraction(
                self._db,
                plugin,
                target_file_ids=ids,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job(
            f"Re-scan Metadata ({len(ids):,} selected)",
            task,
            self.job_bar,
            lambda _res: self._after_targeted_job(ids),
        )

    def _bulk_recheck_ai(self) -> None:
        ids = self._selected_file_ids()
        if not ids or self._start_job is None or self._secrets is None or self._config is None:
            return
        key, _src = self._secrets.get_gemini_api_key()
        if not key:
            QMessageBox.warning(
                self, "API Key Required", "Configure your Gemini API key in Settings first."
            )
            return
        enricher = GeminiEnricher(
            self._db,
            api_key=key,
            model_name=self._config.gemini_model,
            batch_chunk_size=max(5, min(40, int(self._config.ai_batch_size or 25))),
        )

        def task(pause, cancel, progress):
            return enricher.run(
                max_items=len(ids),
                target_file_ids=ids,
                force_reanalyze=True,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job(
            f"AI Re-check ({len(ids):,} selected)",
            task,
            self.job_bar,
            lambda _res: self._after_targeted_job(ids),
        )

    def _open_recheck_category(self) -> None:
        if self._start_job is None:
            QMessageBox.information(self, "Unavailable", "Background job runner is unavailable.")
            return
        dlg = RecheckCategoryDialog(self._db, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        slice_key, mode, force_reanalyze = dlg.selection()
        ids = self._db.fetch_file_ids_for_recheck(slice_key)
        if not ids:
            QMessageBox.information(
                self, "No Matching Items", "No catalog items match that category slice."
            )
            return

        if mode == "local":
            if self._plugin is None:
                return
            plugin = self._plugin

            def task(pause, cancel, progress):
                return run_metadata_extraction(
                    self._db,
                    plugin,
                    target_file_ids=ids,
                    pause_controller=pause,
                    cancel_event=cancel,
                    progress_cb=progress,
                )

            self._start_job(
                f"Re-scan Category ({slice_key})",
                task,
                self.job_bar,
                lambda _res: self._after_targeted_job(ids),
            )
            return

        if self._secrets is None or self._config is None:
            return
        key, _src = self._secrets.get_gemini_api_key()
        if not key:
            QMessageBox.warning(
                self, "API Key Required", "Configure your Gemini API key in Settings first."
            )
            return
        enricher = GeminiEnricher(
            self._db,
            api_key=key,
            model_name=self._config.gemini_model,
            batch_chunk_size=max(5, min(40, int(self._config.ai_batch_size or 25))),
        )

        def ai_task(pause, cancel, progress):
            return enricher.run(
                max_items=len(ids),
                target_file_ids=ids,
                force_reanalyze=force_reanalyze,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job(
            f"AI Re-check ({slice_key})",
            ai_task,
            self.job_bar,
            lambda _res: self._after_targeted_job(ids),
        )

    def _after_targeted_job(self, file_ids: list[int]) -> None:
        self.recalculate_planned_paths(file_ids=file_ids)
        self.refresh_devices()
        self.refresh()
        if self._on_data_changed is not None:
            self._on_data_changed()

    def recalculate_planned_paths(self, file_ids: list[int] | None = None) -> None:
        """Recompute ``export_bucket`` and ``planned_export_path`` (targeted O(k) when IDs given)."""
        if self._plugin is None or self._config is None:
            return
        dest_root = Path(self._config.default_destination or "D:/MediaVaultExport")
        exporter = SafeExporter(self._db, self._plugin)
        with contextlib.suppress(ValueError):
            if file_ids is not None:
                exporter.recalc_planned_paths_for_ids(
                    file_ids,
                    dest_root,
                    strategy_name=self._config.default_folder_strategy,
                    naming_template=self._config.default_naming_template,
                    skip_exact_duplicates=self._config.skip_exact_duplicates,
                    split_screenshots=self._config.split_screenshots,
                    split_videos=self._config.split_videos,
                    group_by_platform=self._config.group_by_platform,
                    max_path_length=self._config.max_path_length,
                    max_filename_length=self._config.max_filename_length,
                )
            else:
                exporter.build_export_plan(
                    dest_root,
                    strategy_name=self._config.default_folder_strategy,
                    naming_template=self._config.default_naming_template,
                    skip_exact_duplicates=self._config.skip_exact_duplicates,
                    split_screenshots=self._config.split_screenshots,
                    split_videos=self._config.split_videos,
                    group_by_platform=self._config.group_by_platform,
                    warn_path_length=self._config.warn_path_length,
                    max_path_length=self._config.max_path_length,
                    max_filename_length=self._config.max_filename_length,
                    persist_planned_paths=True,
                )

    def _handle_override_saved(self, file_id: int) -> None:
        self.recalculate_planned_paths(file_ids=[file_id])
        self.refresh_devices()
        self.refresh()
        detail = self._db.get_file_detail(file_id)
        self._preview.show_record(detail)
        if self._on_data_changed is not None:
            self._on_data_changed()

    def _on_row_selected(self, current, _prev) -> None:
        if not current.isValid():
            self._preview.show_record(None)
            return
        self._preview.show_record(self._model.row_at(current.row()))

    def _export_csv(self) -> None:
        target, _ = QFileDialog.getSaveFileName(
            self, "Save Catalog CSV Report", "mediavault_catalog.csv", "CSV Files (*.csv)"
        )
        if not target:
            return
        count = self._db.export_catalog_csv(Path(target))
        QMessageBox.information(self, "CSV Exported", f"Wrote {count:,} catalog rows to:\n{target}")

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._recheck_rules_btn.setEnabled(not busy)
        self._recheck_cat_btn.setEnabled(not busy and self._start_job is not None)
        self._update_bulk_bar()
