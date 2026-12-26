"""Path normalization, Windows extended-length I/O helpers, and binary discovery."""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

_WINDOWS_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

WINDOWS_WARN_PATH_LEN = 240
WINDOWS_MAX_LEGACY_PATH_LEN = 255


def is_windows() -> bool:
    """Return True when running on Windows."""
    return os.name == "nt"


def get_app_root() -> Path:
    """Return the application root directory (works for dev and PyInstaller frozen builds)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def get_asset_path(rel_path: str) -> Path:
    """Locate a bundled asset inside ``assets/`` (supports dev and PyInstaller ``_MEIPASS``)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "assets" / rel_path
        if candidate.exists():
            return candidate
    return get_app_root() / "assets" / rel_path


def get_default_data_dir() -> Path:
    """Return the default writable app data directory outside source folders."""
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "MediaVault"
    return Path.home() / ".mediavault"


def detect_portable_mode(app_root: Path | None = None) -> tuple[bool, Path | None, str]:
    """Detect ``portable.flag`` beside the executable (or project root in dev mode).

    Returns:
        Tuple ``(is_portable, portable_data_dir_or_none, flag_label)`` where ``flag_label``
        is the first non-empty line inside ``portable.flag`` (if any).
    """
    root = app_root if app_root is not None else get_app_root()
    flag_path = root / "portable.flag"
    if not flag_path.is_file():
        return False, None, ""
    label = ""
    try:
        for line in flag_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if stripped:
                label = stripped
                break
    except OSError:
        label = ""
    return True, root / "data", label


def resolve_instance_context(
    data_dir_arg: str | None = None,
    name_arg: str | None = None,
    *,
    app_root: Path | None = None,
    create_dir: bool = False,
) -> tuple[Path, bool, str]:
    """Resolve effective ``(data_dir, portable_mode, instance_name)`` for this launch.

    Precedence:
        1. Explicit ``--data-dir`` CLI flag (overrides ``portable.flag`` and default).
        2. Auto portable mode when ``portable.flag`` exists beside the executable/app root.
        3. Default ``%LOCALAPPDATA%\\MediaVault`` (100% unchanged standard behavior).
    """
    explicit_name = (name_arg or "").strip()
    explicit_dir = (data_dir_arg or "").strip()
    if explicit_dir:
        resolved = Path(explicit_dir).expanduser().resolve()
        portable_mode = False
        instance_name = explicit_name
    else:
        is_portable, portable_dir, flag_label = detect_portable_mode(app_root)
        if is_portable and portable_dir is not None:
            resolved = portable_dir.resolve()
            portable_mode = True
            instance_name = explicit_name or flag_label
        else:
            resolved = get_default_data_dir()
            portable_mode = False
            instance_name = explicit_name
    if create_dir:
        resolved.mkdir(parents=True, exist_ok=True)
    return resolved, portable_mode, instance_name


