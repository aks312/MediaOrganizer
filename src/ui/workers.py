"""Background QRunnable workers (autoDelete=False, GC-safe), LRU thumbnail cache, and log bridge."""

from __future__ import annotations

import contextlib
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
from src.core.threading_utils import (
    CancellationToken,
    JobCancelledError,
    PauseController,
    ProgressSnapshot,
    ThrottledProgressEmitter,
)

logger = get_logger(__name__)


class WorkerSignals(QObject):
    """Qt signals emitted safely from background ``QRunnable`` threads."""

    progress = Signal(object)  # ProgressSnapshot
    result = Signal(object)
    error = Signal(str)
    cancelled = Signal()
    finished = Signal()


class TaskWorker(QRunnable):
    """GC-safe background task runner executing heavy I/O strictly off the GUI thread.

    Always constructed with ``setAutoDelete(False)`` so the main window retains ownership
    until the main-thread ``finished`` slot executes.
    """

    def __init__(
        self,
        fn: Callable[
            [PauseController, CancellationToken, Callable[[ProgressSnapshot], None]], Any
        ],
        pause_controller: PauseController,
        cancel_token: CancellationToken,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self.signals = WorkerSignals()
        self._fn = fn
        self._pause = pause_controller
        self._cancel = cancel_token

    @Slot()
    def run(self) -> None:
        try:
            def _raw_emit(snap: ProgressSnapshot) -> None:
                with contextlib.suppress(RuntimeError):
                    self.signals.progress.emit(snap)

            throttled_emit = ThrottledProgressEmitter(_raw_emit, min_interval_ms=100)
            res = self._fn(self._pause, self._cancel, throttled_emit)
            if self._cancel.is_set():
                with contextlib.suppress(RuntimeError):
                    self.signals.cancelled.emit()
                with contextlib.suppress(RuntimeError):
                    self.signals.result.emit(res)
            else:
                with contextlib.suppress(RuntimeError):
                    self.signals.result.emit(res)
        except JobCancelledError:
            with contextlib.suppress(RuntimeError):
                self.signals.cancelled.emit()
            with contextlib.suppress(RuntimeError):
                self.signals.progress.emit(
                    ProgressSnapshot(stage="cancelled", current=0, total=0, message="Job cancelled.")
                )
        except Exception as exc:
            logger.error("Background worker failed: %s\n%s", exc, traceback.format_exc())
            with contextlib.suppress(RuntimeError):
                self.signals.error.emit(str(exc))
        finally:
            with contextlib.suppress(RuntimeError):
                self.signals.finished.emit()


class ThumbnailSignals(QObject):
    """Signal carrying a decoded ``QImage`` (safe to pass across threads)."""

    loaded = Signal(str, object)  # (abs_path, QImage | None)
    finished = Signal(object)  # (ThumbnailWorker,)


class ThumbnailWorker(QRunnable):
    """Decodes and downscales an image thumbnail off the GUI thread (``autoDelete=False``)."""

    def __init__(self, abs_path: str, max_size: int = 380) -> None:
        super().__init__()
        self.setAutoDelete(False)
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
        finally:
            with contextlib.suppress(RuntimeError):
                self.signals.loaded.emit(self._abs_path, qimg)
            with contextlib.suppress(RuntimeError):
                self.signals.finished.emit(self)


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


class AsyncQuerySignals(QObject):
    """Signals delivered from lightweight background DB read queries."""

    loaded = Signal(int, object)  # (request_id, payload)
    failed = Signal(int, str)  # (request_id, error_message)
    finished = Signal(object)  # (AsyncQueryLoader,)


class AsyncQueryLoader(QRunnable):
    """GC-safe background SQLite reader tagged with a monotonic ``request_id``.

    Views hold active loaders in a set until ``finished`` fires and ignore any
    response whose ``request_id`` is older than the view's latest issued request.
    """

    def __init__(self, request_id: int, fn: Callable[[], Any]) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self.request_id = int(request_id)
        self.signals = AsyncQuerySignals()
        self._fn = fn

    @Slot()
    def run(self) -> None:
        try:
            data = self._fn()
            with contextlib.suppress(RuntimeError):
                self.signals.loaded.emit(self.request_id, data)
        except Exception as exc:
            logger.debug("Async query #%d failed: %s", self.request_id, exc)
            with contextlib.suppress(RuntimeError):
                self.signals.failed.emit(self.request_id, str(exc))
        finally:
            with contextlib.suppress(RuntimeError):
                self.signals.finished.emit(self)


class QtLogBridge(QObject):
    """Bridges Python ``logging`` records onto the Qt main thread cleanly."""

    log_emitted = Signal(str, str)  # (level_name, formatted_line)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.handler = CallbackLogHandler(self._on_record)

    def _on_record(self, level: str, line: str) -> None:
        with contextlib.suppress(RuntimeError):
            self.log_emitted.emit(level, line)
