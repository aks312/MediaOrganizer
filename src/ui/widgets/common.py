"""Reusable PySide6 UI widgets: KPI stat card, job control bar, and preview inspector."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QThreadPool, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.database import DatabaseManager
from src.ui.models import format_bytes, format_location
from src.ui.workers import ThumbnailLruCache, ThumbnailWorker


class StatCard(QFrame):
    """Dashboard KPI summary card."""

    def __init__(
        self, title: str, value: str = "0", subtitle: str = "", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("statCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(4)

        self._title = QLabel(title)
        self._title.setObjectName("statTitle")
        self._value = QLabel(value)
        self._value.setObjectName("statValue")
        self._sub = QLabel(subtitle)
        self._sub.setObjectName("statSub")
        self._sub.setWordWrap(True)

        layout.addWidget(self._title)
        layout.addWidget(self._value)
        layout.addWidget(self._sub)

    def update_metric(self, value: str, subtitle: str = "") -> None:
        """Update displayed KPI value and helper text."""
        self._value.setText(value)
        self._sub.setText(subtitle)


class JobControlBar(QWidget):
    """Reusable progress bar with Pause/Resume and Cancel buttons."""

    pause_clicked = Signal()
    cancel_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        row = QHBoxLayout()
        self.status_label = QLabel("Idle")
        self.status_label.setObjectName("pageSubtitle")
        row.addWidget(self.status_label, 1)

        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setToolTip("Pause the current background task safely between files.")
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self.pause_clicked.emit)
        row.addWidget(self.pause_btn)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setObjectName("dangerBtn")
        self.cancel_btn.setToolTip("Stop the current task right away and clean up temporary files.")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel_clicked.emit)
        row.addWidget(self.cancel_btn)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        layout.addLayout(row)
        layout.addWidget(self.progress_bar)

    def set_running(self, running: bool, *, paused: bool = False) -> None:
        self.pause_btn.setEnabled(running)
        self.cancel_btn.setEnabled(running)
        self.pause_btn.setText("Resume" if paused else "Pause")
        if not running:
            self.pause_btn.setText("Pause")

    def update_progress(self, current: int, total: int, message: str) -> None:
        self.status_label.setText(message)
        if total <= 0:
            self.progress_bar.setRange(0, 0)
        else:
            self.progress_bar.setRange(0, 100)
            pct = int(min(100, (current / total) * 100))
            self.progress_bar.setValue(pct)

    def reset_idle(self, message: str = "Ready") -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label.setText(message)
        self.set_running(False)


class PreviewPane(QFrame):
    """Read-only thumbnail preview (LRU-cached), on-demand detail JSON, and manual overrides."""

    def __init__(
        self,
        thread_pool: QThreadPool,
        *,
        db: DatabaseManager | None = None,
        on_override_saved: Callable[[int], None] | None = None,
        cache_max_items: int = 128,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("previewPane")
        self._pool = thread_pool
        self._db = db
        self._on_override_saved = on_override_saved
        self._thumb_cache = ThumbnailLruCache(max_items=cache_max_items)
        self._active_thumb_workers: set[ThumbnailWorker] = set()
        self._active_path: str = ""
        self._active_file_id: int | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        title = QLabel("Media Inspector (Read-Only Source)")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)

        self._image_label = QLabel("Select an item to preview")
        self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image_label.setMinimumHeight(180)
        self._image_label.setWordWrap(True)
        layout.addWidget(self._image_label)

        self._details = QTextEdit()
        self._details.setReadOnly(True)
        layout.addWidget(self._details, 1)

        # Manual override editor (updates SQLite + recalculates export plan)
        override_frame = QFrame()
        override_frame.setObjectName("card")
        form = QFormLayout(override_frame)
        form.setContentsMargins(10, 8, 10, 8)
        form.setSpacing(6)

        self._ov_shot = QCheckBox("Mark as Screenshot")
        self._ov_shot.setToolTip("Treat this file as a screenshot so it goes into the Screenshots folder.")
        self._ov_junk = QCheckBox("Mark as Junk (exclude from export)")
        self._ov_junk.setToolTip("Exclude this file from organized exports. Your original file is never deleted.")
        self._ov_device = QLineEdit()
        self._ov_device.setPlaceholderText("e.g., Apple iPhone 15 Pro")
        self._ov_device.setToolTip("Override the camera or phone name used for naming and grouping.")
        self._ov_date = QLineEdit()
        self._ov_date.setPlaceholderText("YYYY-MM-DDTHH:MM:SS")
        self._ov_date.setToolTip("Override the date used to sort this item into Year/Month folders.")
        self._ov_save_btn = QPushButton("Save Override && Recalc Plan")
        self._ov_save_btn.setToolTip("Save your edits to the catalog and update the planned export folder and filename.")
        self._ov_save_btn.setEnabled(False)
        self._ov_save_btn.clicked.connect(self._save_override)

        form.addRow(self._ov_shot)
        form.addRow(self._ov_junk)
        form.addRow("Device:", self._ov_device)
        form.addRow("Date:", self._ov_date)
        form.addRow(self._ov_save_btn)
        layout.addWidget(override_frame)

    def clear_cache(self) -> None:
        self._thumb_cache.clear()

    def cache_size(self) -> int:
        return len(self._thumb_cache)

    def show_record(self, row: dict[str, Any] | None) -> None:
        if row is None:
            self._active_path = ""
            self._active_file_id = None
            self._image_label.clear()
            self._image_label.setText("Select an item to preview")
            self._details.clear()
            self._ov_save_btn.setEnabled(False)
            return

        file_id = int(row["id"]) if row.get("id") is not None else None
        self._active_file_id = file_id
        # Fetch full metadata JSON on demand for ONLY the selected row.
        detail = (
            self._db.get_file_detail(file_id)
            if (self._db is not None and file_id is not None)
            else row
        ) or row

        abs_path = str(detail.get("abs_path") or "")
        self._active_path = abs_path
        category = str(detail.get("category") or "")

        if category == "photo":
            cached = self._thumb_cache.get(abs_path)
            if cached is not None:
                self._render_qimage(cached)
            else:
                self._image_label.setText("Loading preview...")
                worker = ThumbnailWorker(abs_path, max_size=360)
                self._active_thumb_workers.add(worker)
                worker.signals.loaded.connect(self._on_thumbnail_loaded, Qt.ConnectionType.QueuedConnection)
                worker.signals.finished.connect(self._on_thumb_finished, Qt.ConnectionType.QueuedConnection)
                self._pool.start(worker)
        elif category == "video":
            self._image_label.clear()
            self._image_label.setText("Video item\n(metadata shown below)")
        else:
            self._image_label.clear()
            self._image_label.setText(f"{category.upper()} item")

        lines = [
            f"File: {detail.get('file_name', '')}",
            f"Path: {abs_path}",
            f"Size: {format_bytes(int(detail.get('file_size') or 0))}  (Copies: {int(detail.get('copy_count') or 1)})",
            f"Category: {category}",
            f"Capture Date: {detail.get('capture_date') or 'Unknown'}",
            f"Date Source: {detail.get('date_source') or 'none'} ({detail.get('date_confidence') or 'none'})",
            f"Device: {detail.get('normalized_device') or 'Unknown'} ({detail.get('device_source') or 'none'})",
        ]
        loc_text = format_location(detail)
        if loc_text:
            lines.append(f"Location: {loc_text} ({detail.get('location_source') or 'unknown'})")
        if detail.get("planned_export_path"):
            lines.append(f"Planned Export: {detail['planned_export_path']}")
        if detail.get("export_bucket"):
            lines.append(f"Export Bucket: {detail['export_bucket']}")
        if detail.get("width") and detail.get("height"):
            lines.append(f"Resolution: {detail['width']} × {detail['height']}")
        if detail.get("duration_sec"):
            lines.append(f"Duration: {float(detail['duration_sec']):.1f} s")
        if detail.get("video_codec"):
            lines.append(f"Video Codec: {detail['video_codec']}  Audio: {detail.get('audio_codec') or '—'}")
        if detail.get("gps_lat") is not None and detail.get("gps_lon") is not None:
            lines.append(f"GPS: {detail['gps_lat']}, {detail['gps_lon']}")
        if detail.get("blake3_hash"):
            lines.append(f"BLAKE3: {str(detail['blake3_hash'])[:20]}…")
        if detail.get("phash"):
            lines.append(f"pHash: {detail['phash']}  dHash: {detail.get('dhash') or '—'}")
        if detail.get("is_screenshot"):
            lines.append(
                f"Screenshot: YES (score {float(detail.get('screenshot_score') or 0):.2f}) "
                f"signals={detail.get('screenshot_signals_json') or '{}'}"
            )
        if detail.get("is_junk"):
            lines.append(f"Junk Status: YES (reason: {detail.get('junk_reason') or 'junk'})")
        if detail.get("ai_caption"):
            lines.append(f"\nAI Caption: {detail['ai_caption']}")
        if detail.get("ai_tags_json"):
            try:
                tags = json.loads(detail["ai_tags_json"])
                if tags:
                    lines.append(f"AI Tags: {', '.join(tags)}")
            except ValueError:
                pass
        if detail.get("ai_event_label"):
            lines.append(f"AI Event: {detail['ai_event_label']}  Scene: {detail.get('ai_scene_type') or ''}")
        lines.append(f"\nExtractor: {detail.get('extractor_used') or 'pending'}")
        self._details.setPlainText("\n".join(lines))

        # Populate manual override controls
        self._ov_shot.setChecked(bool(detail.get("is_screenshot")))
        self._ov_junk.setChecked(bool(detail.get("is_junk")))
        self._ov_device.setText(str(detail.get("normalized_device") or ""))
        self._ov_date.setText(str(detail.get("capture_date") or ""))
        self._ov_save_btn.setEnabled(self._db is not None and file_id is not None)

    def _save_override(self) -> None:
        if self._db is None or self._active_file_id is None:
            return
        self._db.apply_manual_override(
            self._active_file_id,
            is_screenshot=self._ov_shot.isChecked(),
            is_junk=self._ov_junk.isChecked(),
            normalized_device=self._ov_device.text(),
            capture_date=self._ov_date.text(),
        )
        if self._on_override_saved is not None:
            self._on_override_saved(self._active_file_id)

    def _on_thumb_finished(self, worker: object) -> None:
        self._active_thumb_workers.discard(worker)  # type: ignore[arg-type]

    def _on_thumbnail_loaded(self, path: str, image: object) -> None:
        if isinstance(image, QImage) and not image.isNull():
            self._thumb_cache.put(path, image)
        if path != self._active_path:
            return
        if isinstance(image, QImage) and not image.isNull():
            self._render_qimage(image)
        else:
            self._image_label.clear()
            self._image_label.setText("Preview unavailable")

    def _render_qimage(self, image: QImage) -> None:
        pix = QPixmap.fromImage(image)
        target = self._image_label.size()
        if target.width() < 20 or target.height() < 20:
            self._image_label.setPixmap(pix)
            return
        self._image_label.setPixmap(
            pix.scaled(
                target,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
