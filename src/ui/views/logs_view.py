"""Live log console, export audit history, and SQLite maintenance view."""

from __future__ import annotations

import os
from collections import deque

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig
from src.core.database import DatabaseManager
from src.ui.models import DictTableModel
from src.ui.workers import AsyncQueryLoader


class LogsView(QWidget):
    """Displays live color-safe logs, export history, and DB maintenance controls."""

    def __init__(
        self,
        db: DatabaseManager,
        config: AppConfig,
        *,
        query_pool: QThreadPool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._buffer: deque[tuple[str, str]] = deque(maxlen=2500)
        self._query_pool = query_pool or QThreadPool(self)
        self._refresh_req_id = 0
        self._active_loaders: set[AsyncQueryLoader] = set()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QLabel("Logs & History")
        title.setObjectName("pageTitle")
        layout.addWidget(title)

        bar = QHBoxLayout()
        self._level_combo = QComboBox()
        self._level_combo.addItems(["ALL", "INFO", "WARNING", "ERROR"])
        self._level_combo.currentTextChanged.connect(self._render_logs)
        self._filter_edit = QLineEdit()
        self._filter_edit.setPlaceholderText("Filter log lines...")
        self._filter_edit.textChanged.connect(self._render_logs)
        open_btn = QPushButton("Open Log Folder")
        open_btn.setToolTip("Open the folder containing mediavault.log and crash.log.")
        open_btn.clicked.connect(self._open_log_folder)
        clear_btn = QPushButton("Clear View")
        clear_btn.setToolTip("Clear only this on-screen log console; log files on disk are kept.")
        clear_btn.clicked.connect(self._clear_logs)
        bar.addWidget(QLabel("Level:"))
        bar.addWidget(self._level_combo)
        bar.addWidget(self._filter_edit, 1)
        bar.addWidget(open_btn)
        bar.addWidget(clear_btn)
        layout.addLayout(bar)

        self._console = QPlainTextEdit()
        self._console.setObjectName("logConsole")
        self._console.setReadOnly(True)
        layout.addWidget(self._console, 2)

        hist_row = QHBoxLayout()
        hlbl = QLabel("Export Run History")
        hlbl.setObjectName("sectionTitle")
        hist_row.addWidget(hlbl)
        self._refresh_lbl = QLabel("")
        self._refresh_lbl.setObjectName("pageSubtitle")
        hist_row.addWidget(self._refresh_lbl)
        hist_row.addStretch(1)
        vacuum_btn = QPushButton("Optimize Database (VACUUM)")
        vacuum_btn.setToolTip("Compact the local SQLite catalog database and truncate WAL journal frames.")
        vacuum_btn.clicked.connect(self._vacuum)
        hist_row.addWidget(vacuum_btn)
        layout.addLayout(hist_row)

        self._hist_model = DictTableModel(
            [
                ("id", "#"),
                ("status", "Status"),
                ("is_dry_run", "Dry Run"),
                ("strategy_name", "Strategy"),
                ("destination_root", "Destination"),
                ("copied_count", "Copied"),
                ("skipped_count", "Skipped"),
                ("conflict_count", "Renamed"),
                ("error_count", "Errors"),
                ("started_at", "Started"),
            ]
        )
        self._hist_table = QTableView()
        self._hist_table.setModel(self._hist_model)
        self._hist_table.setAlternatingRowColors(True)
        self._hist_table.verticalHeader().setVisible(False)
        self._hist_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._hist_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self._hist_table, 1)

        self.refresh()

    def append_log(self, level: str, line: str) -> None:
        self._buffer.append((level, line))
        if self._matches(level, line):
            self._console.appendPlainText(line)

    def _matches(self, level: str, line: str) -> bool:
        min_lvl = self._level_combo.currentText()
        if min_lvl == "WARNING" and level not in {"WARNING", "ERROR", "CRITICAL"}:
            return False
        if min_lvl == "ERROR" and level not in {"ERROR", "CRITICAL"}:
            return False
        if min_lvl == "INFO" and level == "DEBUG":
            return False
        flt = self._filter_edit.text().strip().lower()
        return not flt or flt in line.lower()

    def _render_logs(self) -> None:
        lines = [line for lvl, line in self._buffer if self._matches(lvl, line)]
        self._console.setPlainText("\n".join(lines))

    def _clear_logs(self) -> None:
        self._buffer.clear()
        self._console.clear()

    def _open_log_folder(self) -> None:
        log_dir = self._config.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(log_dir))  # type: ignore[attr-defined]

    def _vacuum(self) -> None:
        self._db.vacuum_and_checkpoint()
        QMessageBox.information(self, "Database Optimized", "SQLite WAL checkpoint and VACUUM completed.")

    def refresh(self) -> None:
        self._refresh_req_id += 1
        req_id = self._refresh_req_id
        self._refresh_lbl.setText("Refreshing...")
        loader = AsyncQueryLoader(req_id, lambda: self._db.list_export_runs(30))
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
        self._hist_model.set_rows(rows)
