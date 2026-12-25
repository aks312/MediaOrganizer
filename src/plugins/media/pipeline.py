"""Reusable media metadata extraction & Live Photo pairing pipeline runner."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass

from src.core.database import DatabaseManager
from src.core.logging_config import get_logger
from src.core.threading_utils import JobCancelledError, PauseController, ProgressSnapshot

from .formats import detect_media_pairs
from .plugin import MediaDomainPlugin

logger = get_logger(__name__)


@dataclass(slots=True, frozen=True)
class MetadataSummary:
    """Summary returned after a metadata extraction and Live Photo pairing pass."""

    status: str  # "completed" | "cancelled" | "failed"
    processed_count: int
    paired_files: int
    error_count: int


def run_metadata_extraction(
    db: DatabaseManager,
    plugin: MediaDomainPlugin,
    *,
    only_missing: bool = True,
    batch_size: int = 50,
    pause_controller: PauseController | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[ProgressSnapshot], None] | None = None,
) -> MetadataSummary:
    """Extract read-only metadata in batches (persistent ExifTool + ffprobe) and pair companions."""
    processed = 0
    paired = 0
    errors = 0
    status = "completed"

    try:
        all_files = db.fetch_non_junk_files(only_missing_metadata=False)
        pair_updates = detect_media_pairs(all_files)
        if pair_updates:
            db.update_pair_groups(pair_updates)
            paired = len(pair_updates)

        targets = (
            db.fetch_non_junk_files(only_missing_metadata=True)
            if only_missing
            else all_files
        )
        total = len(targets)
        if total == 0:
            if progress_cb is not None:
                progress_cb(
                    ProgressSnapshot(
                        stage="metadata",
                        current=0,
                        total=0,
                        message="All cataloged media items already have metadata.",
                    )
                )
            return MetadataSummary("completed", 0, paired, 0)

        for start in range(0, total, max(1, batch_size)):
            if pause_controller is not None:
                pause_controller.wait_if_paused(cancel_event)
            elif cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Metadata extraction cancelled.")

            chunk = targets[start : start + max(1, batch_size)]
            try:
                extracted = plugin.extractor.extract_batch(chunk)
                to_upsert = [
                    (rec.id, extracted[rec.abs_path])
                    for rec in chunk
                    if rec.id is not None and rec.abs_path in extracted
                ]
                db.upsert_metadata_batch(to_upsert)
                processed += len(to_upsert)
                errors += len(chunk) - len(to_upsert)
            except Exception as exc:
                errors += len(chunk)
                logger.warning("Metadata batch failed at offset %d: %s", start, exc)

            if progress_cb is not None:
                progress_cb(
                    ProgressSnapshot(
                        stage="metadata",
                        current=min(total, start + len(chunk)),
                        total=total,
                        message=f"Metadata extracted: {processed}/{total} ({paired} Live Photo links)",
                        current_path=chunk[-1].abs_path,
                    )
                )
    except JobCancelledError:
        status = "cancelled"
    except Exception as exc:
        status = "failed"
        errors += 1
        logger.exception("Metadata pipeline failed: %s", exc)

    return MetadataSummary(status, processed, paired, errors)
