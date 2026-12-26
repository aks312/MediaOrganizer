"""Read-only recursive multi-source scanner with ignore rules and resumable checkpoints."""

from __future__ import annotations

import fnmatch
import os
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .database import DatabaseManager
from .logging_config import get_logger
from .paths import is_cloud_placeholder_attrs, to_display_path, to_extended_path
from .plugin_base import FileClassifier, FileRecord
from .threading_utils import JobCancelledError, PauseController, ProgressSnapshot

logger = get_logger(__name__)

_FILE_ATTRIBUTE_HIDDEN = 0x2
_FILE_ATTRIBUTE_SYSTEM = 0x4


@dataclass(slots=True, frozen=True)
class ScanResult:
    """Summary returned when a scan session finishes or is cancelled."""

    session_id: int
    status: str  # "completed" | "cancelled" | "failed"
    scanned_files: int
    new_or_updated: int
    skipped_unchanged: int
    junk_files: int
    unsupported_files: int
    errors: int
    cloud_skipped: int = 0


def _is_hidden_or_system(entry: os.DirEntry[str], st: os.stat_result) -> tuple[bool, bool]:
    """Inspect Windows file attributes or POSIX dotfile convention read-only."""
    attrs = getattr(st, "st_file_attributes", 0)
    is_hidden = bool(attrs & _FILE_ATTRIBUTE_HIDDEN) or entry.name.startswith(".")
    is_system = bool(attrs & _FILE_ATTRIBUTE_SYSTEM)
    return is_hidden, is_system


def _matches_ignore(name: str, rel_path: str, patterns: list[str]) -> bool:
    """Return True if a directory or file matches any configured ignore rule."""
    lowered_name = name.lower()
    lowered_rel = rel_path.replace("\\", "/").lower()
    for raw_pat in patterns:
        pat = raw_pat.strip().lower()
        if not pat:
            continue
        if fnmatch.fnmatch(lowered_name, pat) or fnmatch.fnmatch(lowered_rel, pat):
            return True
    return False


