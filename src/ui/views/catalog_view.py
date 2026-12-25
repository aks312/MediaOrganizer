"""Paginated, filterable Library Catalog view with on-demand metadata JSON and overrides."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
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

from src.core.config import AppConfig
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.plugin_base import DomainPlugin
from src.ui.models import CatalogTableModel
from src.ui.widgets.common import PreviewPane

DEFAULT_PAGE_SIZE = 250


class CatalogView(QWidget):
    """Filterable, paginated catalog browser with side-by-side preview & manual overrides."""

    def __init__(
        self,
        db: DatabaseManager,
        thread_pool: QThreadPool,
        *,
        config: AppConfig | None = None,
        plugin: DomainPlugin | None = None,
        on_data_changed: Callable[[], None] | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._plugin = plugin
        self._on_data_changed = on_data_changed
        self._page_size = max(10, page_size)
        self._page_index = 0
        self._total_count = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        header = QHBoxLayout()
        tbox = QVBoxLayout()
        title = QLabel("Library Catalog")
        title.setObjectName("pageTitle")
        self._count_lbl = QLabel("0 items")
        self._count_lbl.setObjectName("pageSubtitle")
        tbox.addWidget(title)
        tbox.addWidget(self._count_lbl)
        header.addLayout(tbox, 1)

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
        self._search.textChanged.connect(self._reset_and_refresh)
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

        self._junk_chk = QCheckBox("Show junk")
        self._junk_chk.setToolTip("Include temp, cache, OS clutter, and manually excluded junk items.")
        self._junk_chk.toggled.connect(self._reset_and_refresh)
        filt.addWidget(self._junk_chk)
        layout.addLayout(filt)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._model = CatalogTableModel()
        self._table = QTableView()
        self._table.setModel(self._model)
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.setColumnWidth(0, 220)
        self._table.setColumnWidth(3, 140)
        self._table.setColumnWidth(5, 160)
        self._table.selectionModel().currentRowChanged.connect(self._on_row_selected)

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
        current = self._dev_combo.currentText()
        self._dev_combo.blockSignals(True)
        self._dev_combo.clear()
        self._dev_combo.addItem("All Devices")
        for dev in self._db.list_distinct_devices():
            self._dev_combo.addItem(dev)
        idx = self._dev_combo.findText(current)
        if idx >= 0:
            self._dev_combo.setCurrentIndex(idx)
        self._dev_combo.blockSignals(False)

    def refresh(self) -> None:
        dev = self._dev_combo.currentText()
        kwargs = {
            "search": self._search.text(),
            "category": self._cat_combo.currentText(),
            "include_junk": self._junk_chk.isChecked(),
            "only_screenshots": self._shot_chk.isChecked(),
            "only_duplicates": self._dup_chk.isChecked(),
            "only_unique": not self._show_copies_chk.isChecked(),
            "device": "" if dev == "All Devices" else dev,
        }
        self._total_count = self._db.count_catalog(**kwargs)
        total_pages = max(1, (self._total_count + self._page_size - 1) // self._page_size)
        self._page_index = min(self._page_index, total_pages - 1)
        rows = self._db.query_catalog(
            **kwargs,
            limit=self._page_size,
            offset=self._page_index * self._page_size,
        )
        self._model.set_rows(rows)
        self._count_lbl.setText(
            f"Showing {len(rows):,} of {self._total_count:,} matching item(s) (page size {self._page_size})"
        )
        self._page_lbl.setText(f"Page {self._page_index + 1} / {total_pages}")
        self._prev_btn.setEnabled(self._page_index > 0)
        self._next_btn.setEnabled(self._page_index + 1 < total_pages)

    def recalculate_planned_paths(self) -> None:
        """Recompute ``export_bucket`` and ``planned_export_path`` after manual overrides."""
        if self._plugin is None or self._config is None:
            return
        dest_root = Path(self._config.default_destination or "D:/MediaVaultExport")
        exporter = SafeExporter(self._db, self._plugin)
        with contextlib.suppress(ValueError):
            exporter.build_export_plan(
                dest_root,
                strategy_name=self._config.default_folder_strategy,
                naming_template=self._config.default_naming_template,
                skip_exact_duplicates=self._config.skip_exact_duplicates,
                split_screenshots=self._config.split_screenshots,
                split_videos=self._config.split_videos,
                warn_path_length=self._config.warn_path_length,
                max_path_length=self._config.max_path_length,
                max_filename_length=self._config.max_filename_length,
                persist_planned_paths=True,
            )

    def _handle_override_saved(self, file_id: int) -> None:
        self.recalculate_planned_paths()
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
