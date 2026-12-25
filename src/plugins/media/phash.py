"""Perceptual hashing (pHash / dHash) and Union-Find near-duplicate clustering."""

from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import imagehash
from PIL import Image, ImageOps

from src.core.database import DatabaseManager
from src.core.logging_config import get_logger
from src.core.paths import resolve_binary, to_extended_path
from src.core.threading_utils import JobCancelledError, PauseController, ProgressSnapshot

logger = get_logger(__name__)

_NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


@dataclass(slots=True, frozen=True)
class PhashSummary:
    """Summary returned after computing perceptual hashes and clustering near-duplicates."""

    status: str
    hashed_count: int
    near_groups: int
    near_members: int
    errors: int


def hamming_distance_hex(hex_a: str, hex_b: str) -> int:
    """Compute bit Hamming distance between two equally-sized hex hash strings."""
    return (int(hex_a, 16) ^ int(hex_b, 16)).bit_count()


def extract_video_keyframe(
    video_path: str | Path,
    ffmpeg_path: Path,
    *,
    timestamp_sec: float = 1.0,
) -> Image.Image | None:
    """Extract a single JPEG keyframe from a video via ``ffmpeg`` into memory."""
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        cmd = [
            str(ffmpeg_path),
            "-y",
            "-ss",
            str(timestamp_sec),
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "5",
            str(tmp_path),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=15,
            check=False,
            creationflags=_NO_WINDOW_FLAGS,
        )
        if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            # Retry at 0s for very short clips.
            cmd[3] = "0"
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=15,
                check=False,
                creationflags=_NO_WINDOW_FLAGS,
            )
            if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
                return None
        with Image.open(tmp_path) as img:
            return img.convert("RGB")
    except Exception as exc:
        logger.debug("ffmpeg keyframe failed for %s: %s", video_path, exc)
        return None
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)


def compute_image_phashes(
    path: str | Path,
    *,
    category: str = "photo",
    ffmpeg_path: Path | None = None,
) -> tuple[str | None, str | None]:
    """Compute ``(phash_hex, dhash_hex)`` for a photo or video (via ffmpeg keyframe)."""
    try:
        if category == "video":
            if ffmpeg_path is None:
                return None, None
            img = extract_video_keyframe(path, ffmpeg_path)
            if img is None:
                return None, None
            try:
                return str(imagehash.phash(img)), str(imagehash.dhash(img))
            finally:
                img.close()

        if category != "photo":
            return None, None

        with Image.open(to_extended_path(path)) as img:
            normalized = ImageOps.exif_transpose(img).convert("RGB")
            return str(imagehash.phash(normalized)), str(imagehash.dhash(normalized))
    except Exception as exc:
        logger.debug("Perceptual hash failed for %s: %s", path, exc)
        return None, None


class _UnionFind:
    """Disjoint-set structure for near-duplicate clustering."""

    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def cluster_near_duplicates(
    items: list[dict[str, object]],
    *,
    threshold: int = 6,
) -> list[tuple[str, int, list[tuple[int, int]]]]:
    """Cluster visually similar items by pHash Hamming distance, excluding identical exact copies.

    Returns:
        List of ``(group_key, keeper_file_id, [(file_id, distance), ...])``.
    """
    n = len(items)
    if n < 2:
        return []

    hashes = [int(str(it["phash"]), 16) for it in items]
    uf = _UnionFind(n)

    # Compare pairs of same media category only.
    for i in range(n):
        cat_i = items[i]["category"]
        hi = hashes[i]
        for j in range(i + 1, n):
            if items[j]["category"] != cat_i:
                continue
            dist = (hi ^ hashes[j]).bit_count()
            if dist <= threshold:
                uf.union(i, j)

    clusters: dict[int, list[int]] = defaultdict(list)
    for idx in range(n):
        clusters[uf.find(idx)].append(idx)

    groups: list[tuple[str, int, list[tuple[int, int]]]] = []
    for indices in clusters.values():
        if len(indices) < 2:
            continue
        # Skip clusters that are purely identical BLAKE3 hashes (already handled as exact).
        unique_blake3 = {
            items[idx].get("blake3_hash") for idx in indices if items[idx].get("blake3_hash")
        }
        if len(unique_blake3) == 1 and all(items[idx].get("blake3_hash") for idx in indices):
            continue

        # Prefer highest resolution, then largest file size as keeper.
        def quality_key(idx: int) -> tuple[int, int, int]:
            w = int(items[idx].get("width") or 0)  # type: ignore[arg-type]
            h = int(items[idx].get("height") or 0)  # type: ignore[arg-type]
            sz = int(items[idx].get("file_size") or 0)  # type: ignore[arg-type]
            return (w * h, sz, -int(items[idx]["id"]))  # type: ignore[arg-type]

        keeper_idx = max(indices, key=quality_key)
        keeper_id = int(items[keeper_idx]["id"])  # type: ignore[arg-type]
        keeper_hash = hashes[keeper_idx]
        members = [
            (int(items[idx]["id"]), (keeper_hash ^ hashes[idx]).bit_count())  # type: ignore[arg-type]
            for idx in indices
        ]
        group_key = f"near:{items[keeper_idx]['phash']}:{keeper_id}"
        groups.append((group_key, keeper_id, members))
    return groups