class MediaScanner:
    """Domain-agnostic recursive scanner with SQLite checkpointing (strictly read-only)."""

    def __init__(
        self,
        db: DatabaseManager,
        classifier: FileClassifier,
        plugin_id: str,
        *,
        ignore_patterns: list[str] | None = None,
        include_hidden: bool = False,
        skip_cloud_placeholders: bool = True,
        batch_size: int = 250,
    ) -> None:
        self._db = db
        self._classifier = classifier
        self._plugin_id = plugin_id
        self._ignore_patterns = list(ignore_patterns or [])
        self._include_hidden = include_hidden
        self._skip_cloud_placeholders = skip_cloud_placeholders
        self._batch_size = max(10, batch_size)

    def scan_sources(
        self,
        source_folders: list[dict[str, object]],
        *,
        resume: bool = True,
        pause_controller: PauseController | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> ScanResult:
        """Scan enabled source folders read-only and checkpoint discovered files to SQLite."""
        session_id = self._db.create_scan_session(self._plugin_id)
        scanned = 0
        new_or_updated = 0
        skipped_unchanged = 0
        junk_files = 0
        unsupported = 0
        errors = 0
        cloud_skipped = 0
        last_path = ""
        status = "completed"

        try:
            for folder in source_folders:
                if folder.get("is_archived", 0) or not folder.get("enabled", 1):
                    continue
                folder_id = int(folder["id"])  # type: ignore[arg-type]
                root_display = to_display_path(str(folder["path"]))
                recursive = bool(folder.get("recursive", 1))
                root_path = Path(root_display)

                if not root_path.exists():
                    logger.warning(
                        "Source folder offline/deleted — keeping existing catalog & dedup records intact: %s",
                        root_display,
                    )
                    self._db.mark_source_missing(folder_id, True)
                    self._db.record_scan_error(
                        session_id,
                        root_display,
                        "source_offline",
                        "Source folder offline/deleted — keeping existing catalog & dedup records intact.",
                    )
                    errors += 1
                    continue

                self._db.mark_source_missing(folder_id, False)

                existing = self._db.get_existing_file_signatures(folder_id) if resume else {}
                batch: list[FileRecord] = []
                seen_ids: list[int] = []
                visited_dirs: set[str] = set()
                stack: list[Path] = [root_path]

                while stack:
                    if pause_controller is not None:
                        pause_controller.wait_if_paused(cancel_event)
                    elif cancel_event is not None and cancel_event.is_set():
                        raise JobCancelledError("Scan cancelled.")

                    current_dir = stack.pop()
                    canon_dir = os.path.normcase(os.path.realpath(to_extended_path(current_dir)))
                    if canon_dir in visited_dirs:
                        continue
                    visited_dirs.add(canon_dir)

                    try:
                        with os.scandir(to_extended_path(current_dir)) as it:
                            for entry in it:
                                if pause_controller is not None:
                                    pause_controller.wait_if_paused(cancel_event)
                                elif cancel_event is not None and cancel_event.is_set():
                                    raise JobCancelledError("Scan cancelled.")

                                try:
                                    display_entry = to_display_path(entry.path)
                                    entry_path = Path(display_entry)
                                    try:
                                        rel = os.path.relpath(display_entry, root_display)
                                    except ValueError:
                                        rel = entry.name

                                    if _matches_ignore(entry.name, rel, self._ignore_patterns):
                                        continue

                                    st = entry.stat(follow_symlinks=False)
                                    is_hidden, is_system = _is_hidden_or_system(entry, st)

                                    if stat.S_ISLNK(st.st_mode):
                                        # Guard against symlink/junction loops and broken symlinks.
                                        if not os.path.exists(to_extended_path(display_entry)):
                                            errors += 1
                                            self._db.record_scan_error(
                                                session_id,
                                                display_entry,
                                                "broken_symlink",
                                                "Broken symlink target does not exist.",
                                            )
                                        continue

                                    if stat.S_ISDIR(st.st_mode):
                                        if recursive and (self._include_hidden or not is_hidden):
                                            stack.append(entry_path)
                                        continue

                                    if not stat.S_ISREG(st.st_mode):
                                        continue

                                    # Detect OneDrive / cloud-only placeholders before reading content.
                                    attrs = int(getattr(st, "st_file_attributes", 0))
                                    if self._skip_cloud_placeholders and is_cloud_placeholder_attrs(attrs):
                                        cloud_skipped += 1
                                        logger.warning(
                                            "Skipping cloud-only placeholder (attrs=0x%x): %s",
                                            attrs,
                                            display_entry,
                                        )
                                        self._db.record_scan_error(
                                            session_id,
                                            display_entry,
                                            "cloud_placeholder",
                                            f"Skipped cloud-only file (attributes=0x{attrs:x}) to avoid auto-download.",
                                        )
                                        continue

                                    scanned += 1
                                    last_path = display_entry
                                    file_size = int(st.st_size)
                                    mtime_ns = int(st.st_mtime_ns)
                                    ctime_ns = int(getattr(st, "st_birthtime_ns", st.st_ctime_ns))
                                    atime_ns = int(st.st_atime_ns)

                                    prev = existing.get(display_entry)
                                    if resume and prev is not None and prev[1] == file_size and prev[2] == mtime_ns:
                                        skipped_unchanged += 1
                                        seen_ids.append(prev[0])
                                        if len(seen_ids) >= self._batch_size:
                                            self._db.mark_files_seen_batch(seen_ids, session_id)
                                            seen_ids.clear()
                                        continue

                                    classification = self._classifier.classify(
                                        entry_path,
                                        file_size,
                                        is_hidden=is_hidden,
                                        is_system=is_system,
                                    )
                                    if not classification.supported and not classification.is_junk:
                                        unsupported += 1
                                        continue

                                    if classification.is_junk:
                                        junk_files += 1

                                    batch.append(
                                        FileRecord(
                                            id=None,
                                            source_folder_id=folder_id,
                                            abs_path=display_entry,
                                            rel_path=rel,
                                            file_name=entry.name,
                                            extension=entry_path.suffix.lower(),
                                            file_type=classification.file_type,
                                            category=classification.category,
                                            file_size=file_size,
                                            mtime_ns=mtime_ns,
                                            ctime_ns=ctime_ns,
                                            atime_ns=atime_ns,
                                            is_junk=classification.is_junk,
                                            junk_reason=classification.junk_reason,
                                        )
                                    )

                                    if len(batch) >= self._batch_size:
                                        new_or_updated += self._db.upsert_files_batch(
                                            batch, session_id
                                        )
                                        batch.clear()
                                        self._db.update_scan_session(
                                            session_id,
                                            scanned_files=scanned,
                                            junk_files=junk_files,
                                            error_count=errors,
                                            last_checkpoint_path=last_path,
                                        )
                                        if progress_cb is not None:
                                            progress_cb(
                                                ProgressSnapshot(
                                                    stage="scan",
                                                    current=scanned,
                                                    total=0,
                                                    message=f"Scanned {scanned} files ({new_or_updated} indexed, {junk_files} junk)",
                                                    current_path=last_path,
                                                )
                                            )
                                except (OSError, PermissionError) as exc:
                                    errors += 1
                                    logger.warning("Cannot read entry %s: %s", entry.path, exc)
                                    self._db.record_scan_error(
                                        session_id,
                                        to_display_path(entry.path),
                                        type(exc).__name__,
                                        str(exc),
                                    )
                    except (OSError, PermissionError) as exc:
                        errors += 1
                        logger.warning("Cannot list directory %s: %s", current_dir, exc)
                        self._db.record_scan_error(
                            session_id,
                            to_display_path(current_dir),
                            type(exc).__name__,
                            str(exc),
                        )

                if batch:
                    new_or_updated += self._db.upsert_files_batch(batch, session_id)
                    batch.clear()
                if seen_ids:
                    self._db.mark_files_seen_batch(seen_ids, session_id)
                    seen_ids.clear()

                self._db.mark_source_scanned(folder_id)

        except JobCancelledError:
            status = "cancelled"
            logger.info("Scan session %d cancelled after %d files.", session_id, scanned)
        except Exception as exc:
            status = "failed"
            errors += 1
            logger.exception("Scan session %d failed: %s", session_id, exc)
        finally:
            self._db.update_scan_session(
                session_id,
                status=status,
                total_files=scanned,
                scanned_files=scanned,
                junk_files=junk_files,
                error_count=errors,
                last_checkpoint_path=last_path,
                finished=True,
            )
            if progress_cb is not None:
                progress_cb(
                    ProgressSnapshot(
                        stage="scan",
                        current=scanned,
                        total=scanned,
                        message=f"Scan {status}: {scanned} seen, {new_or_updated} indexed, {junk_files} junk, {errors} errors",
                        current_path=last_path,
                    )
                )

        return ScanResult(
            session_id=session_id,
            status=status,
            scanned_files=scanned,
            new_or_updated=new_or_updated,
            skipped_unchanged=skipped_unchanged,
            junk_files=junk_files,
            unsupported_files=unsupported,
            errors=errors,
            cloud_skipped=cloud_skipped,
        )
