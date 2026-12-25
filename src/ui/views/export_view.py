"""Dry-run preview (lazy destination Folder Tree + flat table) and resumable verified export."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableView,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, save_config
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.paths import to_display_path
from src.core.plugin_base import ExportPlanItem
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.models import ExportPlanTableModel, format_bytes
from src.ui.widgets.common import JobControlBar

_LAZY_ROLE = Qt.ItemDataRole.UserRole
_PATH_KEY_ROLE = Qt.ItemDataRole.UserRole + 1
_DUMMY_MARKER = "__lazy_placeholder__"


class _FolderNodeData:
    """Compact folder roll-up structure for instant 50,000+ item lazy tree rendering."""

    __slots__ = ("name", "rel_key", "subfolders", "files", "file_count", "total_bytes")

    def __init__(self, name: str, rel_key: str) -> None:
        self.name = name
        self.rel_key = rel_key
        self.subfolders: dict[str, _FolderNodeData] = {}
        self.files: list[ExportPlanItem] = []
        self.file_count = 0
        self.total_bytes = 0


def build_export_tree_index(
    plan: list[ExportPlanItem],
    destination_root: str,
    *,
    filter_text: str = "",
) -> _FolderNodeData:
    """Aggregate planned export items into a compact in-memory folder tree index.

    Normalizes mixed Windows slash styles (e.g., ``H:/test`` vs ``H:\\test``) using
    ``os.path.normpath`` and ``relative_to()`` so nested bucket folders never collapse flat.
    """
    import os

    clean_root = os.path.normpath(to_display_path(destination_root)) if destination_root else ""
    root_path_obj = Path(clean_root) if clean_root else Path("Export")
    root_label = root_path_obj.name or str(root_path_obj)
    root = _FolderNodeData(root_label, "")
    root_normcase = os.path.normcase(clean_root).rstrip("\\/")
    flt = filter_text.strip().lower()

    for item in plan:
        if item.collision_action in {"skip_duplicate", "skip_identical"}:
            continue
        if not item.destination_path:
            continue
        if flt:
            src_low = item.source_path.lower()
            dst_low = item.destination_path.lower()
            dev_low = ((item.metadata.normalized_device if item.metadata else None) or "").lower()
            if flt not in src_low and flt not in dst_low and flt not in dev_low:
                continue

        clean_dest = os.path.normpath(to_display_path(item.destination_path))
        parts: list[str] = []
        if clean_root:
            try:
                rel_obj = Path(clean_dest).relative_to(root_path_obj)
                parts = [p for p in rel_obj.parts if p not in ("", ".")]
            except ValueError:
                dest_normcase = os.path.normcase(clean_dest)
                prefix = root_normcase + os.sep
                if root_normcase and dest_normcase.startswith(prefix):
                    rel_str = clean_dest[len(root_normcase) + 1 :]
                    parts = [p for p in Path(rel_str).parts if p not in ("", ".")]
        if not parts:
            parts = [Path(clean_dest).name]
        folder_parts = parts[:-1]

        node = root
        node.file_count += 1
        node.total_bytes += item.source_size
        running_key = ""
        for part in folder_parts:
            running_key = f"{running_key}/{part}" if running_key else part
            child = node.subfolders.get(part)
            if child is None:
                child = _FolderNodeData(part, running_key)
                node.subfolders[part] = child
            node = child
            node.file_count += 1
            node.total_bytes += item.source_size
        node.files.append(item)

    return root


class ExportView(QWidget):
    """Strategy selector, lazy destination Folder Tree preview, and resumable verified exporter."""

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
        self._tree_nodes: dict[str, _FolderNodeData] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QLabel("Preview & Export")
        title.setObjectName("pageTitle")
        sub = QLabel(
            "Copy-only verified export: writes to .mvtmp, verifies full BLAKE3 hash, embeds XMP (sidecar fallback for AVI/MKV/RAW), and restores Win32 timestamps."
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
        self._dest_edit.setToolTip("Organized copies are written here. Must be outside every source folder.")
        browse_btn = QPushButton("Browse...")
        browse_btn.setToolTip("Pick an output folder for your organized media copies.")
        browse_btn.clicked.connect(self._browse_dest)
        dest_row.addWidget(self._dest_edit, 1)
        dest_row.addWidget(browse_btn)
        cl.addLayout(dest_row)

        strat_row = QHBoxLayout()
        strat_row.addWidget(QLabel("Folder layout:"))
        self._strategy_combo = QComboBox()
        self._strategy_combo.setToolTip("Choose how exported files are grouped into Year/Month or category folders.")
        for strat in self._plugin.list_folder_strategies():
            self._strategy_combo.addItem(f"{strat.description}", strat.name)
            if strat.name == self._config.default_folder_strategy:
                self._strategy_combo.setCurrentIndex(self._strategy_combo.count() - 1)
        strat_row.addWidget(self._strategy_combo, 1)

        strat_row.addSpacing(10)
        strat_row.addWidget(QLabel("Filename format:"))
        self._tmpl_edit = QLineEdit(self._config.default_naming_template)
        self._tmpl_edit.setToolTip(
            "Naming pattern for exported copies. Tokens: {screen}, {device}, {date}, {year}, {month}, {day}, {orig}, {category}, {event}."
        )
        strat_row.addWidget(self._tmpl_edit, 1)
        cl.addLayout(strat_row)

        opt_grid = QGridLayout()
        opt_grid.setHorizontalSpacing(18)
        opt_grid.setVerticalSpacing(6)
        self._skip_dups_chk = QCheckBox("Skip exact duplicate files")
        self._skip_dups_chk.setChecked(self._config.skip_exact_duplicates)
        self._skip_dups_chk.setToolTip(
            "Copy only one keeper when identical files appear in multiple folders (uses BLAKE3 hash). Originals stay untouched."
        )
        self._resume_chk = QCheckBox("Resume export (skip files already copied)")
        self._resume_chk.setChecked(self._config.resume_export_skip_verified)
        self._resume_chk.setToolTip(
            "If a large export stopped halfway, skip files already verified in the destination folder."
        )
        self._split_shots_chk = QCheckBox("Separate Screenshots folder")
        self._split_shots_chk.setChecked(self._config.split_screenshots)
        self._split_shots_chk.setToolTip("Place screenshots into their own Screenshots/ subfolder.")
        self._split_vids_chk = QCheckBox("Separate Videos folder")
        self._split_vids_chk.setChecked(self._config.split_videos)
        self._split_vids_chk.setToolTip("Unchecked keeps photos and videos from the same day/trip together in Camera_Roll.")
        self._embed_xmp_chk = QCheckBox("Save original name && tags inside exported files")
        self._embed_xmp_chk.setChecked(self._config.embed_xmp_tags)
        self._embed_xmp_chk.setToolTip(
            "Embeds Title, Tags, Comments & original filename inside exported JPEG/TIFF/MP4/MOV copies (uses ExifTool XMP + Windows Explorer Details; auto .xmp sidecar fallback for AVI/MKV/RAW)."
        )
        self._write_ai_xmp_chk = QCheckBox("Include AI summary, tags && event in exported files")
        self._write_ai_xmp_chk.setChecked(self._config.write_ai_xmp)
        self._write_ai_xmp_chk.setToolTip(
            "Writes AI summary, tags & event strictly to exported copies (original taken dates are never changed)."
        )
        self._raw_sidecar_chk = QCheckBox("Use .xmp sidecar for RAW photos")
        self._raw_sidecar_chk.setChecked(self._config.sidecar_for_raw)
        self._raw_sidecar_chk.setToolTip("Writes companion .xmp sidecar files for RAW formats instead of modifying RAW binaries.")
        self._xmp_chk = QCheckBox("Force .xmp sidecars for all files")
        self._xmp_chk.setChecked(self._config.write_xmp_sidecars)
        self._xmp_chk.setToolTip("Always create a separate .xmp metadata file beside every exported item.")
        self._ts_chk = QCheckBox("Keep original Created && Modified dates")
        self._ts_chk.setChecked(self._config.preserve_timestamps)
        self._ts_chk.setToolTip("Restores Windows Creation, Modified, and Accessed dates on exported copies (Win32 SetFileTime).")
        self._cap_ts_chk = QCheckBox("Set file dates to photo taken date")
        self._cap_ts_chk.setChecked(self._config.use_capture_date_for_timestamps)
        self._cap_ts_chk.setToolTip("When checked, sets exported file dates to EXIF capture date instead of original filesystem dates.")

        opt_grid.addWidget(self._skip_dups_chk, 0, 0)
        opt_grid.addWidget(self._resume_chk, 0, 1)
        opt_grid.addWidget(self._split_shots_chk, 0, 2)
        opt_grid.addWidget(self._split_vids_chk, 1, 2)
        opt_grid.addWidget(self._embed_xmp_chk, 1, 0)
        opt_grid.addWidget(self._write_ai_xmp_chk, 1, 1)
        opt_grid.addWidget(self._raw_sidecar_chk, 2, 0)
        opt_grid.addWidget(self._xmp_chk, 2, 1)
        opt_grid.addWidget(self._ts_chk, 2, 2)
        opt_grid.addWidget(self._cap_ts_chk, 3, 0)
        cl.addLayout(opt_grid)

        tag_note = QLabel(
            "Tip: JPEG/TIFF & MP4/MOV tags appear directly in Windows Explorer → Properties → Details (Title, Tags, Comments). "
            "RAW, PNG & HEIC tags are preserved in universal XMP/sidecars readable by Lightroom, digiKam, Immich, and ExifTool."
        )
        tag_note.setObjectName("pageSubtitle")
        tag_note.setWordWrap(True)
        cl.addWidget(tag_note)
        layout.addWidget(card)

        # Actions
        act_row = QHBoxLayout()
        self._preview_btn = QPushButton("Preview Organized Folders")
        self._preview_btn.setObjectName("primaryBtn")
        self._preview_btn.setToolTip("Build a safe dry-run preview of folders and filenames without copying any files.")
        self._preview_btn.clicked.connect(self._build_preview)
        self._dry_log_btn = QPushButton("Save Dry-Run Log")
        self._dry_log_btn.setToolTip("Record the planned export actions to history without copying files.")
        self._dry_log_btn.clicked.connect(lambda: self._execute(dry_run=True))
        self._export_btn = QPushButton("Copy Files to Destination")
        self._export_btn.setToolTip("Copy files into destination (sources stay read-only), verify BLAKE3 hash, write tags, and restore dates.")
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

        # Tabbed Preview: Folder Tree Preview (default) + Flat File Table
        self._tabs = QTabWidget()

        tree_container = QWidget()
        tv = QVBoxLayout(tree_container)
        tv.setContentsMargins(8, 8, 8, 8)
        tv.setSpacing(6)
        tree_bar = QHBoxLayout()
        self._tree_filter = QLineEdit()
        self._tree_filter.setPlaceholderText("Filter tree by folder, device, or filename...")
        self._tree_filter.textChanged.connect(self._rebuild_tree)
        expand_btn = QPushButton("Expand All")
        expand_btn.setToolTip("Expand preview folders (expands top levels on huge 5,000+ item plans).")
        expand_btn.clicked.connect(self._expand_all_tree)
        collapse_btn = QPushButton("Collapse All")
        collapse_btn.setToolTip("Collapse all folder tree nodes.")
        collapse_btn.clicked.connect(lambda: self._tree.collapseAll())
        tree_bar.addWidget(self._tree_filter, 1)
        tree_bar.addWidget(expand_btn)
        tree_bar.addWidget(collapse_btn)
        tv.addLayout(tree_bar)

        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Destination Folder / Planned File", "Stats / Original Source"])
        self._tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self._tree.setColumnWidth(1, 300)
        self._tree.setAlternatingRowColors(True)
        self._tree.itemExpanded.connect(self._on_tree_item_expanded)
        tv.addWidget(self._tree, 1)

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

        self._tabs.addTab(tree_container, "Folder Tree Preview")
        self._tabs.addTab(self._table, "Flat File Table")
        layout.addWidget(self._tabs, 1)

    def clear_plan(self) -> None:
        """Clear in-memory preview state (called after catalog/export reset)."""
        self._current_plan = []
        self._tree_nodes.clear()
        self._tree.clear()
        self._model.set_items([])
        self._summary_lbl.setText("No plan generated yet.")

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
        self._config.resume_export_skip_verified = self._resume_chk.isChecked()
        self._config.split_screenshots = self._split_shots_chk.isChecked()
        self._config.split_videos = self._split_vids_chk.isChecked()
        self._config.embed_xmp_tags = self._embed_xmp_chk.isChecked()
        self._config.write_ai_xmp = self._write_ai_xmp_chk.isChecked()
        self._config.sidecar_for_raw = self._raw_sidecar_chk.isChecked()
        self._config.write_xmp_sidecars = self._xmp_chk.isChecked()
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

        def task(pause, cancel, progress):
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
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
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
        total_bytes = sum(i.source_size for i in plan if i.collision_action in {"copy", "rename_suffix"})
        self._summary_lbl.setText(
            f"Plan: {to_copy:,} copy ({format_bytes(total_bytes)}) · {skipped:,} skip · "
            f"{collisions:,} renamed · {warnings:,} long-path"
        )
        self._rebuild_tree()
        self.job_bar.reset_idle(f"Plan ready ({len(plan):,} files evaluated)")

    def _rebuild_tree(self) -> None:
        self._tree.clear()
        self._tree_nodes.clear()
        if not self._current_plan:
            return
        dest = self._dest_edit.text().strip() or self._config.default_destination or "Export"
        root_data = build_export_tree_index(
            self._current_plan, dest, filter_text=self._tree_filter.text()
        )
        root_item = self._make_folder_item(root_data)
        self._tree.addTopLevelItem(root_item)
        root_item.setExpanded(True)

    def _make_folder_item(self, node: _FolderNodeData) -> QTreeWidgetItem:
        stats = f"{node.file_count:,} file(s) · {format_bytes(node.total_bytes)}"
        item = QTreeWidgetItem([node.name, stats])
        item.setData(0, _PATH_KEY_ROLE, node.rel_key)
        item.setData(0, _LAZY_ROLE, True)
        self._tree_nodes[node.rel_key] = node
        if node.subfolders or node.files:
            item.addChild(QTreeWidgetItem([_DUMMY_MARKER, ""]))
        return item

    def _on_tree_item_expanded(self, item: QTreeWidgetItem) -> None:
        if not item.data(0, _LAZY_ROLE):
            return
        item.setData(0, _LAZY_ROLE, False)
        item.takeChildren()
        rel_key = str(item.data(0, _PATH_KEY_ROLE) or "")
        node = self._tree_nodes.get(rel_key)
        if node is None:
            return
        for name in sorted(node.subfolders.keys(), key=str.lower):
            item.addChild(self._make_folder_item(node.subfolders[name]))
        for file_item in sorted(node.files, key=lambda f: f.destination_path.lower()):
            leaf_name = Path(file_item.destination_path).name
            orig_name = Path(file_item.source_path).name
            leaf = QTreeWidgetItem(
                [leaf_name, f"{format_bytes(file_item.source_size)} · src: {orig_name}"]
            )
            leaf.setToolTip(0, file_item.destination_path)
            leaf.setToolTip(1, file_item.source_path)
            item.addChild(leaf)

    def _expand_all_tree(self) -> None:
        # Guard against freezing UI on massive trees: expand folder levels (or all when modest).
        if len(self._current_plan) > 5000:
            self._tree.expandToDepth(2)
            return
        stack = [self._tree.topLevelItem(i) for i in range(self._tree.topLevelItemCount())]
        while stack:
            current = stack.pop()
            if current is None:
                continue
            current.setExpanded(True)
            for idx in range(current.childCount()):
                stack.append(current.child(idx))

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
                write_ai_xmp=self._config.write_ai_xmp,
                sidecar_for_raw=self._config.sidecar_for_raw,
                resume_skip_verified=self._config.resume_export_skip_verified,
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
