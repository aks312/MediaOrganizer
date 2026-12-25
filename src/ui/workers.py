"""Background QRunnable workers, pause/cancel orchestration, log bridge, and thumbnail loader."""

from __future__ import annotations

import threading
import traceback
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from PIL import Image, ImageOps
from PySide6.QtCore import QObject, QRunnable, Signal, Slot
from PySide6.QtGui import QImage

from src.core.logging_config import CallbackLogHandler, get_logger
from src.core.paths import to_extended_path
from src.core.threading_utils import JobCancelledError, PauseController, ProgressSnapshot

logger = get_logger(__name__)


class WorkerSignals(QObject):
    """Qt signals emitted safely from background ``QRunnable`` threads."""

    progress = Signal(object)  # ProgressSnapshot
    result = Signal(object)
    error = Signal(str)
    finished = Signal()


class TaskWorker(QRunnable):
    """Generic background task runner executing heavy I/O strictly off the GUI thread."""

    def __init__(
        self,
        fn: Callable[[PauseController, threading.Event, Callable[[ProgressSnapshot], None]], Any],
        pause_controller: PauseController,
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self.signals = WorkerSignals()
        self._fn = fn
        self._pause = pause_controller
        self._cancel = cancel_event

    @Slot()
    def run(self) -> None:
        try:
            res = self._fn(self._pause, self._cancel, lambda snap: self.signals.progress.emit(snap))
            self.signals.result.emit(res)
        except JobCancelledError:
            self.signals.progress.emit(
                ProgressSnapshot(stage="cancelled", current=0, total=0, message="Job cancelled.")
            )
            self.signals.result.emit(None)
        except Exception as exc:
            logger.error("Background worker failed: %s\n%s", exc, traceback.format_exc())
            self.signals.error.emit(str(exc))
        finally:
            self.signals.finished.emit()


class ThumbnailSignals(QObject):
    """Signal carrying a decoded ``QImage`` (safe to pass across threads)."""

    loaded = Signal(str, object)  # (abs_path, QImage | None)


class ThumbnailWorker(QRunnable):
    """Decodes and downscales an image thumbnail off the GUI thread."""

    def __init__(self, abs_path: str, max_size: int = 380) -> None:
        super().__init__()
        self.signals = ThumbnailSignals()
        self._abs_path = abs_path
        self._max_size = max_size

    @Slot()
    def run(self) -> None:
        qimg: QImage | None = None
        try:
            with Image.open(to_extended_path(self._abs_path)) as img:
                normalized = ImageOps.exif_transpose(img).convert("RGBA")
                normalized.thumbnail((self._max_size, self._max_size), Image.Resampling.LANCZOS)
                data = normalized.tobytes("raw", "RGBA")
                qimg = QImage(
                    data,
                    normalized.width,
                    normalized.height,
                    normalized.width * 4,
                    QImage.Format.Format_RGBA8888,
                ).copy()
        except Exception as exc:
            logger.debug("Thumbnail load skipped for %s: %s", self._abs_path, exc)
            qimg = None
        self.signals.loaded.emit(self._abs_path, qimg)


class ThumbnailLruCache:
    """Thread-safe bounded LRU cache for decoded QImage thumbnails to prevent RAM leaks."""

    def __init__(self, max_items: int = 128) -> None:
        self._max_items = max(8, int(max_items))
        self._data: OrderedDict[str, QImage] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> QImage | None:
        with self._lock:
            img = self._data.get(key)
            if img is not None:
                self._data.move_to_end(key)
            return img

    def put(self, key: str, img: QImage) -> None:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = img
            while len(self._data) > self._max_items:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


class QtLogBridge(QObject):
    """Bridges Python ``logging`` records onto the Qt main thread cleanly."""

    log_emitted = Signal(str, str)  # (level_name, formatted_line)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.handler = CallbackLogHandler(self._on_record)

    def _on_record(self, level: str, line: str) -> None:
        self.log_emitted.emit(level, line)
