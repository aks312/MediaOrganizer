"""Source folder management and resumable read-only scan + metadata extraction view."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QGridLayout,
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

from src.core.config import AppConfig, save_config
from src.core.database import DatabaseManager
from src.core.hasher import TwoStageHasher
from src.core.scanner import MediaScanner
from src.plugins.media.junk_filter import recheck_classification_rules_db_only
from src.plugins.media.pipeline import run_metadata_extraction
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.widgets.common import JobControlBar


class ScanView(QWidget):
    """Configure read-only source folders and execute scan, metadata, and exact dedup."""

    def __init__(
        self,
        db: DatabaseManager,
        config: AppConfig,
        plugin: MediaDomainPlugin,
        start_job: Callable[..., None],
        pause_job: Callable[[], None],
        cancel_job: Callable[[], None],
        on_data_changed: Callable[[], None],
        on_open_reset: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._plugin = plugin
        self._start_job = start_job
        self._on_data_changed = on_data_changed
        self._on_open_reset = on_open_reset

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        title = QLabel("Scan & Sources")
        title.setObjectName("pageTitle")
        sub = QLabel(
            "Add one or more source folders. Sources are strictly READ-ONLY — MediaVault never modifies, moves, or deletes originals."
        )
        sub.setObjectName("pageSubtitle")
        sub.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(sub)

        # Source table card
        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 14, 14, 14)
        cl.setSpacing(10)

        btn_row = QHBoxLayout()
        add_btn = QPushButton("+ Add Source Folder")
        add_btn.setObjectName("primaryBtn")
        add_btn.setToolTip("Add a photo or video folder to scan. Source folders are strictly read-only.")
        add_btn.clicked.connect(self._add_folder)
        rm_btn = QPushButton("Remove Selected")
        rm_btn.setToolTip("Remove this folder from MediaVault's catalog. Your files on disk are never touched.")
        rm_btn.clicked.connect(self._remove_selected)
        self._set_dest_btn = QPushButton("Set Custom Destination...")
        self._set_dest_btn.setToolTip(
            "Route this source folder's exports to its own separate destination folder with independent deduplication."
        )
        self._set_dest_btn.clicked.connect(self._set_custom_destination)
        self._reset_dest_btn = QPushButton("Reset to Default")
        self._reset_dest_btn.setToolTip("Route this source folder back to the Default Destination folder.")
        self._reset_dest_btn.clicked.connect(self._reset_custom_destination)
        ro_pill = QLabel("READ-ONLY SOURCES ENFORCED")
        ro_pill.setObjectName("badgeOk")
        btn_row.addWidget(add_btn)
        btn_row.addWidget(rm_btn)
        btn_row.addWidget(self._set_dest_btn)
        btn_row.addWidget(self._reset_dest_btn)
        self._show_archived_chk = QCheckBox("View Archived Sources")
        self._show_archived_chk.setToolTip(
            "Show archived/removed source folders whose hashes remain permanently protected for duplicate detection."
        )
        self._show_archived_chk.toggled.connect(lambda _on: self.refresh())
        btn_row.addWidget(self._show_archived_chk)
        self._dedup_mem_lbl = QLabel("")
        self._dedup_mem_lbl.setObjectName("pageSubtitle")
        btn_row.addWidget(self._dedup_mem_lbl)
        btn_row.addStretch(1)
        btn_row.addWidget(ro_pill)
        cl.addLayout(btn_row)

        self._table = QTableWidget(0, 5)
        self._table.setHorizontalHeaderLabels(
            ["Enabled", "Source Folder Path", "Destination", "Recursive", "Last Scanned"]
        )
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(0, 68)
        self._table.setColumnWidth(2, 220)
        self._table.setColumnWidth(3, 80)
        self._table.setColumnWidth(4, 150)
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setAlternatingRowColors(True)
        self._table.itemChanged.connect(self._on_item_toggled)
        cl.addWidget(self._table)
        layout.addWidget(card, 1)

        # Options
        opt_card = QFrame()
        opt_card.setObjectName("card")
        ol = QVBoxLayout(opt_card)
        ol.setContentsMargins(14, 12, 14, 12)
        ol.setSpacing(8)

        ign_row = QHBoxLayout()
        ign_row.addWidget(QLabel("Ignore patterns (comma-separated):"))
        self._ignore_edit = QLineEdit(", ".join(self._config.ignore_patterns))
        self._ignore_edit.setToolTip("Comma-separated folder or file patterns skipped during scanning (e.g., $RECYCLE.BIN, @eaDir).")
        ign_row.addWidget(self._ignore_edit, 1)
        ol.addLayout(ign_row)

        chk_grid = QGridLayout()
        chk_grid.setHorizontalSpacing(20)
        chk_grid.setVerticalSpacing(6)
        self._resume_chk = QCheckBox("Resume / skip unchanged files (faster re-scans)")
        self._resume_chk.setChecked(True)
        self._resume_chk.setToolTip("Skip files whose size and modified time have not changed since the last scan.")
        self._hidden_chk = QCheckBox("Include hidden folders")
        self._hidden_chk.setChecked(self._config.include_hidden)
        self._hidden_chk.setToolTip("Traverse hidden subfolders (dotfiles or Windows hidden attribute).")
        self._meta_only_missing_chk = QCheckBox("Read metadata only for new files")
        self._meta_only_missing_chk.setChecked(True)
        self._meta_only_missing_chk.setToolTip("Uncheck to re-read EXIF/GPS/offline location for already scanned items.")
        self._cloud_chk = QCheckBox("Skip cloud-only placeholders (OneDrive)")
        self._cloud_chk.setChecked(self._config.skip_cloud_placeholders)
        self._cloud_chk.setToolTip("Prevents silently triggering gigabytes of OneDrive/cloud downloads while scanning.")
        self._presets_chk = QCheckBox("Detect Lightroom/Photoshop presets && editing assets as junk")
        self._presets_chk.setChecked(self._config.detect_editing_presets)
        self._presets_chk.setToolTip(
            "Flags .dng presets (never real camera RAWs with Make/Model/Exposure/ISO), .psd, .cube, .lrtemplate, "
            "and images inside explicit preset/asset folders as junk."
        )
        chk_grid.addWidget(self._resume_chk, 0, 0)
        chk_grid.addWidget(self._hidden_chk, 0, 1)
        chk_grid.addWidget(self._meta_only_missing_chk, 1, 0)
        chk_grid.addWidget(self._cloud_chk, 1, 1)
        chk_grid.addWidget(self._presets_chk, 2, 0, 1, 2)
        ol.addLayout(chk_grid)
        layout.addWidget(opt_card)

        # Actions & progress
        act_row = QHBoxLayout()
        self._run_all_btn = QPushButton("Scan Folders && Find Duplicates")
        self._run_all_btn.setObjectName("primaryBtn")
        self._run_all_btn.setToolTip("Runs scan, exact BLAKE3 duplicate check, and ExifTool/ffprobe metadata extraction.")
        self._run_all_btn.clicked.connect(self._run_full_pipeline)
        self._run_scan_btn = QPushButton("Scan Only")
        self._run_scan_btn.setToolTip("Only walk source folders and index file sizes/dates without hashing or metadata.")
        self._run_scan_btn.clicked.connect(self._run_scan_only)
        self._run_meta_btn = QPushButton("Read Metadata")
        self._run_meta_btn.setToolTip("Extract camera details, taken dates, video info, and offline GPS locations.")
        self._run_meta_btn.clicked.connect(self._run_metadata_only)
        self._recheck_rules_btn = QPushButton("Re-check Junk && Screenshot Rules (Instant)")
        self._recheck_rules_btn.setToolTip(
            "Re-evaluate hardened junk, screenshot, and device-name rules directly in SQLite (no disk re-scan)."
        )
        self._recheck_rules_btn.clicked.connect(self._recheck_rules_instant)
        act_row.addWidget(self._run_all_btn)
        act_row.addWidget(self._run_scan_btn)
        act_row.addWidget(self._run_meta_btn)
        act_row.addWidget(self._recheck_rules_btn)
        act_row.addStretch(1)
        if self._on_open_reset is not None:
            reset_link = QPushButton("Reset Data...")
            reset_link.setToolTip("Open Data Management & Reset in Settings.")
            reset_link.clicked.connect(self._on_open_reset)
            act_row.addWidget(reset_link)
        layout.addLayout(act_row)

        self.job_bar = JobControlBar()
        self.job_bar.pause_clicked.connect(pause_job)
        self.job_bar.cancel_clicked.connect(cancel_job)
        layout.addWidget(self.job_bar)

        self._loading = False
        self.refresh()

    def refresh(self) -> None:
        self._loading = True
        try:
            include_arch = self._show_archived_chk.isChecked()
            folders = self._db.list_source_folders(
                enabled_only=False, include_archived=include_arch
            )
            hist_cnt = self._db.count_historical_exported_hashes()
            self._dedup_mem_lbl.setText(
                f"Permanent dedup memory: {hist_cnt:,} exported hash(es)" if hist_cnt else ""
            )
            self._table.setRowCount(len(folders))
            for row_idx, f in enumerate(folders):
                is_arch = bool(f.get("is_archived", 0))
                chk = QTableWidgetItem()
                flags = Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable
                if not is_arch:
                    flags |= Qt.ItemFlag.ItemIsEnabled
                chk.setFlags(flags)
                chk.setCheckState(
                    Qt.CheckState.Checked if (f["enabled"] and not is_arch) else Qt.CheckState.Unchecked
                )
                chk.setData(Qt.ItemDataRole.UserRole, int(f["id"]))
                self._table.setItem(row_idx, 0, chk)
                path_label = f"{f['path']} [ARCHIVED]" if is_arch else str(f["path"])
                self._table.setItem(row_idx, 1, QTableWidgetItem(path_label))
                custom_dest = str(f.get("custom_destination") or "").strip()
                dest_item = QTableWidgetItem(custom_dest or "Default (Global)")
                dest_item.setToolTip(custom_dest or "Uses the global Default Destination folder.")
                self._table.setItem(row_idx, 2, dest_item)
                self._table.setItem(row_idx, 3, QTableWidgetItem("Yes" if f["recursive"] else "No"))
                self._table.setItem(row_idx, 4, QTableWidgetItem(str(f.get("last_scanned_at") or "Never")))
        finally:
            self._loading = False

    def _on_item_toggled(self, item: QTableWidgetItem) -> None:
        if self._loading or item.column() != 0:
            return
        fid = item.data(Qt.ItemDataRole.UserRole)
        if fid is not None:
            self._db.set_source_folder_enabled(int(fid), item.checkState() == Qt.CheckState.Checked)
            self._on_data_changed()

    def _add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Read-Only Source Folder")
        if folder:
            self._db.add_source_folder(folder)
            self.refresh()
            self._on_data_changed()

    def _remove_selected(self) -> None:
        selected = self._table.selectedItems()
        if not selected:
            return
        row = selected[0].row()
        fid = int(self._table.item(row, 0).data(Qt.ItemDataRole.UserRole))
        path_txt = self._table.item(row, 1).text()

        box = QMessageBox(self)
        box.setWindowTitle("Remove Source Folder")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(
            f"How should MediaVault remove '{path_txt}'?\n\n"
            "Your files on disk will NEVER be touched."
        )
        archive_btn = box.addButton(
            "Archive && Keep Dedup Memory (Recommended)", QMessageBox.ButtonRole.AcceptRole
        )
        purge_btn = box.addButton(
            "Remove && Delete Unexported Records", QMessageBox.ButtonRole.DestructiveRole
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(archive_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is archive_btn:
            self._db.archive_source_folder(fid)
        elif clicked is purge_btn:
            self._db.remove_source_unexported_only(fid)
        else:
            return
        self.refresh()
        self._on_data_changed()

    def _set_custom_destination(self) -> None:
        selected = self._table.selectedItems()
        if not selected:
            QMessageBox.information(self, "Select Source", "Select a source folder row first.")
            return
        row = selected[0].row()
        fid = int(self._table.item(row, 0).data(Qt.ItemDataRole.UserRole))
        folder = QFileDialog.getExistingDirectory(self, "Select Custom Export Destination Folder")
        if not folder:
            return
        self._db.set_source_custom_destination(fid, folder)
        self.refresh()
        self._on_data_changed()

    def _reset_custom_destination(self) -> None:
        selected = self._table.selectedItems()
        if not selected:
            QMessageBox.information(self, "Select Source", "Select a source folder row first.")
            return
        row = selected[0].row()
        fid = int(self._table.item(row, 0).data(Qt.ItemDataRole.UserRole))
        self._db.set_source_custom_destination(fid, None)
        self.refresh()
        self._on_data_changed()

    def _sync_config_options(self) -> None:
        patterns = [p.strip() for p in self._ignore_edit.text().split(",") if p.strip()]
        self._config.ignore_patterns = patterns
        self._config.include_hidden = self._hidden_chk.isChecked()
        self._config.skip_cloud_placeholders = self._cloud_chk.isChecked()
        self._config.detect_editing_presets = self._presets_chk.isChecked()
        save_config(self._config)
        if hasattr(self._plugin.classifier, "set_detect_presets"):
            self._plugin.classifier.set_detect_presets(self._config.detect_editing_presets)

    def _run_scan_only(self) -> None:
        self._sync_config_options()
        sources = self._db.list_source_folders(enabled_only=True)
        if not sources:
            QMessageBox.information(self, "No Sources", "Add at least one enabled source folder first.")
            return
        resume = self._resume_chk.isChecked()

        def task(pause, cancel, progress):
            scanner = MediaScanner(
                self._db,
                self._plugin.classifier,
                self._plugin.plugin_id,
                ignore_patterns=self._config.ignore_patterns,
                include_hidden=self._config.include_hidden,
                skip_cloud_placeholders=self._config.skip_cloud_placeholders,
            )
            return scanner.scan_sources(
                sources,
                resume=resume,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job("Scan Sources", task, self.job_bar, self._after_job)

    def _run_metadata_only(self) -> None:
        only_missing = self._meta_only_missing_chk.isChecked()

        def task(pause, cancel, progress):
            return run_metadata_extraction(
                self._db,
                self._plugin,
                only_missing=only_missing,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job("Extract Metadata", task, self.job_bar, self._after_job)

    def _run_full_pipeline(self) -> None:
        self._sync_config_options()
        sources = self._db.list_source_folders(enabled_only=True)
        if not sources:
            QMessageBox.information(self, "No Sources", "Add at least one enabled source folder first.")
            return
        resume = self._resume_chk.isChecked()
        only_missing = self._meta_only_missing_chk.isChecked()

        def task(pause, cancel, progress):
            scanner = MediaScanner(
                self._db,
                self._plugin.classifier,
                self._plugin.plugin_id,
                ignore_patterns=self._config.ignore_patterns,
                include_hidden=self._config.include_hidden,
                skip_cloud_placeholders=self._config.skip_cloud_placeholders,
            )
            scan_res = scanner.scan_sources(
                sources,
                resume=resume,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )
            if scan_res.status != "completed":
                return scan_res
            hash_res = TwoStageHasher(self._db).run(
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )
            if hash_res.status != "completed":
                return hash_res
            meta_res = run_metadata_extraction(
                self._db,
                self._plugin,
                only_missing=only_missing,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )
            return (scan_res, hash_res, meta_res)

        self._start_job("Full Scan Pipeline", task, self.job_bar, self._after_job)

    def _recheck_rules_instant(self) -> None:
        self._sync_config_options()
        summary = recheck_classification_rules_db_only(
            self._db,
            screenshot_threshold=self._config.screenshot_threshold,
            detect_presets=self._config.detect_editing_presets,
        )
        self.refresh()
        self._on_data_changed()
        QMessageBox.information(
            self,
            "Rules Re-checked",
            f"Checked {summary.total_checked:,} item(s) directly from SQLite (no disk reads).\n\n"
            f"• Rescued from Junk: {summary.rescued_from_junk:,}\n"
            f"• Newly marked Junk: {summary.newly_marked_junk:,}\n"
            f"  - Presets/editing assets: {summary.presets_marked_junk:,}\n"
            f"• Screenshots updated: {summary.screenshots_updated:,}\n"
            f"• Devices normalized: {summary.devices_normalized:,}",
        )

    def _after_job(self, _res: object) -> None:
        self.refresh()
        self._on_data_changed()

    def set_busy(self, busy: bool) -> None:
        for b in (self._run_all_btn, self._run_scan_btn, self._run_meta_btn, self._recheck_rules_btn):
            b.setEnabled(not busy)
