"""Application configuration persistence and secure OS keyring secret storage."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .logging_config import get_logger
from .paths import get_default_data_dir

logger = get_logger(__name__)

KEYRING_SERVICE = "MediaVault"
GEMINI_KEY_USERNAME = "gemini_api_key"
DEFAULT_IGNORE_PATTERNS = [
    "$RECYCLE.BIN",
    "System Volume Information",
    "@eaDir",
    "#recycle",
    ".thumbnails",
    ".trash",
    "__pycache__",
    "node_modules",
]


@dataclass(slots=True)
class AppConfig:
    """User-configurable MediaVault settings stored as JSON (never secrets)."""

    data_dir: str = field(default_factory=lambda: str(get_default_data_dir()))
    theme: str = "system"  # "system" | "light" | "dark"
    worker_threads: int = 4
    ignore_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_PATTERNS))
    include_hidden: bool = False
    skip_cloud_placeholders: bool = True
    detect_editing_presets: bool = True
    phash_threshold: int = 6
    screenshot_threshold: float = 0.60
    exiftool_path: str = ""
    ffprobe_path: str = ""
    ffmpeg_path: str = ""
    gemini_model: str = "gemini-2.5-flash"
    ai_max_image_dim: int = 768
    ai_batch_size: int = 25
    default_folder_strategy: str = "hybrid_bucket"
    default_naming_template: str = "{screen}{device}_{date}_{orig}"
    default_destination: str = ""
    warn_path_length: int = 240
    max_path_length: int = 255
    max_filename_length: int = 120
    disk_space_margin_mb: int = 64
    write_xmp_sidecars: bool = False
    embed_xmp_tags: bool = True
    write_ai_xmp: bool = True
    sidecar_for_raw: bool = True
    resume_export_skip_verified: bool = True
    preserve_timestamps: bool = True
    use_capture_date_for_timestamps: bool = False
    skip_exact_duplicates: bool = True
    split_screenshots: bool = True
    split_videos: bool = False
    group_by_platform: bool = False

    @property
    def db_path(self) -> Path:
        """Return the SQLite database path inside ``data_dir``."""
        return Path(self.data_dir) / "mediavault.db"

    @property
    def log_dir(self) -> Path:
        """Return the rotating log directory inside ``data_dir``."""
        return Path(self.data_dir) / "logs"

    @property
    def config_path(self) -> Path:
        """Return the JSON settings file path inside ``data_dir``."""
        return Path(self.data_dir) / "settings.json"

    def to_dict(self) -> dict[str, Any]:
        """Serialize settings into a plain JSON-safe dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppConfig:
        """Build an ``AppConfig`` from untrusted JSON data, ignoring unknown keys."""
        defaults = cls()
        known = defaults.to_dict()
        merged = {k: data[k] for k in known if k in data}
        if "worker_threads" in merged:
            merged["worker_threads"] = max(1, min(32, int(merged["worker_threads"])))
        if "phash_threshold" in merged:
            merged["phash_threshold"] = max(0, min(32, int(merged["phash_threshold"])))
        if "screenshot_threshold" in merged:
            merged["screenshot_threshold"] = max(0.1, min(1.0, float(merged["screenshot_threshold"])))
        if "ai_max_image_dim" in merged:
            merged["ai_max_image_dim"] = max(256, min(2048, int(merged["ai_max_image_dim"])))
        return cls(**merged)


def load_config(data_dir: Path | None = None) -> AppConfig:
    """Load ``settings.json`` from ``data_dir`` or return defaults."""
    target_dir = data_dir or get_default_data_dir()
    cfg_path = target_dir / "settings.json"
    if not cfg_path.is_file():
        return AppConfig(data_dir=str(target_dir))
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return AppConfig(data_dir=str(target_dir))
        cfg = AppConfig.from_dict(raw)
        cfg.data_dir = str(data_dir) if data_dir is not None else (cfg.data_dir or str(target_dir))
        return cfg
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Failed to read settings from %s: %s; using defaults.", cfg_path, exc)
        return AppConfig(data_dir=str(target_dir))


def save_config(config: AppConfig) -> Path:
    """Persist ``AppConfig`` to ``settings.json`` atomically."""
    target_dir = Path(config.data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = config.config_path
    tmp_path = cfg_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(config.to_dict(), indent=2), encoding="utf-8")
    os.replace(tmp_path, cfg_path)
    return cfg_path


class SecretStore:
    """Secure API key store backed by Windows Credential Manager (``keyring``).

    Never writes plaintext secrets to disk. Falls back cleanly to ``GEMINI_API_KEY``
    environment variable or session-only in-memory storage if keyring is unavailable.
    """

    def __init__(self, service: str = KEYRING_SERVICE) -> None:
        self._service = service
        self._session_memory: dict[str, str] = {}

    def keyring_available(self) -> bool:
        """Return True if an OS keyring backend appears usable."""
        try:
            import keyring
            from keyring.backends.fail import Keyring as FailKeyring

            backend = keyring.get_keyring()
            return not isinstance(backend, FailKeyring)
        except Exception:
            return False

    def get_gemini_api_key(self) -> tuple[str | None, str]:
        """Retrieve Gemini API key and its source label.

        Returns:
            Tuple ``(api_key_or_none, source)`` where ``source`` is one of
            ``"keyring"``, ``"env"``, ``"session"``, or ``"none"``.
        """
        if GEMINI_KEY_USERNAME in self._session_memory:
            return self._session_memory[GEMINI_KEY_USERNAME], "session"

        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if self.keyring_available():
            try:
                import keyring

                stored = keyring.get_password(self._service, GEMINI_KEY_USERNAME)
                if stored and stored.strip():
                    return stored.strip(), "keyring"
            except Exception as exc:
                logger.warning("Could not read Gemini API key from keyring: %s", exc)

        if env_key:
            return env_key, "env"
        return None, "none"

    def set_gemini_api_key(self, api_key: str, *, allow_session_fallback: bool = True) -> str:
        """Store Gemini API key securely in Credential Manager (or session memory).

        Returns:
            Storage backend used: ``"keyring"`` or ``"session"``.

        Raises:
            RuntimeError: If keyring is unavailable and session fallback is disallowed.
        """
        cleaned = api_key.strip()
        if not cleaned:
            self.delete_gemini_api_key()
            return "cleared"

        if self.keyring_available():
            try:
                import keyring

                keyring.set_password(self._service, GEMINI_KEY_USERNAME, cleaned)
                self._session_memory.pop(GEMINI_KEY_USERNAME, None)
                return "keyring"
            except Exception as exc:
                logger.warning("Keyring store failed: %s", exc)

        if not allow_session_fallback:
            raise RuntimeError("Windows Credential Manager (keyring) is unavailable.")
        self._session_memory[GEMINI_KEY_USERNAME] = cleaned
        return "session"

    def delete_gemini_api_key(self) -> None:
        """Remove stored Gemini API key from session memory and Credential Manager."""
        self._session_memory.pop(GEMINI_KEY_USERNAME, None)
        if self.keyring_available():
            try:
                import keyring

                keyring.delete_password(self._service, GEMINI_KEY_USERNAME)
            except Exception as exc:
                logger.debug("No keyring entry deleted for Gemini API key: %s", exc)
