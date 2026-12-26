"""Safe copy-only exporter with strict 5-step ordering, pre-flight disk check,
stale ``.mvtmp`` cleanup, two-digit collision suffixes, BLAKE3 verification,
destination-only XMP (``PreservedFileName``), and Win32 timestamp preservation.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from blake3 import blake3

from .database import DatabaseManager
from .hasher import FULL_CHUNK_BYTES, compute_blake3_file
from .logging_config import get_logger
from .paths import (
    check_path_warning,
    is_subpath,
    sanitize_windows_name,
    to_display_path,
    to_extended_path,
    truncate_filename_to_budget,
)
from .plugin_base import DomainPlugin, ExportContext, ExportPlanItem
from .threading_utils import JobCancelledError, PauseController, ProgressSnapshot
from .timestamps import apply_capture_timestamp, apply_file_timestamps

logger = get_logger(__name__)


@dataclass(slots=True, frozen=True)
class ExportSummary:
    """Result summary for a dry-run or real export execution."""

    run_id: int
    status: str  # "completed" | "cancelled" | "failed"
    is_dry_run: bool
    planned_count: int
    copied_count: int
    skipped_count: int
    conflict_count: int
    error_count: int
    stale_cleaned: int = 0


def validate_destination_root(destination_root: Path, source_paths: list[str]) -> None:
    """Ensure destination folder never overlaps inside or contains any read-only source."""
    for src in source_paths:
        if is_subpath(destination_root, src):
            raise ValueError(
                f"Destination folder '{destination_root}' cannot be inside read-only source folder '{src}'."
            )
        if is_subpath(src, destination_root):
            raise ValueError(
                f"Destination folder '{destination_root}' cannot contain read-only source folder '{src}'."
            )


def check_destination_free_space(
    destination_root: Path,
    required_bytes: int,
    *,
    safety_margin_bytes: int = 64 * 1024 * 1024,
) -> tuple[int, int]:
    """Verify destination drive has sufficient free space before a real export.

    Returns:
        Tuple ``(free_bytes, needed_bytes_with_margin)``.

    Raises:
        OSError: When free space is lower than ``required_bytes + safety_margin_bytes``.
    """
    probe = Path(to_display_path(destination_root))
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    needed = max(0, int(required_bytes)) + max(0, int(safety_margin_bytes))
    if usage.free < needed:
        free_mb = usage.free / (1024 * 1024)
        need_mb = needed / (1024 * 1024)
        raise OSError(
            f"Insufficient free disk space on '{probe}': {free_mb:.1f} MiB free, "
            f"{need_mb:.1f} MiB required (includes safety margin)."
        )
    return int(usage.free), needed


def cleanup_stale_mvtmp(destination_root: Path, source_paths: list[str] | None = None) -> int:
    """Remove leftover ``*.mvtmp`` staging files strictly inside ``destination_root``."""
    dest = Path(to_display_path(destination_root))
    if source_paths:
        validate_destination_root(dest, source_paths)
    if not dest.exists():
        return 0
    removed = 0
    for dirpath, _, filenames in os.walk(to_extended_path(dest)):
        for name in filenames:
            if name.lower().endswith(".mvtmp"):
                target = Path(dirpath) / name
                try:
                    os.remove(target)
                    removed += 1
                    logger.info("Removed stale staging file: %s", to_display_path(target))
                except OSError as exc:
                    logger.warning("Failed to remove stale staging file %s: %s", target, exc)
    return removed


def _copy_and_hash(
    source_path: str,
    temp_dest_path: str,
    cancel_event: threading.Event | None = None,
) -> str:
    """Copy ``source_path`` to ``temp_dest_path`` in chunks while computing source BLAKE3."""
    hasher = blake3()
    with open(to_extended_path(source_path), "rb") as src_handle, open(
        to_extended_path(temp_dest_path), "wb"
    ) as dst_handle:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Export cancelled during file copy.")
            chunk = src_handle.read(FULL_CHUNK_BYTES)
            if not chunk:
                break
            dst_handle.write(chunk)
            hasher.update(chunk)
        dst_handle.flush()
        os.fsync(dst_handle.fileno())
    return hasher.hexdigest()


class SafeExporter:
    """Builds dry-run export plans and executes verified copy-only exports."""

    def __init__(self, db: DatabaseManager, plugin: DomainPlugin) -> None:
        self._db = db
        self._plugin = plugin

    def build_export_plan(
        self,
        destination_root: str | Path,
        *,
        strategy_name: str,
        naming_template: str,
        skip_exact_duplicates: bool = True,
        split_screenshots: bool = True,
        split_videos: bool = False,
        group_by_platform: bool = False,
        source_folder_ids: list[int] | None = None,
        warn_path_length: int = 240,
        max_path_length: int = 255,
        max_filename_length: int = 120,
        persist_planned_paths: bool = True,
        pause_controller: PauseController | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> list[ExportPlanItem]:
        """Build a deterministic export plan with cancel support and determinate progress.

        When ``source_folder_ids`` is given (per-source custom destination mode),
        deduplication is scoped strictly to those source folders AND verified historical
        exports inside ``destination_root`` so shared files can copy to separate targets.
        """
        dest_root = Path(to_display_path(destination_root))
        if source_folder_ids is not None:
            active_sources = [
                s["path"]
                for s in self._db.list_source_folders(enabled_only=True)
                if int(s["id"]) in set(source_folder_ids)
            ]
            validate_destination_root(dest_root, active_sources)
        else:
            sources = [s["path"] for s in self._db.list_source_folders(enabled_only=True)]
            validate_destination_root(dest_root, sources)

        folder_strategy = self._plugin.get_folder_strategy(strategy_name)
        naming_strategy = self._plugin.get_naming_strategy("template")

        files = self._db.fetch_non_junk_files(source_folder_ids=source_folder_ids)
        total_files = len(files)
        if progress_cb is not None:
            progress_cb(
                ProgressSnapshot(
                    stage="plan",
                    current=0,
                    total=max(1, total_files),
                    message=f"Loading metadata for {total_files:,} file(s)...",
                )
            )
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("Export planning cancelled.")

        if skip_exact_duplicates:
            if source_folder_ids is not None:
                dup_skip_ids = _compute_local_dup_skip_ids(files)
            else:
                dup_skip_ids = self._db.get_exact_duplicate_skip_ids()
            historical_exported = self._db.get_historical_exported_hashes(
                destination_root=str(dest_root)
            )
        else:
            dup_skip_ids = set()
            historical_exported = {}
        keeper_ids = [f.id for f in files if f.id is not None and f.id not in dup_skip_ids]
        metadata_map = self._db.get_metadata_map(keeper_ids)
        enrichment_map = self._db.get_enrichment_map()

        pair_stem_map: dict[str, str] = {}
        context = ExportContext(
            destination_root=dest_root,
            strategy_name=strategy_name,
            naming_template=naming_template,
            split_screenshots=split_screenshots,
            split_videos=split_videos,
            group_by_platform=group_by_platform,
            pair_stem_map=pair_stem_map,
            max_path_length=max_path_length,
            max_filename_length=max_filename_length,
        )

        # Case-insensitive reservation matching Windows NTFS semantics.
        reserved_paths: dict[str, str] = {}
        plan: list[ExportPlanItem] = []
        planned_updates: list[tuple[str, str, int]] = []

        # Photos/RAW precede companion videos so Live Photo and RAW+JPG pairs share one stem.
        ordered_files = sorted(
            files,
            key=lambda f: (
                0 if f.category == "photo" else (1 if f.category == "raw" else 2),
                f.pair_group_id or "",
                f.abs_path.lower(),
            ),
        )

        for idx, record in enumerate(ordered_files, start=1):
            if pause_controller is not None:
                pause_controller.wait_if_paused(cancel_event)
            elif cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Export planning cancelled.")

            fid = record.id or 0
            meta = metadata_map.get(fid)
            enrich = enrichment_map.get(record.blake3_hash) if record.blake3_hash else None

            if fid in dup_skip_ids:
                plan.append(
                    ExportPlanItem(
                        file_id=fid,
                        source_path=record.abs_path,
                        destination_path="",
                        source_size=record.file_size,
                        source_hash=record.blake3_hash,
                        collision_action="skip_duplicate",
                        capture_date=meta.capture_date if meta else None,
                        ctime_ns=record.ctime_ns,
                        mtime_ns=record.mtime_ns,
                        atime_ns=record.atime_ns,
                        metadata=meta,
                        enrichment=enrich,
                        reason="Exact BLAKE3 duplicate (primary retained elsewhere)",
                    )
                )
                if persist_planned_paths and fid:
                    planned_updates.append(("DUPLICATE_SKIP", "", fid))
                if progress_cb is not None and (idx % 50 == 0 or idx == total_files):
                    progress_cb(
                        ProgressSnapshot(
                            stage="plan",
                            current=idx,
                            total=total_files,
                            message=f"Planning {idx:,} / {total_files:,} files...",
                            current_path=record.abs_path,
                        )
                    )
                continue

            # Permanent cross-history dedup: skip files already verified-exported even if original source was deleted!
            if record.blake3_hash and record.blake3_hash in historical_exported:
                prior_dest = historical_exported[record.blake3_hash]
                # Only treat as historical duplicate if this exact file_id wasn't the already-exported file itself
                # whose source is still live (or mark skipped cleanly so we never re-copy duplicates from Source B).
                plan.append(
                    ExportPlanItem(
                        file_id=fid,
                        source_path=record.abs_path,
                        destination_path="",
                        source_size=record.file_size,
                        source_hash=record.blake3_hash,
                        collision_action="skip_duplicate",
                        capture_date=meta.capture_date if meta else None,
                        ctime_ns=record.ctime_ns,
                        mtime_ns=record.mtime_ns,
                        atime_ns=record.atime_ns,
                        metadata=meta,
                        enrichment=enrich,
                        reason=f"Already Exported (Duplicate of Historical Archive: {prior_dest})",
                    )
                )
                if persist_planned_paths and fid:
                    planned_updates.append(("DUPLICATE_SKIP", "", fid))
                continue

            # Skip archived/offline historical rows when planning fresh exports.
            if record.source_missing:
                continue

            rel_folder = folder_strategy.compute_relative_folder(record, meta, context, enrich)
            safe_parts = [
                sanitize_windows_name(p, fallback="misc")
                for p in rel_folder.parts
                if p not in ("", ".", "..", "/", "\\")
            ]
            bucket_label = "/".join(safe_parts) if safe_parts else "."
            target_dir = dest_root.joinpath(*safe_parts) if safe_parts else dest_root

            raw_name = naming_strategy.build_filename(record, meta, context, enrich)
            if record.pair_group_id and record.pair_group_id not in pair_stem_map:
                pair_stem_map[record.pair_group_id] = Path(raw_name).stem

            final_name, truncated = truncate_filename_to_budget(
                target_dir, raw_name, max_total_len=max_path_length
            )
            candidate = target_dir / final_name

            candidate, action, reason = self._resolve_collision(
                candidate=candidate,
                target_dir=target_dir,
                source_path=record.abs_path,
                source_size=record.file_size,
                source_hash=record.blake3_hash,
                reserved_paths=reserved_paths,
                max_path_length=max_path_length,
            )

            norm_key = os.path.normcase(to_display_path(candidate))
            if action != "skip_identical":
                reserved_paths[norm_key] = record.blake3_hash or f"__src__:{record.abs_path}"

            disp_dest = to_display_path(candidate)
            plan.append(
                ExportPlanItem(
                    file_id=fid,
                    source_path=record.abs_path,
                    destination_path=disp_dest,
                    source_size=record.file_size,
                    source_hash=record.blake3_hash,
                    collision_action=action,
                    path_warning=check_path_warning(disp_dest, warn_len=warn_path_length),
                    truncated=truncated,
                    capture_date=meta.capture_date if meta else None,
                    ctime_ns=record.ctime_ns,
                    mtime_ns=record.mtime_ns,
                    atime_ns=record.atime_ns,
                    metadata=meta,
                    enrichment=enrich,
                    reason=reason,
                )
            )
            if persist_planned_paths and fid:
                planned_updates.append((bucket_label, disp_dest, fid))
            if progress_cb is not None and (idx % 50 == 0 or idx == total_files):
                progress_cb(
                    ProgressSnapshot(
                        stage="plan",
                        current=idx,
                        total=total_files,
                        message=f"Planning {idx:,} / {total_files:,} files...",
                        current_path=disp_dest,
                    )
                )

        if persist_planned_paths and planned_updates:
            for start in range(0, len(planned_updates), 250):
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Export planning cancelled.")
                self._db.update_planned_paths(planned_updates[start : start + 250])

        if progress_cb is not None:
            progress_cb(
                ProgressSnapshot(
                    stage="plan_done",
                    current=max(1, total_files),
                    total=max(1, total_files),
                    message=f"Plan ready ({total_files:,} files evaluated)",
                )
            )
        return plan

    def recalc_planned_paths_for_ids(
        self,
        file_ids: list[int],
        destination_root: str | Path,
        *,
        strategy_name: str,
        naming_template: str,
        skip_exact_duplicates: bool = True,
        split_screenshots: bool = True,
        split_videos: bool = False,
        group_by_platform: bool = False,
        max_path_length: int = 255,
        max_filename_length: int = 120,
    ) -> int:
        """Recalculate ``export_bucket`` and ``planned_export_path`` ONLY for specified file IDs.

        Avoids triggering a full 42,000-row ``build_export_plan()`` after single/bulk edits or AI apply.
        """
        if not file_ids:
            return 0
        dest_root = Path(to_display_path(destination_root)) if str(destination_root).strip() else Path("Export")
        records = self._db.fetch_files_by_ids(file_ids)
        if not records:
            return 0
        folder_strategy = self._plugin.get_folder_strategy(strategy_name)
        naming_strategy = self._plugin.get_naming_strategy("template")
        metadata_map = self._db.get_metadata_map([r.id for r in records if r.id is not None])
        enrichment_map = self._db.get_enrichment_map()
        dup_skip_ids = self._db.get_exact_duplicate_skip_ids() if skip_exact_duplicates else set()
        context = ExportContext(
            destination_root=dest_root,
            strategy_name=strategy_name,
            naming_template=naming_template,
            split_screenshots=split_screenshots,
            split_videos=split_videos,
            group_by_platform=group_by_platform,
            pair_stem_map={},
            max_path_length=max_path_length,
            max_filename_length=max_filename_length,
        )
        updates: list[tuple[str, str, int]] = []
        for record in records:
            fid = record.id or 0
            if not fid:
                continue
            if record.is_junk:
                updates.append(("JUNK_EXCLUDED", "", fid))
                continue
            if fid in dup_skip_ids:
                updates.append(("DUPLICATE_SKIP", "", fid))
                continue
            meta = metadata_map.get(fid)
            enrich = enrichment_map.get(record.blake3_hash) if record.blake3_hash else None
            rel_folder = folder_strategy.compute_relative_folder(record, meta, context, enrich)
            safe_parts = [
                sanitize_windows_name(p, fallback="misc")
                for p in rel_folder.parts
                if p not in ("", ".", "..", "/", "\\")
            ]
            bucket_label = "/".join(safe_parts) if safe_parts else "."
            target_dir = dest_root.joinpath(*safe_parts) if safe_parts else dest_root
            raw_name = naming_strategy.build_filename(record, meta, context, enrich)
            final_name, _ = truncate_filename_to_budget(
                target_dir, raw_name, max_total_len=max_path_length
            )
            updates.append((bucket_label, to_display_path(target_dir / final_name), fid))
        self._db.update_planned_paths(updates)
        return len(updates)

    def _resolve_collision(
        self,
        *,
        candidate: Path,
        target_dir: Path,
        source_path: str,
        source_size: int,
        source_hash: str | None,
        reserved_paths: dict[str, str],
        max_path_length: int,
    ) -> tuple[Path, str, str]:
        """Resolve intra-plan and on-disk collisions using two-digit ``_01``/``_02`` suffixes."""
        stem = candidate.stem
        suffix = candidate.suffix
        attempt = 0
        current = candidate
        action = "copy"
        reason = ""

        while True:
            key = os.path.normcase(to_display_path(current))
            if key in reserved_paths:
                existing_marker = reserved_paths[key]
                if source_hash and existing_marker == source_hash:
                    return current, "skip_identical", "Already planned with identical BLAKE3 hash"
                attempt += 1
                next_name, _ = truncate_filename_to_budget(
                    target_dir, f"{stem}_{attempt:02d}{suffix}", max_total_len=max_path_length
                )
                current = target_dir / next_name
                action = "rename_suffix"
                reason = "Collision inside export plan"
                continue

            ext_current = to_extended_path(current)
            if os.path.exists(ext_current):
                try:
                    existing_size = os.path.getsize(ext_current)
                    if existing_size == source_size:
                        src_digest = source_hash or compute_blake3_file(source_path)
                        dst_digest = compute_blake3_file(current)
                        if src_digest == dst_digest:
                            return current, "skip_identical", "Destination already exists with identical hash"
                except OSError as exc:
                    logger.warning("Could not compare existing destination %s: %s", current, exc)

                attempt += 1
                next_name, _ = truncate_filename_to_budget(
                    target_dir, f"{stem}_{attempt:02d}{suffix}", max_total_len=max_path_length
                )
                current = target_dir / next_name
                action = "rename_suffix"
                reason = "Destination filename exists with different content"
                continue

            return current, action, reason

    def execute_export(
        self,
        plan: list[ExportPlanItem],
        destination_root: str | Path,
        *,
        strategy_name: str,
        naming_template: str,
        dry_run: bool = True,
        write_xmp_sidecars: bool = False,
        embed_xmp_tags: bool = True,
        write_ai_xmp: bool = True,
        sidecar_for_raw: bool = True,
        resume_skip_verified: bool = True,
        preserve_timestamps: bool = True,
        use_capture_date_for_timestamps: bool = False,
        disk_space_margin_bytes: int = 64 * 1024 * 1024,
        pause_controller: PauseController | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> ExportSummary:
        """Execute a planned export strictly following the 5-step verified copy sequence.

        Sequence for every real copied file:
            1. Copy source bytes to ``<dest>.mvtmp``
            2. Verify full BLAKE3 hash of ``.mvtmp`` against source
            3. Atomic rename ``.mvtmp`` -> final destination
            4. Write XMP ``PreservedFileName`` (embedded or sidecar); record ``post_xmp_hash``
               if embedded XMP altered destination bytes
            5. Apply Win32 Creation/Modified/Accessed timestamps on destination (and sidecar)
        """
        dest_root = Path(to_display_path(destination_root))
        sources = [s["path"] for s in self._db.list_source_folders(enabled_only=True)]
        validate_destination_root(dest_root, sources)

        stale_cleaned = 0
        verified_map: dict[str, tuple[str | None, int]] = {}
        if not dry_run:
            stale_cleaned = cleanup_stale_mvtmp(dest_root, source_paths=sources)
            if resume_skip_verified:
                verified_map = self._db.get_verified_exported_map(str(dest_root))
            required_bytes = sum(
                item.source_size
                for item in plan
                if item.collision_action in {"copy", "rename_suffix"}
                and not _is_already_verified_on_disk(item, verified_map)
            )
            check_destination_free_space(
                dest_root,
                required_bytes,
                safety_margin_bytes=disk_space_margin_bytes,
            )

        total_bytes = sum(
            item.source_size
            for item in plan
            if item.collision_action in {"copy", "rename_suffix"}
        )
        bytes_done = 0
        t_start = time.monotonic()

        run_id = self._db.create_export_run(
            strategy_name=strategy_name,
            naming_template=naming_template,
            destination_root=str(dest_root),
            is_dry_run=dry_run,
            write_xmp=write_xmp_sidecars or embed_xmp_tags,
            preserve_timestamps=preserve_timestamps,
            planned_count=len(plan),
        )

        copied = 0
        skipped = 0
        conflicts = 0
        errors = 0
        status = "completed"
        total = len(plan)

        try:
            for idx, item in enumerate(plan, start=1):
                if pause_controller is not None:
                    pause_controller.wait_if_paused(cancel_event)
                elif cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Export cancelled.")

                if item.collision_action in {"skip_duplicate", "skip_identical"}:
                    skipped += 1
                    self._db.record_export_item(
                        export_run_id=run_id,
                        file_id=item.file_id,
                        source_path=item.source_path,
                        destination_path=item.destination_path,
                        collision_action=item.collision_action,
                        status="skipped",
                        source_hash=item.source_hash,
                        error_message=item.reason,
                    )
                    if progress_cb is not None and (idx % 20 == 0 or idx == total):
                        progress_cb(
                            ProgressSnapshot(
                                stage="export",
                                current=idx,
                                total=total,
                                message=f"{'Dry-run' if dry_run else 'Export'} {idx}/{total} (copied {copied}, skipped {skipped})",
                                current_path=item.source_path,
                            )
                        )
                    continue

                if item.collision_action == "rename_suffix":
                    conflicts += 1

                if dry_run:
                    self._db.record_export_item(
                        export_run_id=run_id,
                        file_id=item.file_id,
                        source_path=item.source_path,
                        destination_path=item.destination_path,
                        collision_action=item.collision_action,
                        status="dry_run",
                        source_hash=item.source_hash,
                        error_message=item.reason,
                    )
                    if progress_cb is not None and (idx % 20 == 0 or idx == total):
                        progress_cb(
                            ProgressSnapshot(
                                stage="export",
                                current=idx,
                                total=total,
                                message=f"Dry-run preview {idx}/{total}",
                                current_path=item.destination_path,
                            )
                        )
                    continue

                # Resumable export: skip destination files already verified in prior runs.
                if (
                    not dry_run
                    and resume_skip_verified
                    and _is_already_verified_on_disk(item, verified_map)
                ):
                    skipped += 1
                    bytes_done += item.source_size
                    self._db.record_export_item(
                        export_run_id=run_id,
                        file_id=item.file_id,
                        source_path=item.source_path,
                        destination_path=item.destination_path,
                        collision_action="skip_verified_resume",
                        status="skipped",
                        source_hash=item.source_hash,
                        dest_hash=item.source_hash,
                        verified_copy_hash_match=True,
                        error_message="Already copied and verified in a previous export run",
                    )
                    if progress_cb is not None and (idx % 10 == 0 or idx == total):
                        _emit_export_progress(
                            progress_cb, idx, total, copied, skipped, errors, bytes_done, total_bytes, t_start, item.destination_path
                        )
                    continue

                dest_path = Path(item.destination_path)
                temp_path = dest_path.with_name(dest_path.name + ".mvtmp")
                xmp_written = False
                sidecar_path: Path | None = None
                modified_bytes = False
                post_xmp_hash: str | None = None
                timestamps_ok = False
                verified_match = False

                try:
                    os.makedirs(to_extended_path(dest_path.parent), exist_ok=True)
                    # Step 1: Copy to .mvtmp
                    src_hash_live = _copy_and_hash(
                        item.source_path, str(temp_path), cancel_event=cancel_event
                    )
                    if item.source_hash and src_hash_live != item.source_hash:
                        raise OSError(
                            f"Source changed during export (expected {item.source_hash[:12]}, got {src_hash_live[:12]})."
                        )
                    # Step 2: Verify BLAKE3 against source
                    dst_hash = compute_blake3_file(temp_path, cancel_event=cancel_event)
                    if dst_hash != src_hash_live:
                        raise OSError(
                            f"BLAKE3 verification failed (src={src_hash_live[:12]}, dst={dst_hash[:12]})."
                        )
                    verified_match = True
                    # Step 3: Atomic rename to final destination
                    os.replace(to_extended_path(temp_path), to_extended_path(dest_path))

                    # Step 4: Write XMP PreservedFileName (+ AI summary/tags/event + location; dates untouched)
                    if write_xmp_sidecars or embed_xmp_tags:
                        orig_filename = Path(item.source_path).name
                        xmp_written, sidecar_path, modified_bytes = (
                            self._plugin.extractor.write_destination_metadata_ex(
                                dest_path,
                                item.metadata,
                                item.enrichment,
                                embed_tags=embed_xmp_tags,
                                original_filename=orig_filename,
                                write_sidecar=write_xmp_sidecars,
                                sidecar_for_raw=sidecar_for_raw,
                                write_ai_xmp=write_ai_xmp,
                            )
                        )
                        if modified_bytes:
                            post_xmp_hash = compute_blake3_file(dest_path, cancel_event=cancel_event)
                        else:
                            post_xmp_hash = dst_hash
                    else:
                        post_xmp_hash = dst_hash

                    # Step 5: Restore Win32 Creation/Modified/Accessed timestamps on dest (+ sidecar)
                    if preserve_timestamps:
                        if (
                            use_capture_date_for_timestamps
                            and item.capture_date
                            and item.metadata is not None
                            and item.metadata.date_confidence in {"high", "medium"}
                        ):
                            timestamps_ok = apply_capture_timestamp(dest_path, item.capture_date)
                            if sidecar_path is not None and sidecar_path.exists():
                                apply_capture_timestamp(sidecar_path, item.capture_date)
                        else:
                            timestamps_ok = apply_file_timestamps(
                                dest_path, item.ctime_ns, item.mtime_ns, item.atime_ns
                            )
                            if sidecar_path is not None and sidecar_path.exists():
                                apply_file_timestamps(
                                    sidecar_path, item.ctime_ns, item.mtime_ns, item.atime_ns
                                )

                    copied += 1
                    bytes_done += item.source_size
                    self._db.record_export_item(
                        export_run_id=run_id,
                        file_id=item.file_id,
                        source_path=item.source_path,
                        destination_path=item.destination_path,
                        collision_action=item.collision_action,
                        status="copied",
                        source_hash=src_hash_live,
                        dest_hash=dst_hash,
                        verified_copy_hash_match=verified_match,
                        post_xmp_hash=post_xmp_hash,
                        sidecar_path=str(sidecar_path) if sidecar_path else "",
                        xmp_written=xmp_written,
                        timestamps_applied=timestamps_ok,
                    )
                except JobCancelledError:
                    _safe_remove(temp_path)
                    raise
                except Exception as exc:
                    _safe_remove(temp_path)
                    errors += 1
                    logger.warning(
                        "Failed to export %s -> %s: %s",
                        item.source_path,
                        item.destination_path,
                        exc,
                    )
                    self._db.record_export_item(
                        export_run_id=run_id,
                        file_id=item.file_id,
                        source_path=item.source_path,
                        destination_path=item.destination_path,
                        collision_action=item.collision_action,
                        status="failed",
                        source_hash=item.source_hash,
                        verified_copy_hash_match=verified_match,
                        error_message=str(exc),
                    )

                if progress_cb is not None and (idx % 2 == 0 or idx == total):
                    _emit_export_progress(
                        progress_cb, idx, total, copied, skipped, errors, bytes_done, total_bytes, t_start, item.destination_path
                    )

        except JobCancelledError:
            status = "cancelled"
            if not dry_run:
                stale_cleaned += cleanup_stale_mvtmp(dest_root, source_paths=sources)
            logger.info("Export run %d cancelled.", run_id)
        except Exception as exc:
            status = "failed"
            errors += 1
            if not dry_run:
                stale_cleaned += cleanup_stale_mvtmp(dest_root, source_paths=sources)
            logger.exception("Export run %d failed: %s", run_id, exc)
        finally:
            self._db.finish_export_run(
                run_id,
                status=status,
                copied_count=copied,
                skipped_count=skipped,
                conflict_count=conflicts,
                error_count=errors,
            )

        return ExportSummary(
            run_id=run_id,
            status=status,
            is_dry_run=dry_run,
            planned_count=total,
            copied_count=copied,
            skipped_count=skipped,
            conflict_count=conflicts,
            error_count=errors,
            stale_cleaned=stale_cleaned,
        )


def _is_already_verified_on_disk(
    item: ExportPlanItem, verified_map: dict[str, tuple[str | None, int]]
) -> bool:
    if not verified_map or not item.destination_path:
        return False
    norm = os.path.normcase(to_display_path(item.destination_path))
    entry = verified_map.get(norm)
    if entry is None:
        return False
    prev_hash, prev_size = entry
    if item.source_hash and prev_hash and item.source_hash != prev_hash:
        return False
    if prev_size and item.source_size != prev_size:
        return False
    return os.path.exists(to_extended_path(item.destination_path))


def _emit_export_progress(
    progress_cb: Callable[[ProgressSnapshot], None],
    current: int,
    total: int,
    copied: int,
    skipped: int,
    errors: int,
    bytes_done: int,
    bytes_total: int,
    t_start: float,
    current_path: str,
) -> None:
    elapsed = max(0.001, time.monotonic() - t_start)
    speed_mbps = (bytes_done / (1024 * 1024)) / elapsed
    remaining = max(0, bytes_total - bytes_done)
    eta_sec = (remaining / (bytes_done / elapsed)) if bytes_done > 0 else None
    eta_str = f" · ETA {int(eta_sec // 60)}m{int(eta_sec % 60):02d}s" if eta_sec is not None else ""
    msg = (
        f"Exported {copied:,} ({skipped:,} skipped, {errors:,} err) · "
        f"{bytes_done / (1024**3):.2f}/{bytes_total / (1024**3):.2f} GiB · "
        f"{speed_mbps:.1f} MiB/s{eta_str}"
    )
    progress_cb(
        ProgressSnapshot(
            stage="export",
            current=current,
            total=total,
            message=msg,
            current_path=current_path,
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            speed_mbps=speed_mbps,
            eta_sec=eta_sec,
        )
    )


def _compute_local_dup_skip_ids(files: list[object]) -> set[int]:
    """Select exact BLAKE3 duplicate skip IDs strictly within a target's source slice."""
    by_hash: dict[str, list[object]] = {}
    for f in files:
        h = getattr(f, "blake3_hash", None)
        fid = getattr(f, "id", None)
        if not h or fid is None:
            continue
        by_hash.setdefault(str(h), []).append(f)

    skip_ids: set[int] = set()
    for members in by_hash.values():
        if len(members) <= 1:
            continue
        # Prefer keeper flagged is_primary, else shortest clean path, then lowest ID.
        ordered = sorted(
            members,
            key=lambda m: (
                0 if getattr(m, "is_primary", False) else 1,
                len(str(getattr(m, "abs_path", ""))),
                int(getattr(m, "id", 0) or 0),
            ),
        )
        for dup in ordered[1:]:
            skip_ids.add(int(getattr(dup, "id", 0) or 0))
    return skip_ids


def _safe_remove(path: Path) -> None:
    """Remove an incomplete ``.mvtmp`` staging file inside destination only."""
    try:
        ext = to_extended_path(path)
        if os.path.exists(ext):
            os.remove(ext)
    except OSError as exc:
        logger.debug("Could not remove staging file %s: %s", path, exc)
