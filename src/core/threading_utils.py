"""Thread-safe cooperative pause, cancel, and progress reporting primitives."""

from __future__ import annotations

import threading
from dataclasses import dataclass


class JobCancelledError(Exception):
    """Raised internally when a worker detects a user cancellation request."""


class PauseController:
    """Cooperative pause/resume gate safe to share between GUI and worker threads."""

    def __init__(self) -> None:
        self._running = threading.Event()
        self._running.set()

    def pause(self) -> None:
        """Pause workers at the next safe checkpoint."""
        self._running.clear()

    def resume(self) -> None:
        """Resume paused workers."""
        self._running.set()

    def toggle(self) -> bool:
        """Toggle pause state and return True if now paused."""
        if self._running.is_set():
            self._running.clear()
            return True
        self._running.set()
        return False

    @property
    def is_paused(self) -> bool:
        """Return True while paused."""
        return not self._running.is_set()

    def wait_if_paused(self, cancel_event: threading.Event | None = None) -> None:
        """Block until resumed or cancelled. Raises ``JobCancelledError`` on cancel."""
        while not self._running.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Job cancelled while paused.")
            self._running.wait(timeout=0.1)
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("Job cancelled.")


@dataclass(slots=True, frozen=True)
class ProgressSnapshot:
    """Immutable progress update emitted from core engines."""

    stage: str
    current: int
    total: int
    message: str = ""
    current_path: str = ""

    @property
    def percent(self) -> float:
        """Return progress percentage in [0.0, 100.0]."""
        if self.total <= 0:
            return 0.0
        return min(100.0, (self.current / self.total) * 100.0)
