"""Dry-run preview (lazy destination Folder Tree + flat table) and resumable verified export."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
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
from src.core.rearranger import DestinationRearranger, SyncPlan, SyncSummary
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
        self._targets: list[dict[str, object]] = []
        self._selected_source_ids: list[int] | None = None
        self._selected_target_kind: str = "default"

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

        target_row = QHBoxLayout()
        target_row.addWidget(QLabel("Export target:"))
        self._target_combo = QComboBox()
        self._target_combo.setMinimumWidth(300)
        self._target_combo.setToolTip(
            "Choose the Default Destination or any custom per-source destination configured in Scan & Sources. "
            "Each target deduplicates independently so shared photos copy cleanly to both destinations."
        )
        self._target_combo.currentIndexChanged.connect(self._on_target_changed)
        target_row.addWidget(self._target_combo, 1)
        cl.addLayout(target_row)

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
        self._strategy_tooltips: dict[str, str] = {}
        for strat in self._plugin.list_folder_strategies():
            tip = str(getattr(strat, "tooltip", "") or strat.description)
            self._strategy_tooltips[strat.name] = tip
            idx = self._strategy_combo.count()
            self._strategy_combo.addItem(f"{strat.description}", strat.name)
            self._strategy_combo.setItemData(idx, tip, Qt.ItemDataRole.ToolTipRole)
            if strat.name == self._config.default_folder_strategy:
                self._strategy_combo.setCurrentIndex(idx)
        self._strategy_combo.currentIndexChanged.connect(self._update_strategy_tooltip)
        self._update_strategy_tooltip()
        strat_row.addWidget(self._strategy_combo, 2)

        strat_row.addSpacing(10)
        strat_row.addWidget(QLabel("Device grouping:"))
        self._platform_combo = QComboBox()
        self._platform_combo.addItem("Direct to Device (No platform folder)", False)
        self._platform_combo.addItem("Group by Platform (Android / iOS / Camera / PC)", True)
        self._platform_combo.setCurrentIndex(1 if self._config.group_by_platform else 0)
        self._platform_combo.setToolTip(
            "When 'Group by Platform' is selected on a device-based folder layout, inserts "
            "Android, iOS, Camera, PC, Action_Cam, or Drone between the top bucket and the Device folder."
        )
        strat_row.addWidget(self._platform_combo, 1)
        cl.addLayout(strat_row)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Filename format:"))
        self._tmpl_edit = QLineEdit(self._config.default_naming_template)
        self._tmpl_edit.setMinimumWidth(260)
        self._tmpl_edit.setToolTip(
            "Naming pattern for exported copies. Tokens: {screen}, {device}, {date}, {year}, {month}, {day}, {orig}, {category}, {event}."
        )
        name_row.addWidget(self._tmpl_edit, 1)
        cl.addLayout(name_row)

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
        self._rearrange_btn = QPushButton("Sync && Rearrange Destination...")
        self._rearrange_btn.setToolTip(
            "Sync catalog changes to your exported destination folder: move/rename changed folders/devices, "
            "optionally send newly-marked junk files (like .dng presets) in destination to Recycle Bin, "
            "and check newly rescued/unexported files."
        )
        self._rearrange_btn.clicked.connect(self._preview_rearrange)
        self._summary_lbl = QLabel("No plan generated yet.")
        self._summary_lbl.setObjectName("pageSubtitle")
        act_row.addWidget(self._preview_btn)
        act_row.addWidget(self._dry_log_btn)
        act_row.addWidget(self._export_btn)
        act_row.addWidget(self._rearrange_btn)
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
        self.refresh_targets()

    def refresh_targets(self) -> None:
        """Refresh the Export target dropdown with Default + custom per-source destinations."""
        cur_dest = str(self._target_combo.currentData() or "")
        self._targets = self._db.list_export_targets(self._config.default_destination)
        self._target_combo.blockSignals(True)
        self._target_combo.clear()
        select_idx = 0
        for idx, t in enumerate(self._targets):
            dest = str(t.get("destination") or "")
            self._target_combo.addItem(str(t["label"]), f"{t['kind']}|{dest}")
            if f"{t['kind']}|{dest}" == cur_dest:
                select_idx = idx
        if self._targets:
            self._target_combo.setCurrentIndex(select_idx)
        self._target_combo.blockSignals(False)
        self._apply_selected_target()

    def _on_target_changed(self) -> None:
        self._apply_selected_target()

    def _apply_selected_target(self) -> None:
        idx = self._target_combo.currentIndex()
        if not (0 <= idx < len(self._targets)):
            self._selected_source_ids = None
            self._selected_target_kind = "default"
            return
        t = self._targets[idx]
        self._selected_target_kind = str(t.get("kind") or "default")
        self._selected_source_ids = list(t["source_ids"]) if t.get("source_ids") is not None else None
        dest = str(t.get("destination") or "")
        if self._selected_target_kind == "custom":
            self._dest_edit.setText(dest)
            self._dest_edit.setReadOnly(True)
        else:
            self._dest_edit.setReadOnly(False)
            self._dest_edit.setText(dest or self._config.default_destination)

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

    def _update_strategy_tooltip(self) -> None:
        key = str(self._strategy_combo.currentData() or "")
        tip = self._strategy_tooltips.get(
            key, "Choose how exported files are grouped into organized destination folders."
        )
        self._strategy_combo.setToolTip(tip)

    def _persist_options(self) -> str:
        dest = self._dest_edit.text().strip()
        if self._selected_target_kind == "default":
            self._config.default_destination = dest
        self._config.default_folder_strategy = str(self._strategy_combo.currentData())
        self._config.default_naming_template = (
            self._tmpl_edit.text().strip() or "{screen}{device}_{date}_{orig}"
        )
        self._config.skip_exact_duplicates = self._skip_dups_chk.isChecked()
        self._config.resume_export_skip_verified = self._resume_chk.isChecked()
        self._config.split_screenshots = self._split_shots_chk.isChecked()
        self._config.split_videos = self._split_vids_chk.isChecked()
        self._config.group_by_platform = bool(self._platform_combo.currentData())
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
        has_custom_targets = any(t.get("kind") == "custom" for t in self._targets)
        src_ids = list(self._selected_source_ids) if (self._selected_source_ids is not None and has_custom_targets) else None

        def task(pause, cancel, progress):
            return exporter.build_export_plan(
                Path(dest),
                strategy_name=strat,
                naming_template=tmpl,
                skip_exact_duplicates=self._config.skip_exact_duplicates,
                split_screenshots=self._config.split_screenshots,
                split_videos=self._config.split_videos,
                group_by_platform=self._config.group_by_platform,
                source_folder_ids=src_ids,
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

    def _preview_rearrange(self) -> None:
        dest = self._persist_options()
        if not dest:
            QMessageBox.information(
                self, "Destination Required", "Choose your existing export destination folder first (e.g., H:\\Media)."
            )
            return
        rearranger = DestinationRearranger(self._db, self._plugin)
        strat = str(self._strategy_combo.currentData())
        tmpl = self._config.default_naming_template
        has_custom_targets = any(t.get("kind") == "custom" for t in self._targets)
        src_ids = list(self._selected_source_ids) if (self._selected_source_ids is not None and has_custom_targets) else None

        def plan_task(_pause, cancel, progress):
            return rearranger.build_sync_plan(
                Path(dest),
                strategy_name=strat,
                naming_template=tmpl,
                split_screenshots=self._config.split_screenshots,
                split_videos=self._config.split_videos,
                group_by_platform=self._config.group_by_platform,
                source_folder_ids=src_ids,
                max_path_length=self._config.max_path_length,
                max_filename_length=self._config.max_filename_length,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job("Sync & Rearrange Preview", plan_task, self.job_bar, self._on_rearrange_plan_ready)

    def _on_rearrange_plan_ready(self, res: object) -> None:
        if not isinstance(res, SyncPlan):
            return
        # Show dry-run moves, renames & Recycle-Bin junk actions inside Tree + Flat Table first.
        badge_map = {
            "move": "MOVE",
            "rename_collision": "RENAME",
            "recycle_junk": "RECYCLE JUNK",
            "unchanged": "UNCHANGED",
        }
        preview_items = [
            ExportPlanItem(
                file_id=i.file_id,
                source_path=i.old_dest_path,
                destination_path=i.new_dest_path or i.old_dest_path,
                source_size=i.file_size,
                source_hash=None,
                collision_action=badge_map.get(i.action, i.action),
                reason=i.reason,
            )
            for i in res.items
            if i.action in {"move", "rename_collision", "recycle_junk"}
        ]
        self._current_plan = preview_items
        self._model.set_items(preview_items)
        self._rebuild_tree()
        total_moves = res.move_count + res.rename_count
        self._summary_lbl.setText(
            f"Sync preview: {total_moves:,} move/rename · "
            f"{res.recycle_junk_count:,} recycle junk ({format_bytes(res.recycle_junk_bytes)}) · "
            f"{res.unchanged_count:,} unchanged · {res.unexported_eligible_count:,} new unexported"
        )
        self.job_bar.reset_idle(
            f"Sync preview ready ({total_moves:,} move, {res.recycle_junk_count:,} junk)"
        )
        if total_moves == 0 and res.recycle_junk_count == 0:
            QTimer.singleShot(
                0,
                lambda r=res: QMessageBox.information(
                    self,
                    "Destination Already In Sync",
                    f"No exported files need moving, renaming, or recycling inside {r.destination_root}.\n\n"
                    f"• Unchanged: {r.unchanged_count:,}\n"
                    f"• Missing on disk: {r.missing_count:,}\n"
                    f"• Newly eligible unexported files: {r.unexported_eligible_count:,}"
                    + (
                        "\n\nTip: Click 'Preview Organized Folders' then 'Copy Files to Destination' to copy unexported files."
                        if r.unexported_eligible_count > 0
                        else ""
                    ),
                ),
            )
            return
        QTimer.singleShot(0, lambda r=res: self._confirm_and_execute_rearrange(r))

    def _confirm_and_execute_rearrange(self, res: SyncPlan) -> None:
        total_moves = res.move_count + res.rename_count
        box = QMessageBox(self)
        box.setWindowTitle("Sync & Rearrange Destination")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(
            f"Sync catalog changes to:\n{res.destination_root}\n\n"
            f"• Move / rename in place: {total_moves:,} (collisions resolved: {res.collision_count:,})\n"
            f"• Newly-marked junk in destination: {res.recycle_junk_count:,} ({format_bytes(res.recycle_junk_bytes)})\n"
            f"• Unchanged: {res.unchanged_count:,} · Missing on disk: {res.missing_count:,}\n"
            f"• Newly eligible unexported files: {res.unexported_eligible_count:,}\n\n"
            "Source folders are NEVER touched. Moves are atomic with Win32 timestamps preserved, "
            "and junk cleanup strictly uses the Windows Recycle Bin."
        )
        recycle_chk: QCheckBox | None = None
        if res.recycle_junk_count > 0:
            recycle_chk = QCheckBox(
                f"Move newly-marked junk files in destination to Recycle Bin "
                f"({res.recycle_junk_count:,} files · {format_bytes(res.recycle_junk_bytes)})"
            )
            recycle_chk.setChecked(True)
            box.setCheckBox(recycle_chk)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        do_recycle = bool(recycle_chk.isChecked()) if recycle_chk is not None else False
        rearranger = DestinationRearranger(self._db, self._plugin)

        def exec_task(pause, cancel, progress):
            return rearranger.execute_sync_plan(
                res,
                recycle_junk=do_recycle,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job("Sync & Rearrange Destination", exec_task, self.job_bar, self._on_rearrange_done)

    def _on_rearrange_done(self, res: object) -> None:
        self._on_data_changed()
        if isinstance(res, SyncSummary):
            QMessageBox.information(
                self,
                "Destination Sync Complete",
                f"Status: {res.status}\n"
                f"• Moved/renamed: {res.moved_count:,}\n"
                f"• Junk moved to Recycle Bin: {res.recycled_junk_count:,} ({format_bytes(res.recycled_junk_bytes)})\n"
                f"• Unchanged: {res.unchanged_count:,}\n"
                f"• Missing: {res.missing_count:,}\n"
                f"• Empty folders removed: {res.empty_dirs_removed:,}\n"
                f"• Errors: {res.error_count:,}",
            )

    def set_busy(self, busy: bool) -> None:
        for b in (self._preview_btn, self._dry_log_btn, self._export_btn, self._rearrange_btn):
            b.setEnabled(not busy)
