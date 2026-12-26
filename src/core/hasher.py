"""Two-stage cryptographic deduplication engine using BLAKE3.

Stage 0: Group non-junk files by exact ``file_size`` (unique sizes need zero disk reads).
Stage 1: Compute partial BLAKE3 hash (64 KiB head + 64 KiB tail + big-endian uint64 size).
Stage 2: Compute full streaming BLAKE3 hash (1 MiB chunks) only for partial-hash collisions.
"""

from __future__ import annotations

import json
import os
import re
import struct
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from blake3 import blake3

from .database import DatabaseManager
from .logging_config import get_logger
from .paths import to_extended_path
from .threading_utils import JobCancelledError, PauseController, ProgressSnapshot

logger = get_logger(__name__)

PARTIAL_CHUNK_BYTES = 64 * 1024  # 64 KiB head + 64 KiB tail
FULL_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming buffer


@dataclass(slots=True, frozen=True)
class DedupSummary:
    """Summary metrics from a two-stage BLAKE3 deduplication run."""

    status: str  # "completed" | "cancelled" | "failed"
    unique_size_files: int
    partial_hashed: int
    full_hashed: int
    duplicate_groups: int
    duplicate_files: int
    reclaimable_bytes: int
    errors: int


def compute_partial_blake3(
    path: str | Path,
    file_size: int,
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    """Compute partial BLAKE3 hash (size header + first 64 KiB + last 64 KiB).

    Files smaller than or equal to ``2 * PARTIAL_CHUNK_BYTES`` read the full content once.
    """
    hasher = blake3()
    hasher.update(struct.pack(">Q", max(0, file_size)))
    ext = to_extended_path(path)
    with open(ext, "rb") as handle:
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("Hashing cancelled.")
        head = handle.read(PARTIAL_CHUNK_BYTES)
        hasher.update(head)
        if file_size > PARTIAL_CHUNK_BYTES:
            if file_size > PARTIAL_CHUNK_BYTES * 2:
                handle.seek(file_size - PARTIAL_CHUNK_BYTES)
            tail = handle.read(PARTIAL_CHUNK_BYTES)
            hasher.update(tail)
    return hasher.hexdigest()


def compute_blake3_file(
    path: str | Path,
    *,
    cancel_event: threading.Event | None = None,
    chunk_size: int = FULL_CHUNK_BYTES,
) -> str:
    """Compute full streaming BLAKE3 hex digest for a file in read-only binary mode."""
    hasher = blake3()
    ext = to_extended_path(path)
    with open(ext, "rb") as handle:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Hashing cancelled.")
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


_SOCIAL_PATH_RE = re.compile(
    r"(whatsapp|telegram|signal|instagram|facebook|snapchat|messenger|wechat|viber|downloads|cache)",
    re.IGNORECASE,
)
_DEVICE_PATH_RE = re.compile(
    r"(iphone|pixel|galaxy|samsung|oneplus|dcim|camera|canon|nikon|sony|fujifilm|gopro|dji)",
    re.IGNORECASE,
)


def score_primary_candidate(member: dict[str, object]) -> tuple[int, int, int, int, int, str, int]:
    """Return a deterministic ranking key (higher wins for scores, inverted for min-selection).

    Ranking priority:
        1. Richer EXIF metadata (key count + presence of date/make/model/exposure)
        2. Non-social-app folder path (penalize WhatsApp, Telegram, Downloads, etc.)
        3. Recognizable device/camera folder name (DCIM, iPhone, Pixel, Canon, etc.)
        4. Earliest filesystem timestamp (``min(mtime_ns, ctime_ns)`` where positive)
        5. Shortest clean path (tie-broken by lowercase path, then lowest ID)
    """
    exif_richness = 0
    raw_exif = member.get("raw_exif_json")
    if isinstance(raw_exif, str) and raw_exif not in ("", "{}"):
        try:
            parsed = json.loads(raw_exif)
            if isinstance(parsed, dict):
                exif_richness += len(parsed)
        except ValueError:
            pass
    for field in ("capture_date", "camera_make", "camera_model"):
        if member.get(field):
            exif_richness += 5

    path = str(member["abs_path"])
    is_non_social = 0 if _SOCIAL_PATH_RE.search(path) else 1
    has_device_folder = 1 if _DEVICE_PATH_RE.search(path) else 0

    ts_candidates = [
        int(member[k])  # type: ignore[arg-type]
        for k in ("mtime_ns", "ctime_ns")
        if member.get(k) and int(member[k]) > 0  # type: ignore[arg-type]
    ]
    earliest_ts = min(ts_candidates) if ts_candidates else (1 << 62)

    return (
        -exif_richness,
        -is_non_social,
        -has_device_folder,
        earliest_ts,
        len(path),
        path.lower(),
        int(member["id"]),  # type: ignore[arg-type]
    )


def _default_keeper_id(members: list[dict[str, object]]) -> int:
    """Pick the deterministic primary file ID across an exact duplicate group."""
    return int(min(members, key=score_primary_candidate)["id"])  # type: ignore[arg-type]


class TwoStageHasher:
    """Executes size -> partial BLAKE3 -> full BLAKE3 deduplication against SQLite."""

    def __init__(self, db: DatabaseManager, *, commit_batch: int = 100) -> None:
        self._db = db
        self._commit_batch = max(10, commit_batch)

    def run(
        self,
        *,
        hash_unique_files: bool = False,
        keeper_selector: Callable[[list[dict[str, object]]], int] | None = None,
        pause_controller: PauseController | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> DedupSummary:
        """Run two-stage deduplication across all non-junk cataloged files.

        Args:
            hash_unique_files: When True, also compute full BLAKE3 hashes for unique-size
                files (useful for content-addressed AI caching and export verification).
            keeper_selector: Optional callback choosing the keeper ``file_id`` per group.
        """
        selector = keeper_selector or _default_keeper_id
        unique_size_count = 0
        partial_count = 0
        full_count = 0
        errors = 0
        status = "completed"

        try:
            with self._db.read_connection() as conn:
                rows = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT f.id, f.abs_path, f.file_size, f.mtime_ns, f.partial_hash, f.blake3_hash,
                               COALESCE(f.source_missing, 0) AS source_missing,
                               COALESCE(sf.is_archived, 0) AS is_archived
                        FROM files f
                        LEFT JOIN source_folders sf ON sf.id = f.source_folder_id
                        WHERE f.is_junk = 0 AND f.file_size > 0
                        ORDER BY f.file_size ASC, f.id ASC
                        """
                    ).fetchall()
                ]

            by_size: dict[int, list[dict[str, object]]] = defaultdict(list)
            for row in rows:
                by_size[int(row["file_size"])].append(row)  # type: ignore[arg-type]

            candidate_rows: list[dict[str, object]] = []
            unique_rows: list[dict[str, object]] = []
            for group in by_size.values():
                if len(group) >= 2:
                    candidate_rows.extend(group)
                else:
                    unique_rows.extend(group)

            unique_size_count = len(unique_rows)
            if unique_rows and not hash_unique_files:
                self._db.mark_hash_stage_unique([int(r["id"]) for r in unique_rows])  # type: ignore[arg-type]

            # Stage 1: Partial hash for same-size candidates.
            partial_updates: list[tuple[str, int]] = []
            full_updates_small: list[tuple[str, int]] = []
            total_stage1 = len(candidate_rows)
            for idx, row in enumerate(candidate_rows, start=1):
                if pause_controller is not None:
                    pause_controller.wait_if_paused(cancel_event)
                elif cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Hashing cancelled.")

                fid = int(row["id"])  # type: ignore[arg-type]
                fsize = int(row["file_size"])  # type: ignore[arg-type]
                path = str(row["abs_path"])

                if row.get("partial_hash"):
                    continue
                # Never fail or spam errors on archived/offline historical rows — keep their stored hashes!
                if row.get("source_missing") or row.get("is_archived") or not os.path.exists(to_extended_path(path)):
                    continue

                try:
                    if fsize <= PARTIAL_CHUNK_BYTES * 2:
                        # Small enough to read fully in one pass.
                        digest = compute_blake3_file(path, cancel_event=cancel_event)
                        row["partial_hash"] = digest
                        row["blake3_hash"] = digest
                        partial_updates.append((digest, fid))
                        full_updates_small.append((digest, fid))
                        partial_count += 1
                        full_count += 1
                    else:
                        pdigest = compute_partial_blake3(path, fsize, cancel_event=cancel_event)
                        row["partial_hash"] = pdigest
                        partial_updates.append((pdigest, fid))
                        partial_count += 1
                except JobCancelledError:
                    raise
                except OSError as exc:
                    errors += 1
                    logger.warning("Partial hash failed for %s: %s", path, exc)

                if len(partial_updates) >= self._commit_batch:
                    self._db.update_partial_hashes(partial_updates)
                    partial_updates.clear()
                if len(full_updates_small) >= self._commit_batch:
                    self._db.update_full_hashes(full_updates_small)
                    full_updates_small.clear()
                if progress_cb is not None and (idx % 20 == 0 or idx == total_stage1):
                    progress_cb(
                        ProgressSnapshot(
                            stage="hash_partial",
                            current=idx,
                            total=total_stage1,
                            message=f"Partial hash: {idx}/{total_stage1} same-size candidates",
                            current_path=path,
                        )
                    )

            if partial_updates:
                self._db.update_partial_hashes(partial_updates)
            if full_updates_small:
                self._db.update_full_hashes(full_updates_small)

            # Stage 2: Full hash for partial-hash collisions (+ optional unique files).
            by_partial: dict[tuple[int, str], list[dict[str, object]]] = defaultdict(list)
            for row in candidate_rows:
                ph = row.get("partial_hash")
                if ph:
                    by_partial[(int(row["file_size"]), str(ph))].append(row)  # type: ignore[arg-type]

            full_targets: list[dict[str, object]] = []
            for pgroup in by_partial.values():
                if len(pgroup) >= 2:
                    full_targets.extend(r for r in pgroup if not r.get("blake3_hash"))
            if hash_unique_files:
                full_targets.extend(r for r in unique_rows if not r.get("blake3_hash"))

            full_updates: list[tuple[str, int]] = []
            total_stage2 = len(full_targets)
            for idx, row in enumerate(full_targets, start=1):
                if pause_controller is not None:
                    pause_controller.wait_if_paused(cancel_event)
                elif cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Hashing cancelled.")

                fid = int(row["id"])  # type: ignore[arg-type]
                path = str(row["abs_path"])
                if row.get("blake3_hash"):
                    continue
                if row.get("source_missing") or row.get("is_archived") or not os.path.exists(to_extended_path(path)):
                    continue
                try:
                    digest = compute_blake3_file(path, cancel_event=cancel_event)
                    row["blake3_hash"] = digest
                    full_updates.append((digest, fid))
                    full_count += 1
                except JobCancelledError:
                    raise
                except OSError as exc:
                    errors += 1
                    logger.warning("Full BLAKE3 hash failed for %s: %s", path, exc)

                if len(full_updates) >= self._commit_batch:
                    self._db.update_full_hashes(full_updates)
                    full_updates.clear()
                if progress_cb is not None and (idx % 10 == 0 or idx == total_stage2):
                    progress_cb(
                        ProgressSnapshot(
                            stage="hash_full",
                            current=idx,
                            total=total_stage2,
                            message=f"Full BLAKE3: {idx}/{total_stage2}",
                            current_path=path,
                        )
                    )

            if full_updates:
                self._db.update_full_hashes(full_updates)

            # Build exact duplicate groups from persisted full hashes + metadata richness.
            with self._db.read_connection() as conn:
                hashed_rows = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT f.id, f.abs_path, f.file_size, f.mtime_ns, f.ctime_ns, f.blake3_hash,
                               m.capture_date, m.camera_make, m.camera_model, m.raw_exif_json
                        FROM files f
                        LEFT JOIN media_metadata m ON m.file_id = f.id
                        WHERE f.is_junk = 0 AND f.blake3_hash IS NOT NULL
                        """
                    ).fetchall()
                ]

            by_full: dict[str, list[dict[str, object]]] = defaultdict(list)
            file_sizes: dict[int, int] = {}
            for r in hashed_rows:
                fid = int(r["id"])  # type: ignore[arg-type]
                file_sizes[fid] = int(r["file_size"])  # type: ignore[arg-type]
                by_full[str(r["blake3_hash"])].append(r)

            groups: list[tuple[str, int, list[tuple[int, int]]]] = []
            dup_files = 0
            reclaimable = 0
            for digest, members in by_full.items():
                if len(members) < 2:
                    continue
                keeper_id = selector(members)
                groups.append((digest, keeper_id, [(int(m["id"]), 0) for m in members]))  # type: ignore[arg-type]
                dup_files += len(members) - 1
                reclaimable += max(
                    0,
                    sum(file_sizes.get(int(m["id"]), 0) for m in members)  # type: ignore[arg-type]
                    - file_sizes.get(keeper_id, 0),
                )

            self._db.replace_dedup_groups("exact", groups, file_sizes)

            if progress_cb is not None:
                progress_cb(
                    ProgressSnapshot(
                        stage="hash_done",
                        current=1,
                        total=1,
                        message=(
                            f"Dedup complete: {len(groups)} exact groups, "
                            f"{dup_files} redundant copies, {reclaimable / (1024*1024):.1f} MiB reclaimable"
                        ),
                    )
                )

            return DedupSummary(
                status=status,
                unique_size_files=unique_size_count,
                partial_hashed=partial_count,
                full_hashed=full_count,
                duplicate_groups=len(groups),
                duplicate_files=dup_files,
                reclaimable_bytes=reclaimable,
                errors=errors,
            )

        except JobCancelledError:
            status = "cancelled"
            logger.info("Deduplication job cancelled.")
            return DedupSummary(status, unique_size_count, partial_count, full_count, 0, 0, 0, errors)
        except Exception as exc:
            status = "failed"
            logger.exception("Deduplication job failed: %s", exc)
            return DedupSummary(status, unique_size_count, partial_count, full_count, 0, 0, 0, errors + 1)
