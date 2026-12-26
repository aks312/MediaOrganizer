"""Dedicated async Devices tab for 5-layer device inspection, AI resolution, rename & merge."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QThreadPool, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.plugin_base import DomainPlugin
from src.plugins.media.ai_enricher import AiDeviceSuggestion, resolve_devices_with_ai
from src.plugins.media.device_detector import PLATFORMS, redetect_devices_db_only
from src.ui.models import format_bytes
from src.ui.widgets.common import JobControlBar
from src.ui.workers import AsyncQueryLoader


class RenameMergeDeviceDialog(QDialog):
    """Rename 1 device or merge 2+ selected devices into one canonical name & platform."""

    def __init__(self, selected_rows: list[dict[str, Any]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Rename / Merge Devices")
        self.resize(480, 220)
        names = [str(r["device_name"]) for r in selected_rows]
        default_name = names[0] if names else ""
        default_plat = str(selected_rows[0].get("platform") or "Other") if selected_rows else "Other"

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        intro = QLabel(
            f"Merging/renaming <b>{len(names)}</b> device entry(ies): "
            f"{', '.join(names[:4])}{'…' if len(names) > 4 else ''}.\n"
            "Rule is saved permanently in device_aliases and applies to all future scans."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self._name_edit = QLineEdit(default_name)
        self._name_edit.setPlaceholderText("e.g., ASUS ZenFone 5Z")
        self._plat_combo = QComboBox()
        self._plat_combo.addItems(list(PLATFORMS))
        idx = self._plat_combo.findText(default_plat)
        if idx >= 0:
            self._plat_combo.setCurrentIndex(idx)
        form.addRow("Canonical name:", self._name_edit)
        form.addRow("Platform:", self._plat_combo)
        layout.addLayout(form)

        buttons = QDialogButtonBox()
        ok_btn = QPushButton("Save Rule && Update Catalog")
        ok_btn.setObjectName("primaryBtn")
        ok_btn.setToolTip("Save this rename/merge rule and update matching catalog rows and FTS5 search index.")
        buttons.addButton(ok_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, str]:
        return self._name_edit.text().strip(), self._plat_combo.currentText()


class AiDeviceReviewDialog(QDialog):
    """Review dialog for metadata-only Gemini device resolution suggestions."""

    def __init__(self, suggestions: list[AiDeviceSuggestion], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Review AI Device Suggestions")
        self.resize(820, 460)
        self._rows: list[tuple[QTableWidgetItem, AiDeviceSuggestion]] = []

        layout = QVBoxLayout(self)
        info = QLabel(
            "Approve suggestions to save into device_aliases and update matching catalog rows. "
            "No photos or videos were sent to Gemini — only distinct text strings."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        table = QTableWidget(len(suggestions), 6)
        table.setHorizontalHeaderLabels(["Apply", "Raw Device", "Canonical Name", "Platform", "App?", "Reason"])
        table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)

        for r, s in enumerate(suggestions):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(Qt.CheckState.Checked if s.confidence != "low" else Qt.CheckState.Unchecked)
            table.setItem(r, 0, chk)
            table.setItem(r, 1, QTableWidgetItem(s.raw_device))
            table.setItem(r, 2, QTableWidgetItem(s.canonical_name))
            table.setItem(r, 3, QTableWidgetItem(s.platform_category))
            table.setItem(r, 4, QTableWidgetItem("Yes" if s.is_app_not_hardware else "No"))
            table.setItem(r, 5, QTableWidgetItem(s.reason))
            self._rows.append((chk, s))
        layout.addWidget(table, 1)

        buttons = QDialogButtonBox()
        ok_btn = QPushButton("Apply Approved Devices")
        ok_btn.setObjectName("primaryBtn")
        ok_btn.setToolTip("Save checked device mappings permanently and update matching SQLite rows.")
        buttons.addButton(ok_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected(self) -> list[AiDeviceSuggestion]:
        return [s for chk, s in self._rows if chk.checkState() == Qt.CheckState.Checked]


class DevicesView(QWidget):
    """Manage detected cameras, phones, PCs, persistent aliases, and AI device resolution."""

    def __init__(
        self,
        db: DatabaseManager,
        config: AppConfig,
        secrets: SecretStore,
        start_job: Callable[..., None],
        pause_job: Callable[[], None],
        cancel_job: Callable[[], None],
        on_data_changed: Callable[[], None],
        *,
        plugin: DomainPlugin | None = None,
        on_open_export: Callable[[], None] | None = None,
        on_inspect_device: Callable[[str], None] | None = None,
        query_pool: QThreadPool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._secrets = secrets
        self._plugin = plugin
        self._start_job = start_job
        self._on_data_changed = on_data_changed
        self._on_open_export = on_open_export
        self._on_inspect_device = on_inspect_device
        self._query_pool = query_pool or QThreadPool(self)
        self._refresh_req_id = 0
        self._active_loaders: set[AsyncQueryLoader] = set()
        self._rows_cache: list[dict[str, Any]] = []

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self.refresh)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(10)

        header = QHBoxLayout()
        tbox = QVBoxLayout()
        title = QLabel("Devices")
        title.setObjectName("pageTitle")
        sub = QLabel(
            "Clean up camera & phone names, merge duplicates (e.g., ASUS_Z01R_1 + ASUS_Z01RD), and assign platforms (Android/iOS/Camera/PC)."
        )
        sub.setObjectName("pageSubtitle")
        sub.setWordWrap(True)
        tbox.addWidget(title)
        tbox.addWidget(sub)
        header.addLayout(tbox, 1)
        self._refresh_lbl = QLabel("")
        self._refresh_lbl.setObjectName("pageSubtitle")
        header.addWidget(self._refresh_lbl)
        layout.addLayout(header)

        # Banner shown when renamed/merged device has already-exported files in destination.
        self._export_banner = QFrame()
        self._export_banner.setObjectName("card")
        eb = QHBoxLayout(self._export_banner)
        eb.setContentsMargins(12, 8, 12, 8)
        self._banner_lbl = QLabel("")
        self._banner_lbl.setWordWrap(True)
        eb.addWidget(self._banner_lbl, 1)
        if self._on_open_export is not None:
            go_btn = QPushButton("Open Preview && Export")
            go_btn.setToolTip("Open Preview & Export to rearrange already-exported files in place.")
            go_btn.clicked.connect(self._on_open_export)
            eb.addWidget(go_btn)
        self._export_banner.setVisible(False)
        layout.addWidget(self._export_banner)

        # Filters + actions bar
        filt = QHBoxLayout()
        filt.setSpacing(8)
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search device name, platform, or raw EXIF tag...")
        self._search.textChanged.connect(lambda _t: self._search_timer.start())
        filt.addWidget(self._search, 2)

        self._plat_combo = QComboBox()
        self._plat_combo.addItems(["All", *PLATFORMS])
        self._plat_combo.setToolTip("Filter devices by platform category.")
        self._plat_combo.currentTextChanged.connect(lambda _t: self.refresh())
        filt.addWidget(self._plat_combo)

        self._unknown_chk = QCheckBox("Show Unknown / Raw Codes Only")
        self._unknown_chk.setToolTip("Show only devices that look raw, unknown, or need cleanup.")
        self._unknown_chk.toggled.connect(lambda _on: self.refresh())
        filt.addWidget(self._unknown_chk)
        layout.addLayout(filt)

        act = QHBoxLayout()
        act.setSpacing(8)
        self._redetect_btn = QPushButton("Re-detect Devices (Local Rules, Instant)")
        self._redetect_btn.setToolTip(
            "Re-run the 5-layer local detector across SQLite metadata (no disk reads), preserving saved aliases."
        )
        self._redetect_btn.clicked.connect(self._redetect_local)
        self._ai_btn = QPushButton("Resolve Unknown Devices with AI (1 Batch Call)")
        self._ai_btn.setToolTip(
            "Send ONLY distinct raw/unknown device text strings to Gemini (zero images) and review suggested names."
        )
        self._ai_btn.clicked.connect(self._resolve_with_ai)
        self._rename_btn = QPushButton("Rename / Merge Selected Devices")
        self._rename_btn.setObjectName("primaryBtn")
        self._rename_btn.setToolTip(
            "Select 1 device to rename/change platform, or multi-select 2+ devices to merge into one clean name."
        )
        self._rename_btn.clicked.connect(self._rename_or_merge)
        self._inspect_unk_btn = QPushButton("Inspect Unknown Files")
        self._inspect_unk_btn.setToolTip(
            "Jump to Library Catalog pre-filtered to Unknown device files (or double-click any device row)."
        )
        self._inspect_unk_btn.clicked.connect(lambda: self._inspect_device("Unknown"))
        act.addWidget(self._redetect_btn)
        act.addWidget(self._ai_btn)
        act.addWidget(self._rename_btn)
        act.addWidget(self._inspect_unk_btn)
        act.addStretch(1)
        layout.addLayout(act)

        self.job_bar = JobControlBar()
        self.job_bar.pause_clicked.connect(pause_job)
        self.job_bar.cancel_clicked.connect(cancel_job)
        layout.addWidget(self.job_bar)

        self._table = QTableWidget(0, 7)
        self._table.setHorizontalHeaderLabels(
            ["Device Name", "Platform", "Files", "Unique Size", "Detection Source", "Sample Raw Tags", "Status"]
        )
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(0, 190)
        self._table.setColumnWidth(1, 95)
        self._table.setColumnWidth(2, 75)
        self._table.setColumnWidth(3, 95)
        self._table.setColumnWidth(4, 155)
        self._table.setColumnWidth(6, 110)
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.cellDoubleClicked.connect(self._on_row_double_clicked)
        layout.addWidget(self._table, 1)

        self.refresh()

    def refresh(self) -> None:
        self._refresh_req_id += 1
        req_id = self._refresh_req_id
        self._refresh_lbl.setText("Refreshing...")
        search = self._search.text()
        plat = self._plat_combo.currentText()
        unk_only = self._unknown_chk.isChecked()

        loader = AsyncQueryLoader(
            req_id,
            lambda: self._db.list_devices_summary(search=search, platform=plat, unknown_only=unk_only),
        )
        self._active_loaders.add(loader)
        loader.signals.loaded.connect(self._on_loaded, Qt.ConnectionType.QueuedConnection)
        loader.signals.failed.connect(self._on_failed, Qt.ConnectionType.QueuedConnection)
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

    def _on_failed(self, req_id: int, _err: str) -> None:
        if req_id == self._refresh_req_id:
            self._refresh_lbl.setText("")

    def _on_loaded(self, req_id: int, rows: object) -> None:
        if req_id != self._refresh_req_id or not isinstance(rows, list):
            return
        self._refresh_lbl.setText("")
        self._rows_cache = rows
        self._table.setRowCount(len(rows))
        for idx, r in enumerate(rows):
            self._table.setItem(idx, 0, QTableWidgetItem(str(r["device_name"])))
            self._table.setItem(idx, 1, QTableWidgetItem(str(r["platform"])))
            self._table.setItem(idx, 2, QTableWidgetItem(f"{int(r['file_count']):,}"))
            self._table.setItem(idx, 3, QTableWidgetItem(format_bytes(int(r["total_bytes"]))))
            self._table.setItem(idx, 4, QTableWidgetItem(str(r["device_source"])))
            raw_item = QTableWidgetItem(str(r.get("sample_raw_tags") or ""))
            raw_item.setToolTip(str(r.get("sample_folders") or ""))
            self._table.setItem(idx, 5, raw_item)
            self._table.setItem(idx, 6, QTableWidgetItem(str(r["status"])))

    def _selected_rows(self) -> list[dict[str, Any]]:
        idxs = sorted({i.row() for i in self._table.selectedItems()})
        return [self._rows_cache[i] for i in idxs if 0 <= i < len(self._rows_cache)]

    def _inspect_device(self, device_name: str) -> None:
        if self._on_inspect_device is not None:
            self._on_inspect_device(device_name)

    def _on_row_double_clicked(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._rows_cache):
            self._inspect_device(str(self._rows_cache[row].get("device_name") or "Unknown"))

    def _redetect_local(self) -> None:
        summary = redetect_devices_db_only(self._db)
        if self._plugin is not None and summary.affected_file_ids:
            dest_root = self._config.default_destination or "D:/MediaVaultExport"
            with contextlib.suppress(ValueError):
                SafeExporter(self._db, self._plugin).recalc_planned_paths_for_ids(
                    summary.affected_file_ids,
                    dest_root,
                    strategy_name=self._config.default_folder_strategy,
                    naming_template=self._config.default_naming_template,
                    skip_exact_duplicates=self._config.skip_exact_duplicates,
                    split_screenshots=self._config.split_screenshots,
                    split_videos=self._config.split_videos,
                    group_by_platform=self._config.group_by_platform,
                )
        self.refresh()
        self._on_data_changed()
        QMessageBox.information(
            self,
            "Devices Re-detected",
            f"Checked {summary.checked:,} file(s) from SQLite (zero disk reads).\n\n"
            f"• Resolved previously Unknown: {summary.resolved_from_unknown:,}\n"
            f"  - Via deep video tags: {summary.via_video_tags:,}\n"
            f"  - Via ancestor folders: {summary.via_ancestor:,}\n"
            f"  - Via folder consensus (>=80%): {summary.via_consensus:,}\n"
            f"  - Via timestamp proximity (+/-15m): {summary.via_time_proximity:,}\n"
            f"• Downloaded videos classified: {summary.downloaded_videos:,}\n"
            f"• Social videos flagged: {summary.social_videos:,}\n"
            f"• Screen recordings flagged: {summary.screen_recordings:,}\n"
            f"• Capture apps separated: {summary.apps_detected:,}\n"
            f"• Total rows updated: {summary.updated:,}",
        )

    def _rename_or_merge(self) -> None:
        sel = self._selected_rows()
        if not sel:
            QMessageBox.information(self, "Select Device(s)", "Select 1 or more devices in the table first.")
            return
        dlg = RenameMergeDeviceDialog(sel, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        new_name, new_plat = dlg.values()
        if not new_name:
            return
        old_names = [str(r["device_name"]) for r in sel]
        updated, exported_cnt, affected_ids = self._db.rename_or_merge_devices(old_names, new_name, new_plat)
        if self._plugin is not None and affected_ids:
            dest_root = self._config.default_destination or "D:/MediaVaultExport"
            with contextlib.suppress(ValueError):
                SafeExporter(self._db, self._plugin).recalc_planned_paths_for_ids(
                    affected_ids,
                    dest_root,
                    strategy_name=self._config.default_folder_strategy,
                    naming_template=self._config.default_naming_template,
                    skip_exact_duplicates=self._config.skip_exact_duplicates,
                    split_screenshots=self._config.split_screenshots,
                    split_videos=self._config.split_videos,
                    group_by_platform=self._config.group_by_platform,
                )
        if exported_cnt > 0:
            dest_hint = self._config.default_destination or "your destination folder"
            self._banner_lbl.setText(
                f"{exported_cnt:,} exported file(s) in {dest_hint} can be updated to '{new_name}' ({new_plat}) "
                "— Open Preview & Export -> Rearrange Exported Files..."
            )
            self._export_banner.setVisible(True)
        self.refresh()
        self._on_data_changed()
        QMessageBox.information(
            self,
            "Device Rule Saved",
            f"Updated {updated:,} file(s) to '{new_name}' ({new_plat}).\n"
            "Rule saved to device_aliases for all future scans.",
        )

    def _resolve_with_ai(self) -> None:
        key, _src = self._secrets.get_gemini_api_key()
        if not key:
            QMessageBox.warning(self, "API Key Required", "Configure your Gemini API key in Settings first.")
            return
        candidates = self._db.list_devices_summary(unknown_only=True)
        if not candidates:
            candidates = self._db.list_devices_summary()[:30]
        if not candidates:
            QMessageBox.information(self, "No Devices", "No cataloged devices found.")
            return
        model = self._config.gemini_model

        def task(_pause, _cancel, _progress):
            return resolve_devices_with_ai(candidates, api_key=key, model_name=model)

        self._start_job("Resolve Devices with AI", task, self.job_bar, self._on_ai_suggestions)

    def _on_ai_suggestions(self, res: object) -> None:
        if not isinstance(res, list) or not res:
            self.job_bar.reset_idle("AI resolve complete — no suggestions")
            QTimer.singleShot(
                0,
                lambda: QMessageBox.information(
                    self, "No Suggestions", "AI returned no device normalization suggestions."
                ),
            )
            return
        self.job_bar.reset_idle(f"AI returned {len(res)} device suggestion(s)")
        QTimer.singleShot(0, lambda suggestions=res: self._open_ai_device_review(suggestions))

    def _open_ai_device_review(self, res: list[AiDeviceSuggestion]) -> None:
        dlg = AiDeviceReviewDialog(res, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            self.job_bar.reset_idle("AI suggestions dismissed")
            return
        chosen = dlg.selected()
        total_updated = 0
        total_exported = 0
        all_affected: list[int] = []
        for s in chosen:
            upd, exp_cnt, aff = self._db.rename_or_merge_devices(
                [s.raw_device],
                "Unknown" if s.is_app_not_hardware else s.canonical_name,
                "Other" if s.is_app_not_hardware else s.platform_category,
            )
            total_updated += upd
            total_exported += exp_cnt
            all_affected.extend(aff)
        if total_exported > 0:
            dest_hint = self._config.default_destination or "your destination folder"
            self._banner_lbl.setText(
                f"{total_exported:,} exported file(s) in {dest_hint} can be updated to match the approved device names "
                "— Open Preview & Export -> Sync & Rearrange Destination..."
            )
            self._export_banner.setVisible(True)
        self.refresh()
        self._on_data_changed()
        self.job_bar.reset_idle(f"Applied {len(chosen)} AI device rule(s)")
        QMessageBox.information(
            self,
            "AI Device Rules Applied",
            f"Saved {len(chosen)} rule(s) updating {total_updated:,} file(s).",
        )

    def set_busy(self, busy: bool) -> None:
        self._redetect_btn.setEnabled(not busy)
        self._ai_btn.setEnabled(not busy)
        self._rename_btn.setEnabled(not busy)
        self._inspect_unk_btn.setEnabled(not busy)
