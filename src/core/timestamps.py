"""Windows Win32 SetFileTime preservation (Creation, Last Access, Last Modified)."""

from __future__ import annotations

import ctypes
import os
from datetime import UTC, datetime
from pathlib import Path

from .logging_config import get_logger
from .paths import is_windows, to_extended_path

logger = get_logger(__name__)

# Difference between Windows FILETIME epoch (1601-01-01) and Unix epoch (1970-01-01) in 100-ns ticks.
_EPOCH_AS_FILETIME = 116_444_736_000_000_000
_FILE_WRITE_ATTRIBUTES = 0x0100
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


def unix_ns_to_filetime(unix_ns: int) -> _FILETIME:
    """Convert Unix epoch nanoseconds into a Win32 ``FILETIME`` struct."""
    ticks = (int(unix_ns) // 100) + _EPOCH_AS_FILETIME
    if ticks < 0:
        ticks = 0
    return _FILETIME(ticks & 0xFFFFFFFF, (ticks >> 32) & 0xFFFFFFFF)


def datetime_to_unix_ns(dt: datetime) -> int:
    """Convert a datetime (naive assumed UTC) to Unix epoch nanoseconds."""
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return int(aware.timestamp() * 1_000_000_000)


def parse_iso_to_unix_ns(iso_str: str) -> int | None:
    """Parse an ISO-8601 or EXIF-style timestamp string to Unix epoch nanoseconds."""
    raw = iso_str.strip()
    if not raw:
        return None
    normalized = raw.replace("Z", "+00:00")
    if len(normalized) >= 19 and normalized[4] == ":" and normalized[7] == ":":
        normalized = normalized[:4] + "-" + normalized[5:7] + "-" + normalized[8:]
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return datetime_to_unix_ns(dt)


def read_file_timestamps(path: str | Path) -> tuple[int, int, int]:
    """Read ``(ctime_ns, mtime_ns, atime_ns)`` in strictly read-only mode.

    On Windows Python 3.12+, ``st_birthtime_ns`` (or ``st_ctime_ns``) is true file Creation time.
    """
    ext = to_extended_path(path)
    st = os.stat(ext, follow_symlinks=True)
    ctime_ns = getattr(st, "st_birthtime_ns", st.st_ctime_ns)
    return int(ctime_ns), int(st.st_mtime_ns), int(st.st_atime_ns)


def apply_file_timestamps(
    path: str | Path,
    ctime_ns: int,
    mtime_ns: int,
    atime_ns: int,
) -> bool:
    """Apply Creation, Last Modified, and Last Accessed timestamps to a destination file.

    Uses Win32 ``kernel32.CreateFileW`` + ``SetFileTime`` on Windows to preserve
    true Creation time in addition to Modified/Accessed times.

    Returns:
        True when timestamps were applied successfully, False otherwise.
    """
    ext = to_extended_path(path)
    if not is_windows():
        try:
            os.utime(ext, ns=(int(atime_ns), int(mtime_ns)))
            return True
        except OSError as exc:
            logger.warning("Failed to apply POSIX timestamps on %s: %s", path, exc)
            return False

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.SetFileTime.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        kernel32.SetFileTime.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.CreateFileW(
            ext,
            _FILE_WRITE_ATTRIBUTES,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            logger.warning("CreateFileW failed for timestamps on %s (WinError %d)", path, err)
            return False

        try:
            ft_create = unix_ns_to_filetime(ctime_ns)
            ft_access = unix_ns_to_filetime(atime_ns)
            ft_write = unix_ns_to_filetime(mtime_ns)
            ok = kernel32.SetFileTime(
                handle,
                ctypes.byref(ft_create),
                ctypes.byref(ft_access),
                ctypes.byref(ft_write),
            )
            if not ok:
                err = ctypes.get_last_error()
                logger.warning("SetFileTime failed on %s (WinError %d)", path, err)
                return False
            return True
        finally:
            kernel32.CloseHandle(handle)
    except Exception as exc:
        logger.warning("Unexpected error applying Win32 timestamps on %s: %s", path, exc)
        return False


def apply_capture_timestamp(path: str | Path, capture_iso: str) -> bool:
    """Set Creation, Modified, and Accessed times to a resolved capture date ISO string."""
    ns = parse_iso_to_unix_ns(capture_iso)
    if ns is None:
        return False
    return apply_file_timestamps(path, ns, ns, ns)
