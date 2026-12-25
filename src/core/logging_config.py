"""Centralized logging configuration with secret redaction and UI callback bridge."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_SECRET_PATTERNS = (
    re.compile(r"(AIza[0-9A-Za-z_\-]{20,})"),
    re.compile(r"(?i)(api[_-]?key\s*[=:]\s*)([^\s&,\"']+)"),
    re.compile(r"(?i)(x-goog-api-key\s*:\s*)([^\s,;]+)"),
)


class SecretMaskFilter(logging.Filter):
    """Mask API keys and sensitive header values before logs hit disk or UI."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        masked = mask_secrets(msg)
        if masked != msg:
            record.msg = masked
            record.args = ()
        return True


def mask_secrets(text: str) -> str:
    """Redact recognizable API key patterns from a string."""
    result = _SECRET_PATTERNS[0].sub("[REDACTED_API_KEY]", text)
    result = _SECRET_PATTERNS[1].sub(r"\1[REDACTED]", result)
    result = _SECRET_PATTERNS[2].sub(r"\1[REDACTED]", result)
    return result


class CallbackLogHandler(logging.Handler):
    """Forward formatted log records to a GUI or listener callback."""

    def __init__(self, callback: Callable[[str, str], None], level: int = logging.INFO) -> None:
        super().__init__(level=level)
        self._callback = callback
        self.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT))
        self.addFilter(SecretMaskFilter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._callback(record.levelname, self.format(record))
        except Exception:
            self.handleError(record)


def configure_logging(log_dir: Path, level: int = logging.INFO) -> Path:
    """Configure root application logging to rotating file and stderr.

    Returns:
        Path to the active log file.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "mediavault.log"

    root = logging.getLogger("mediavault")
    root.setLevel(level)
    root.propagate = False

    # Clear duplicate file handlers if reconfigured (e.g., data dir changed).
    for existing in list(root.handlers):
        if isinstance(existing, RotatingFileHandler | logging.StreamHandler) and not isinstance(
            existing, CallbackLogHandler
        ):
            root.removeHandler(existing)
            existing.close()

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)
    secret_filter = SecretMaskFilter()

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(level)
    file_handler.addFilter(secret_filter)
    root.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler.setLevel(logging.WARNING)
    stream_handler.addFilter(secret_filter)
    root.addHandler(stream_handler)

    return log_file


def get_logger(name: str) -> logging.Logger:
    """Return a child logger under the ``mediavault`` namespace."""
    if name.startswith("mediavault"):
        return logging.getLogger(name)
    return logging.getLogger(f"mediavault.{name}")
