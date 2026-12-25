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
        ro_pill = QLabel("READ-ONLY SOURCES ENFORCED")
        ro_pill.setObjectName("badgeOk")
        btn_row.addWidget(add_btn)
        btn_row.addWidget(rm_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(ro_pill)
        cl.addLayout(btn_row)

        self._table = QTableWidget(0, 4)
        self._table.setHorizontalHeaderLabels(["Enabled", "Source Folder Path", "Recursive", "Last Scanned"])
        self._table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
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
        chk_grid.addWidget(self._resume_chk, 0, 0)
        chk_grid.addWidget(self._hidden_chk, 0, 1)
        chk_grid.addWidget(self._meta_only_missing_chk, 1, 0)
        chk_grid.addWidget(self._cloud_chk, 1, 1)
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
        act_row.addWidget(self._run_all_btn)
        act_row.addWidget(self._run_scan_btn)
        act_row.addWidget(self._run_meta_btn)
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
            folders = self._db.list_source_folders(enabled_only=False)
            self._table.setRowCount(len(folders))
            for row_idx, f in enumerate(folders):
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                chk.setCheckState(Qt.CheckState.Checked if f["enabled"] else Qt.CheckState.Unchecked)
                chk.setData(Qt.ItemDataRole.UserRole, int(f["id"]))
                self._table.setItem(row_idx, 0, chk)
                self._table.setItem(row_idx, 1, QTableWidgetItem(str(f["path"])))
                self._table.setItem(row_idx, 2, QTableWidgetItem("Yes" if f["recursive"] else "No"))
                self._table.setItem(row_idx, 3, QTableWidgetItem(str(f.get("last_scanned_at") or "Never")))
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
        fid = self._table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        path_txt = self._table.item(row, 1).text()
        ans = QMessageBox.question(
            self,
            "Remove Source From Catalog",
            f"Remove '{path_txt}' from the MediaVault catalog?\n\nYour files on disk will NOT be touched.",
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._db.remove_source_folder(int(fid))
            self.refresh()
            self._on_data_changed()

    def _sync_config_options(self) -> None:
        patterns = [p.strip() for p in self._ignore_edit.text().split(",") if p.strip()]
        self._config.ignore_patterns = patterns
        self._config.include_hidden = self._hidden_chk.isChecked()
        self._config.skip_cloud_placeholders = self._cloud_chk.isChecked()
        save_config(self._config)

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

    def _after_job(self, _res: object) -> None:
        self.refresh()
        self._on_data_changed()

    def set_busy(self, busy: bool) -> None:
        for b in (self._run_all_btn, self._run_scan_btn, self._run_meta_btn):
            b.setEnabled(not busy)
