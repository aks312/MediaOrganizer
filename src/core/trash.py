"""Safe, multi-locked Post-Export Duplicate Cleanup via Windows Recycle Bin only.

Never calls ``os.remove()`` or permanent delete APIs. Every candidate file must pass
ALL 5 safety locks immediately before being moved to the Recycle Bin.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .database import DatabaseManager
from .hasher import compute_blake3_file, compute_partial_blake3
from .logging_config import get_logger
from .paths import to_display_path, to_extended_path
from .threading_utils import JobCancelledError, ProgressSnapshot

logger = get_logger(__name__)

DEFAULT_FULL_HASH_MAX_BYTES = 50 * 1024 * 1024  # 50 MiB


@dataclass(slots=True, frozen=True)
class RecycleSummary:
    """Summary returned after moving verified duplicate copies to the Recycle Bin."""

    status: str  # "completed" | "cancelled" | "failed"
    recycled_count: int
    reclaimed_bytes: int
    skipped_count: int
    error_count: int
    blocked_reasons: list[str] = field(default_factory=list)


def move_to_recycle_bin(path: str | Path) -> None:
    """Send a single existing file strictly to the OS Recycle Bin via ``send2trash``.

    Never falls back to permanent deletion.
    """
    display = to_display_path(path)
    ext = to_extended_path(path)
    if not os.path.exists(ext):
        raise FileNotFoundError(f"Duplicate file no longer exists on disk: {display}")
    try:
        from send2trash import send2trash
    except Exception as exc:
        raise RuntimeError(
            "Recycle Bin support (send2trash) is unavailable. Refusing permanent deletion."
        ) from exc
    try:
        send2trash(os.path.normpath(display))
    except Exception as exc:
        raise RuntimeError(
            f"Could not move '{display}' to the Windows Recycle Bin ({exc}). "
            "No permanent deletion was performed."
        ) from exc


def _verify_live_destination(
    row: dict[str, Any],
    *,
    verify_hash: bool,
    full_hash_max_bytes: int,
) -> tuple[bool, str]:
    """Verify live on disk that the exported destination copy still exists and matches."""
    dest_path = str(row.get("verified_dest_path") or "").strip()
    if not dest_path:
        return False, "No verified exported destination recorded."

    src_path = str(row.get("abs_path") or "")
    if src_path and os.path.normcase(os.path.abspath(to_display_path(src_path))) == os.path.normcase(
        os.path.abspath(to_display_path(dest_path))
    ):
        return False, "Source and destination paths are identical; refusing to recycle."

    ext_dest = to_extended_path(dest_path)
    if not os.path.isfile(ext_dest):
        return (
            False,
            f"Exported copy missing or drive unavailable: {to_display_path(dest_path)}",
        )

    try:
        live_size = int(os.path.getsize(ext_dest))
    except OSError as exc:
        return False, f"Cannot read exported copy size ({exc}): {to_display_path(dest_path)}"

    src_size = int(row.get("file_size") or 0)
    src_hash = str(row.get("source_hash") or row.get("blake3_hash") or "")
    dest_hash = str(row.get("dest_hash") or "")
    post_xmp_hash = str(row.get("post_xmp_hash") or "")
    xmp_written = bool(row.get("xmp_written"))
    xmp_modified = bool(
        xmp_written and post_xmp_hash and dest_hash and post_xmp_hash != dest_hash
    )

    if live_size <= 0 and src_size > 0:
        return False, f"Exported copy is 0 bytes on disk: {to_display_path(dest_path)}"

    if not xmp_modified and src_size > 0 and live_size != src_size:
        return (
            False,
            f"Exported copy size mismatch (live {live_size:,} != source {src_size:,}): {to_display_path(dest_path)}",
        )

    if xmp_modified and src_size > 0 and live_size < int(src_size * 0.90):
        return (
            False,
            f"Exported copy appears truncated (live {live_size:,} vs source {src_size:,}): {to_display_path(dest_path)}",
        )

    if verify_hash:
        try:
            if xmp_modified:
                if live_size <= full_hash_max_bytes:
                    actual = compute_blake3_file(dest_path)
                    if actual != post_xmp_hash:
                        return (
                            False,
                            f"Exported copy post-XMP hash mismatch for {to_display_path(dest_path)}",
                        )
            elif src_hash:
                if live_size <= full_hash_max_bytes:
                    actual = compute_blake3_file(dest_path)
                    if actual != src_hash:
                        return (
                            False,
                            f"Exported copy BLAKE3 hash mismatch for {to_display_path(dest_path)}",
                        )
                else:
                    src_ext = to_extended_path(src_path)
                    if os.path.isfile(src_ext):
                        p_src = compute_partial_blake3(src_path, src_size)
                        p_dst = compute_partial_blake3(dest_path, live_size)
                        if p_src != p_dst:
                            return (
                                False,
                                f"Exported large file partial hash mismatch for {to_display_path(dest_path)}",
                            )
        except OSError as exc:
            return False, f"Hash check failed for exported copy ({exc}): {to_display_path(dest_path)}"

    return True, ""


def verify_and_recycle_duplicates(
    db: DatabaseManager,
    candidates: list[dict[str, Any]],
    *,
    confirm_accepted: bool = False,
    verify_hash: bool = True,
    full_hash_max_bytes: int = DEFAULT_FULL_HASH_MAX_BYTES,
    trash_fn: Callable[[str | Path], None] | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[ProgressSnapshot], None] | None = None,
) -> RecycleSummary:
    """Enforce all 5 hard locks and recycle verified exact non-keeper duplicates.

    Locks enforced for every single file:
        1. ``confirm_accepted`` must be True (explicit user confirmation checkbox).
        2. Must be an exact BLAKE3 duplicate non-keeper (``is_keeper == 0``).
        3. Must have ``verified_copy_hash_match == 1`` recorded in ``export_items``.
        4. Live disk verification on destination (exists + size + optional hash/partial-hash).
        5. Recycle Bin only via ``send2trash`` (never permanent deletion).
    """
    if not confirm_accepted:
        raise PermissionError(
            "Explicit user confirmation is required before moving duplicate copies to the Recycle Bin."
        )

    recycler = trash_fn or move_to_recycle_bin
    recycled = 0
    reclaimed = 0
    skipped = 0
    errors = 0
    blocked_reasons: list[str] = []
    status = "completed"
    total = len(candidates)

    try:
        for idx, row in enumerate(candidates, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Duplicate cleanup cancelled.")

            fid = int(row.get("file_id") or row.get("id") or 0)
            src_path = str(row.get("abs_path") or "")
            fsize = int(row.get("file_size") or 0)

            # Lock 2: Strictly exact duplicate non-keeper only.
            if str(row.get("group_type") or "") != "exact" or int(row.get("is_keeper") or 0) != 0:
                skipped += 1
                msg = f"Blocked (not a non-keeper exact duplicate): {src_path}"
                blocked_reasons.append(msg)
                logger.warning(msg)
                continue

            if int(row.get("deleted_after_export") or 0) != 0:
                skipped += 1
                continue

            # Lock 3: Re-query live DB proof for verified_copy_hash_match = 1.
            live_export = db.get_verified_export_proof_for_hash(str(row.get("blake3_hash") or ""))
            if live_export is None or int(live_export.get("verified_copy_hash_match") or 0) != 1:
                skipped += 1
                msg = f"Blocked (not verified exported): {src_path}"
                blocked_reasons.append(msg)
                logger.warning(msg)
                continue

            check_row = dict(row)
            check_row["verified_dest_path"] = live_export["destination_path"]
            check_row["source_hash"] = live_export.get("source_hash")
            check_row["dest_hash"] = live_export.get("dest_hash")
            check_row["post_xmp_hash"] = live_export.get("post_xmp_hash")
            check_row["xmp_written"] = live_export.get("xmp_written")

            # Lock 4: Live disk existence + size + optional hash verification.
            ok, reason = _verify_live_destination(
                check_row,
                verify_hash=verify_hash,
                full_hash_max_bytes=full_hash_max_bytes,
            )
            if not ok:
                skipped += 1
                blocked_reasons.append(reason)
                logger.warning("Duplicate cleanup blocked for %s: %s", src_path, reason)
                continue

            # Lock 5: Recycle Bin ONLY.
            try:
                recycler(src_path)
                db.mark_duplicate_recycled(fid, str(live_export["destination_path"]))
                recycled += 1
                reclaimed += fsize
            except Exception as exc:
                errors += 1
                blocked_reasons.append(f"Recycle Bin failed for {Path(src_path).name}: {exc}")
                logger.warning("Recycle Bin failed for %s: %s", src_path, exc)

            if progress_cb is not None and (idx % 5 == 0 or idx == total):
                progress_cb(
                    ProgressSnapshot(
                        stage="cleanup",
                        current=idx,
                        total=max(1, total),
                        message=f"Moved {recycled:,}/{total:,} duplicate copies to Recycle Bin ({skipped:,} blocked/skipped)",
                        current_path=src_path,
                    )
                )
    except JobCancelledError:
        status = "cancelled"
    except Exception as exc:
        status = "failed"
        errors += 1
        logger.exception("Duplicate cleanup failed: %s", exc)

    return RecycleSummary(
        status=status,
        recycled_count=recycled,
        reclaimed_bytes=reclaimed,
        skipped_count=skipped,
        error_count=errors,
        blocked_reasons=blocked_reasons[:100],
    )
