"""Thread-safe cooperative pause, instant cancel with subprocess kill hooks, and progress DTO."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from dataclasses import dataclass


class JobCancelledError(Exception):
    """Raised internally when a worker detects a user cancellation request."""


class CancellationToken:
    """Thread-safe cancellation token compatible with ``threading.Event`` plus kill hooks."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._hooks_lock = threading.Lock()
        self._kill_hooks: list[Callable[[], None]] = []

    def set(self) -> None:
        """Signal cancellation and immediately terminate any registered active subprocesses."""
        self.cancel()

    def cancel(self) -> None:
        """Signal cancellation and run registered subprocess termination hooks."""
        self._event.set()
        self.terminate_active_subprocesses()

    def clear(self) -> None:
        """Reset cancellation flag."""
        self._event.clear()

    def is_set(self) -> bool:
        """Return True when cancellation has been requested."""
        return self._event.is_set()

    def is_cancelled(self) -> bool:
        """Alias for ``is_set()``."""
        return self._event.is_set()

    def register_kill_hook(self, hook: Callable[[], None]) -> None:
        """Register a callback invoked immediately upon cancellation to kill active subprocesses."""
        with self._hooks_lock:
            if hook not in self._kill_hooks:
                self._kill_hooks.append(hook)

    def unregister_kill_hook(self, hook: Callable[[], None]) -> None:
        """Remove a previously registered subprocess termination hook."""
        with self._hooks_lock:
            if hook in self._kill_hooks:
                self._kill_hooks.remove(hook)

    def terminate_active_subprocesses(self) -> None:
        """Invoke all registered kill hooks safely without raising."""
        with self._hooks_lock:
            hooks = list(self._kill_hooks)
        for hook in hooks:
            with contextlib.suppress(Exception):
                hook()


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

    def wait_if_paused(self, cancel_event: threading.Event | CancellationToken | None = None) -> None:
        """Block until resumed or cancelled. Raises ``JobCancelledError`` on cancel."""
        while not self._running.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Job cancelled while paused.")
            self._running.wait(timeout=0.05)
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
    bytes_done: int = 0
    bytes_total: int = 0
    speed_mbps: float = 0.0
    eta_sec: float | None = None

    @property
    def percent(self) -> float:
        """Return progress percentage in [0.0, 100.0]."""
        if self.total <= 0:
            return 0.0
        return min(100.0, (self.current / self.total) * 100.0)
