"""Efficient Qt QAbstractTableModel implementations for MediaVault review tables."""

from __future__ import annotations

import json
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor

from src.core.plugin_base import ExportPlanItem


def format_bytes(num_bytes: int) -> str:
    """Format byte count into human-readable units."""
    val = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TiB"


def format_location(row: dict[str, Any]) -> str:
    """Format resolved offline geolocation into a concise readable string."""
    parts: list[str] = []
    for key in ("location_place", "location_city", "location_state", "location_country"):
        val = str(row.get(key) or "").strip()
        if val and val not in parts:
            parts.append(val)
    return ", ".join(parts)


class CatalogTableModel(QAbstractTableModel):
    """Virtualized model backing the Library Catalog review table."""

    HEADERS = (
        "File Name",
        "Category",
        "Copies",
        "Size",
        "Capture Date",
        "Date Source",
        "Device",
        "Location",
        "Resolution",
        "Screenshot",
        "AI Tags / Caption",
        "Junk Reason",
    )

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self._rows: list[dict[str, Any]] = list(rows or [])

    def set_rows(self, rows: list[dict[str, Any]]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row_idx: int) -> dict[str, Any] | None:
        if 0 <= row_idx < len(self._rows):
            return self._rows[row_idx]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        row = self._rows[index.row()]
        col = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return row.get("file_name", "")
            if col == 1:
                return str(row.get("category", "")).upper()
            if col == 2:
                return str(int(row.get("copy_count") or 1))
            if col == 3:
                return format_bytes(int(row.get("file_size") or 0))
            if col == 4:
                return (row.get("capture_date") or "Unknown")[:19].replace("T", " ")
            if col == 5:
                src = row.get("date_source") or "none"
                conf = row.get("date_confidence") or "none"
                return f"{src} ({conf})"
            if col == 6:
                return row.get("normalized_device") or "Unknown"
            if col == 7:
                return format_location(row) or "—"
            if col == 8:
                w, h = row.get("width"), row.get("height")
                return f"{w}×{h}" if w and h else "—"
            if col == 9:
                if row.get("is_screenshot"):
                    return f"Yes ({float(row.get('screenshot_score') or 0):.2f})"
                return "No"
            if col == 10:
                cap = row.get("ai_caption") or ""
                tags_raw = row.get("ai_tags_json") or "[]"
                try:
                    tags = json.loads(tags_raw)
                except ValueError:
                    tags = []
                if tags:
                    return f"{', '.join(tags[:4])} — {cap}" if cap else ", ".join(tags[:4])
                return cap
            if col == 11:
                if row.get("is_junk"):
                    return str(row.get("junk_reason") or "junk")
                return ""

        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 2 and int(row.get("copy_count") or 1) > 1:
                return QColor("#2563EB")
            if col == 9 and row.get("is_screenshot"):
                return QColor("#D97706")
            if col == 11 and row.get("is_junk"):
                return QColor("#DC2626")
            if col == 5 and row.get("date_confidence") == "low":
                return QColor("#D97706")
            if col == 5 and row.get("date_confidence") == "high":
                return QColor("#059669")

        if role == Qt.ItemDataRole.ToolTipRole and col == 0:
            return row.get("abs_path", "")
        return None


class ExportPlanTableModel(QAbstractTableModel):
    """Model displaying dry-run preview source -> destination mappings and alerts."""

    HEADERS = ("Action", "Source File", "Planned Destination", "Size", "Path Check", "Note")

    def __init__(self, items: list[ExportPlanItem] | None = None) -> None:
        super().__init__()
        self._items: list[ExportPlanItem] = list(items or [])

    def set_items(self, items: list[ExportPlanItem]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def items(self) -> list[ExportPlanItem]:
        return list(self._items)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._items)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        item = self._items[index.row()]
        col = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                if item.collision_action in {"MOVE", "RENAME", "RECYCLE JUNK", "UNCHANGED"}:
                    return item.collision_action
                return item.collision_action.replace("_", " ").title()
            if col == 1:
                return item.source_path
            if col == 2:
                return item.destination_path or "—"
            if col == 3:
                return format_bytes(item.source_size)
            if col == 4:
                if item.truncated:
                    return f"Truncated ({len(item.destination_path)} chars)"
                if item.path_warning:
                    return f"Long ({len(item.destination_path)} chars)"
                return "OK"
            if col == 5:
                return item.reason

        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 0:
                if item.collision_action in {"copy", "MOVE"}:
                    return QColor("#059669") if item.collision_action == "copy" else QColor("#2563EB")
                if item.collision_action in {"rename_suffix", "RENAME"}:
                    return QColor("#D97706")
                if item.collision_action == "RECYCLE JUNK":
                    return QColor("#DC2626")
                return QColor("#64748B")
            if col == 4 and (item.path_warning or item.truncated):
                return QColor("#DC2626")
        return None


class DictTableModel(QAbstractTableModel):
    """Lightweight table model for histories and AI enrichment summaries."""

    def __init__(self, columns: list[tuple[str, str]]) -> None:
        super().__init__()
        self._columns = columns  # [(key, header), ...]
        self._rows: list[dict[str, Any]] = []

    def set_rows(self, rows: list[dict[str, Any]]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._columns)

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self._columns[section][1]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            key = self._columns[index.column()][0]
            val = self._rows[index.row()].get(key)
            return "" if val is None else str(val)
        if role == Qt.ItemDataRole.ToolTipRole:
            key = self._columns[index.column()][0]
            row = self._rows[index.row()]
            if key == "sample_file" and row.get("sample_path"):
                return str(row["sample_path"])
            val = row.get(key)
            if val:
                return str(val)
        return None
