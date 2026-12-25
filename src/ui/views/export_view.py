"""Dry-run preview and safe verified export execution view."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, save_config
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.plugin_base import ExportPlanItem
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.models import ExportPlanTableModel
from src.ui.widgets.common import JobControlBar


class ExportView(QWidget):
    """Strategy selector, dry-run diff preview, and hash-verified copy exporter."""

    def __init__(
        self,
        db: DatabaseManager,
        config: AppConfig,
        plugin: MediaDomainPlugin,
        start_job: Callable[..., None],
        pause_job: Callable[[], None],
        cancel_job: Callable[[], None],
        on_data_changed: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._plugin = plugin
        self._start_job = start_job
        self._on_data_changed = on_data_changed
        self._current_plan: list[ExportPlanItem] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QLabel("Preview & Export")
        title.setObjectName("pageTitle")
        sub = QLabel(
            "Copy-only verified export: writes to .mvtmp, verifies full BLAKE3 hash, applies Win32 Creation/Modified/Accessed timestamps, and optionally emits destination-only XMP sidecars."
        )
        sub.setObjectName("pageSubtitle")
        sub.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(sub)

        # Config card
        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(10)

        dest_row = QHBoxLayout()
        dest_row.addWidget(QLabel("Destination folder:"))
        self._dest_edit = QLineEdit(self._config.default_destination)
        self._dest_edit.setPlaceholderText("Choose an output folder outside all source folders...")
        browse_btn = QPushButton("Browse...")
        browse_btn.clicked.connect(self._browse_dest)
        dest_row.addWidget(self._dest_edit, 1)
        dest_row.addWidget(browse_btn)
        cl.addLayout(dest_row)

        strat_row = QHBoxLayout()
        strat_row.addWidget(QLabel("Folder strategy:"))
        self._strategy_combo = QComboBox()
        for strat in self._plugin.list_folder_strategies():
            self._strategy_combo.addItem(f"{strat.description}", strat.name)
            if strat.name == self._config.default_folder_strategy:
                self._strategy_combo.setCurrentIndex(self._strategy_combo.count() - 1)
        strat_row.addWidget(self._strategy_combo, 1)

        strat_row.addSpacing(10)
        strat_row.addWidget(QLabel("Filename template:"))
        self._tmpl_edit = QLineEdit(self._config.default_naming_template)
        self._tmpl_edit.setToolTip(
            "Tokens: {screen}, {device}, {date}, {year}, {month}, {day}, {orig}, {category}, {event}"
        )
        strat_row.addWidget(self._tmpl_edit, 1)
        cl.addLayout(strat_row)

        chk1 = QHBoxLayout()
        self._skip_dups_chk = QCheckBox("Skip exact BLAKE3 duplicates")
        self._skip_dups_chk.setChecked(self._config.skip_exact_duplicates)
        self._split_shots_chk = QCheckBox("Separate Screenshots/")
        self._split_shots_chk.setChecked(self._config.split_screenshots)
        self._split_vids_chk = QCheckBox("Separate Videos/")
        self._split_vids_chk.setChecked(self._config.split_videos)
        chk1.addWidget(self._skip_dups_chk)
        chk1.addWidget(self._split_shots_chk)
        chk1.addWidget(self._split_vids_chk)
        chk1.addStretch(1)
        cl.addLayout(chk1)

        chk2 = QHBoxLayout()
        self._xmp_chk = QCheckBox("Write destination XMP sidecars")
        self._xmp_chk.setChecked(self._config.write_xmp_sidecars)
        self._embed_xmp_chk = QCheckBox("Embed XMP via ExifTool (dest only)")
        self._embed_xmp_chk.setChecked(self._config.embed_xmp_tags)
        self._ts_chk = QCheckBox("Preserve Win32 C/M/A timestamps")
        self._ts_chk.setChecked(self._config.preserve_timestamps)
        self._cap_ts_chk = QCheckBox("Use capture date for timestamps")
        self._cap_ts_chk.setChecked(self._config.use_capture_date_for_timestamps)
        chk2.addWidget(self._xmp_chk)
        chk2.addWidget(self._embed_xmp_chk)
        chk2.addWidget(self._ts_chk)
        chk2.addWidget(self._cap_ts_chk)
        chk2.addStretch(1)
        cl.addLayout(chk2)
        layout.addWidget(card)

        # Actions
        act_row = QHBoxLayout()
        self._preview_btn = QPushButton("Build Preview Plan (Dry-Run)")
        self._preview_btn.setObjectName("primaryBtn")
        self._preview_btn.clicked.connect(self._build_preview)
        self._dry_log_btn = QPushButton("Record Dry-Run Log")
        self._dry_log_btn.clicked.connect(lambda: self._execute(dry_run=True))
        self._export_btn = QPushButton("Execute Verified Export")
        self._export_btn.clicked.connect(lambda: self._execute(dry_run=False))
        self._summary_lbl = QLabel("No plan generated yet.")
        self._summary_lbl.setObjectName("pageSubtitle")
        act_row.addWidget(self._preview_btn)
        act_row.addWidget(self._dry_log_btn)
        act_row.addWidget(self._export_btn)
        act_row.addWidget(self._summary_lbl, 1)
        layout.addLayout(act_row)

        self.job_bar = JobControlBar()
        self.job_bar.pause_clicked.connect(pause_job)
        self.job_bar.cancel_clicked.connect(cancel_job)
        layout.addWidget(self.job_bar)

        self._model = ExportPlanTableModel()
        self._table = QTableView()
        self._table.setModel(self._model)
        self._table.setAlternatingRowColors(True)
        self._table.verticalHeader().setVisible(False)
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.setColumnWidth(0, 120)
        self._table.setColumnWidth(1, 280)
        self._table.setColumnWidth(2, 320)
        layout.addWidget(self._table, 1)

    def _browse_dest(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Export Destination Folder")
        if folder:
            self._dest_edit.setText(folder)

    def _persist_options(self) -> str:
        dest = self._dest_edit.text().strip()
        self._config.default_destination = dest
        self._config.default_folder_strategy = str(self._strategy_combo.currentData())
        self._config.default_naming_template = (
            self._tmpl_edit.text().strip() or "{screen}{device}_{date}_{orig}"
        )
        self._config.skip_exact_duplicates = self._skip_dups_chk.isChecked()
        self._config.split_screenshots = self._split_shots_chk.isChecked()
        self._config.split_videos = self._split_vids_chk.isChecked()
        self._config.write_xmp_sidecars = self._xmp_chk.isChecked()
        self._config.embed_xmp_tags = self._embed_xmp_chk.isChecked()
        self._config.preserve_timestamps = self._ts_chk.isChecked()
        self._config.use_capture_date_for_timestamps = self._cap_ts_chk.isChecked()
        save_config(self._config)
        return dest

    def _build_preview(self) -> None:
        dest = self._persist_options()
        if not dest:
            QMessageBox.information(self, "Destination Required", "Choose a destination folder first.")
            return
        exporter = SafeExporter(self._db, self._plugin)
        strat = str(self._strategy_combo.currentData())
        tmpl = self._config.default_naming_template

        def task(_pause, _cancel, progress):
            progress_msg = "Computing dry-run export plan..."
            from src.core.threading_utils import ProgressSnapshot

            progress(ProgressSnapshot(stage="plan", current=0, total=0, message=progress_msg))
            return exporter.build_export_plan(
                Path(dest),
                strategy_name=strat,
                naming_template=tmpl,
                skip_exact_duplicates=self._config.skip_exact_duplicates,
                split_screenshots=self._config.split_screenshots,
                split_videos=self._config.split_videos,
                warn_path_length=self._config.warn_path_length,
                max_path_length=self._config.max_path_length,
                max_filename_length=self._config.max_filename_length,
            )

        self._start_job("Build Export Plan", task, self.job_bar, self._on_plan_ready)

    def _on_plan_ready(self, plan: object) -> None:
        if not isinstance(plan, list):
            return
        self._current_plan = plan
        self._model.set_items(plan)
        to_copy = sum(1 for i in plan if i.collision_action in {"copy", "rename_suffix"})
        skipped = sum(1 for i in plan if i.collision_action in {"skip_duplicate", "skip_identical"})
        collisions = sum(1 for i in plan if i.collision_action == "rename_suffix")
        warnings = sum(1 for i in plan if i.path_warning or i.truncated)
        self._summary_lbl.setText(
            f"Plan: {to_copy:,} copy · {skipped:,} skip · {collisions:,} renamed · {warnings:,} long-path flags"
        )

    def _execute(self, *, dry_run: bool) -> None:
        dest = self._persist_options()
        if not dest or not self._current_plan:
            QMessageBox.information(self, "Build Plan First", "Click 'Build Preview Plan (Dry-Run)' first.")
            return
        if not dry_run:
            to_copy = sum(1 for i in self._current_plan if i.collision_action in {"copy", "rename_suffix"})
            ans = QMessageBox.question(
                self,
                "Confirm Verified Copy Export",
                f"Copy {to_copy:,} verified file(s) to:\n{dest}\n\n"
                "Sources will remain untouched (READ-ONLY). Every copied file is BLAKE3-verified before rename.",
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        exporter = SafeExporter(self._db, self._plugin)
        plan_snapshot = list(self._current_plan)
        strat = str(self._strategy_combo.currentData())
        tmpl = self._config.default_naming_template

        def task(pause, cancel, progress):
            return exporter.execute_export(
                plan_snapshot,
                Path(dest),
                strategy_name=strat,
                naming_template=tmpl,
                dry_run=dry_run,
                write_xmp_sidecars=self._config.write_xmp_sidecars,
                embed_xmp_tags=self._config.embed_xmp_tags,
                preserve_timestamps=self._config.preserve_timestamps,
                use_capture_date_for_timestamps=self._config.use_capture_date_for_timestamps,
                disk_space_margin_bytes=self._config.disk_space_margin_mb * 1024 * 1024,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        label = "Dry-Run Log" if dry_run else "Verified Copy Export"
        self._start_job(label, task, self.job_bar, lambda _r: self._on_data_changed())

    def set_busy(self, busy: bool) -> None:
        for b in (self._preview_btn, self._dry_log_btn, self._export_btn):
            b.setEnabled(not busy)