def run_phash_clustering(
    db: DatabaseManager,
    *,
    threshold: int = 6,
    ffmpeg_override: str = "",
    pause_controller: PauseController | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[ProgressSnapshot], None] | None = None,
) -> PhashSummary:
    """Compute missing perceptual hashes and persist near-duplicate clusters to SQLite."""
    ffmpeg_path = resolve_binary("ffmpeg.exe", ffmpeg_override or None)
    hashed = 0
    errors = 0
    status = "completed"

    try:
        with db.read_connection() as conn:
            pending = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT f.id, f.abs_path, f.category
                    FROM files f
                    LEFT JOIN media_metadata m ON m.file_id = f.id
                    WHERE f.is_junk = 0 AND f.category IN ('photo', 'video')
                      AND (m.phash IS NULL OR m.phash = '')
                    ORDER BY f.id ASC
                    """
                ).fetchall()
            ]

        total = len(pending)
        batch: list[tuple[str | None, str | None, int]] = []
        for idx, row in enumerate(pending, start=1):
            if pause_controller is not None:
                pause_controller.wait_if_paused(cancel_event)
            elif cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Perceptual hashing cancelled.")

            ph, dh = compute_image_phashes(
                str(row["abs_path"]),
                category=str(row["category"]),
                ffmpeg_path=ffmpeg_path,
            )
            if ph is not None:
                hashed += 1
                batch.append((ph, dh, int(row["id"])))
            else:
                if row["category"] == "photo":
                    errors += 1

            if len(batch) >= 50:
                db.update_phashes_batch(batch)
                batch.clear()
            if progress_cb is not None and (idx % 10 == 0 or idx == total):
                progress_cb(
                    ProgressSnapshot(
                        stage="phash",
                        current=idx,
                        total=total,
                        message=f"Perceptual hash: {idx}/{total} ({hashed} computed)",
                        current_path=str(row["abs_path"]),
                    )
                )
        if batch:
            db.update_phashes_batch(batch)

        with db.read_connection() as conn:
            all_hashed = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT f.id, f.category, f.file_size, f.blake3_hash, m.phash, m.width, m.height
                    FROM files f
                    JOIN media_metadata m ON m.file_id = f.id
                    WHERE f.is_junk = 0 AND m.phash IS NOT NULL AND m.phash != ''
                    """
                ).fetchall()
            ]

        groups = cluster_near_duplicates(all_hashed, threshold=threshold)
        file_sizes = {int(r["id"]): int(r["file_size"]) for r in all_hashed}
        db.replace_dedup_groups("near", groups, file_sizes)
        near_members = sum(len(m) for _, _, m in groups)

        if progress_cb is not None:
            progress_cb(
                ProgressSnapshot(
                    stage="phash_done",
                    current=1,
                    total=1,
                    message=f"Near-duplicates: {len(groups)} clusters ({near_members} files)",
                )
            )
        return PhashSummary(status, hashed, len(groups), near_members, errors)
    except JobCancelledError:
        return PhashSummary("cancelled", hashed, 0, 0, errors)
    except Exception as exc:
        logger.exception("Perceptual hashing failed: %s", exc)
        return PhashSummary("failed", hashed, 0, 0, errors + 1)