def resolve_binary(name: str, override: str | Path | None = None) -> Path | None:
    """Locate an external executable (override -> app bin/ -> _MEIPASS/bin/ -> PATH).

    Args:
        name: Executable base name (e.g., ``"exiftool.exe"`` or ``"ffprobe"``).
        override: Optional explicit path configured by the user.

    Returns:
        Resolved Path if found and exists as a file, otherwise None.
    """
    candidates: list[str] = [name]
    if is_windows() and not name.lower().endswith(".exe"):
        candidates.append(f"{name}.exe")

    if override:
        override_path = Path(override).expanduser()
        if override_path.is_file():
            return override_path.resolve()
        if override_path.is_dir():
            for cand in candidates:
                probe = override_path / cand
                if probe.is_file():
                    return probe.resolve()

    search_dirs: list[Path] = [get_app_root() / "bin"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        search_dirs.append(Path(meipass) / "bin")

    for directory in search_dirs:
        for cand in candidates:
            probe = directory / cand
            if probe.is_file():
                return probe.resolve()

    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return Path(found).resolve()

    return None


def to_display_path(path: str | Path) -> str:
    """Strip Windows extended-length prefixes (``\\\\?\\``) for DB storage and UI display."""
    raw = str(path)
    if raw.startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw[8:]
    if raw.startswith("\\\\?\\"):
        return raw[4:]
    return raw


def to_extended_path(path: str | Path) -> str:
    """Convert an absolute Windows path to extended-length ``\\\\?\\`` form when needed.

    Preserves POSIX paths verbatim so unit tests remain portable.
    """
    raw = to_display_path(path)
    if not is_windows():
        return raw

    abs_path = os.path.abspath(raw)
    if abs_path.startswith("\\\\?\\"):
        return abs_path
    if len(abs_path) < WINDOWS_WARN_PATH_LEN:
        return abs_path
    if abs_path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_path[2:]
    return "\\\\?\\" + abs_path


def sanitize_windows_name(name: str, replacement: str = "_", fallback: str = "item") -> str:
    """Sanitize a single path component for safe Windows filesystem usage.

    Replaces reserved characters, strips trailing dots/spaces, collapses repeated
    underscores/whitespace, and guards against DOS reserved device names.
    """
    cleaned = _WINDOWS_INVALID_CHARS.sub(replacement, name)
    if replacement:
        cleaned = re.sub(rf"{re.escape(replacement)}+", replacement, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.rstrip(". ")
    if not cleaned:
        return fallback

    stem, dot, ext = cleaned.partition(".")
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"{stem}_"
        cleaned = f"{stem}{dot}{ext}" if dot else stem
    return cleaned


def truncate_filename_to_budget(
    destination_dir: Path,
    file_name: str,
    max_total_len: int = WINDOWS_MAX_LEGACY_PATH_LEN,
) -> tuple[str, bool]:
    """Ensure ``destination_dir / file_name`` fits inside ``max_total_len`` when possible.

    Returns:
        Tuple of ``(final_file_name, was_truncated)``.
    """
    clean_name = sanitize_windows_name(file_name)
    full_len = len(to_display_path(destination_dir / clean_name))
    if full_len <= max_total_len:
        return clean_name, False

    p = Path(clean_name)
    suffix = p.suffix
    stem = p.stem
    allowed_name_len = max_total_len - len(to_display_path(destination_dir)) - 1
    max_stem_len = allowed_name_len - len(suffix)
    if max_stem_len < 8:
        # Directory itself is already very deep; keep a compact stem and rely on \\?\ I/O.
        max_stem_len = 8
    truncated = f"{stem[:max_stem_len].rstrip('. _-') or 'file'}{suffix}"
    return sanitize_windows_name(truncated, fallback=f"file{suffix}"), True


FILE_ATTRIBUTE_OFFLINE = 0x00001000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
CLOUD_PLACEHOLDER_MASK = (
    FILE_ATTRIBUTE_OFFLINE
    | FILE_ATTRIBUTE_RECALL_ON_OPEN
    | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)


def is_cloud_placeholder_attrs(file_attributes: int) -> bool:
    """Return True if Windows file attributes denote a cloud-only stub (e.g., OneDrive)."""
    return bool(int(file_attributes) & CLOUD_PLACEHOLDER_MASK)


def is_subpath(child: str | Path, parent: str | Path) -> bool:
    """Return True if ``child`` is equal to or nested inside ``parent``."""
    try:
        c = Path(os.path.normcase(os.path.abspath(to_display_path(child))))
        p = Path(os.path.normcase(os.path.abspath(to_display_path(parent))))
        c.relative_to(p)
        return True
    except ValueError:
        return False


def check_path_warning(path: str | Path, warn_len: int = WINDOWS_WARN_PATH_LEN) -> bool:
    """Return True if display path length reaches or exceeds the warning threshold."""
    return len(to_display_path(path)) >= warn_len
