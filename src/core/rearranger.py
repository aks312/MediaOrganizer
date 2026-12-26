"""Safe, same-drive atomic in-place destination rearranger & renamer (zero re-copy from sources).

Moves/renames already-exported files inside a destination root (e.g., ``H:\\Media``) to match
a new folder layout, platform grouping setting, or renamed/merged device names while:
    - Building a dry-run preview first (``old_path -> new_path``)
    - Handling case-only Windows renames and A->B->A swaps via temporary intermediate names
    - Resolving collisions cleanly with ``_01`` / ``_02`` suffixes (never overwriting!)
    - Moving companion ``.xmp`` sidecars right alongside media files
    - Preserving Windows Win32 Creation/Modified/Accessed timestamps
    - Updating ``export_items`` & ``files`` in SQLite per batch + logging in ``rearrange_logs``
    - Safely cleaning up empty old subdirectories inside the destination root
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .database import DatabaseManager
from .logging_config import get_logger
from .paths import (
    sanitize_windows_name,
    to_display_path,
    to_extended_path,
    truncate_filename_to_budget,
)
from .plugin_base import DomainPlugin, EnrichmentResult, ExportContext, FileRecord, MetadataRecord
from .threading_utils import JobCancelledError, PauseController, ProgressSnapshot
from .timestamps import apply_file_timestamps, read_file_timestamps
from .trash import move_to_recycle_bin

logger = get_logger(__name__)


@dataclass(slots=True, frozen=True)
class RearrangePlanItem:
    """One planned in-place move/rename inside an existing export destination."""

    export_item_id: int
    file_id: int
    old_dest_path: str
    new_dest_path: str
    old_sidecar_path: str
    new_sidecar_path: str
    bucket_label: str
    file_size: int
    action: str  # "move" | "rename_collision" | "unchanged" | "missing_on_disk"
    reason: str = ""


@dataclass(slots=True, frozen=True)
class RearrangePlan:
    """Dry-run summary returned before moving any exported file on disk."""

    destination_root: str
    items: list[RearrangePlanItem]
    move_count: int
    unchanged_count: int
    missing_count: int
    collision_count: int


@dataclass(slots=True, frozen=True)
class RearrangeSummary:
    """Outcome summary returned after executing an in-place rearrange run."""

    run_id: str
    status: str  # "completed" | "cancelled" | "failed"
    moved_count: int
    unchanged_count: int
    missing_count: int
    error_count: int
    empty_dirs_removed: int
    errors: list[str] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class SyncPlanItem:
    """One planned action during Sync & Rearrange of an exported destination."""

    export_item_id: int
    file_id: int
    old_dest_path: str
    new_dest_path: str
    old_sidecar_path: str
    new_sidecar_path: str
    bucket_label: str
    file_size: int
    action: str  # "move" | "rename_collision" | "recycle_junk" | "unchanged" | "missing_on_disk"
    reason: str = ""


@dataclass(slots=True, frozen=True)
class SyncPlan:
    """Full dry-run catalog-to-destination sync plan."""

    destination_root: str
    items: list[SyncPlanItem]
    move_count: int
    rename_count: int
    recycle_junk_count: int
    recycle_junk_bytes: int
    unchanged_count: int
    missing_count: int
    collision_count: int
    unexported_eligible_count: int = 0


@dataclass(slots=True, frozen=True)
class SyncSummary:
    """Outcome summary after executing a Sync & Rearrange run."""

    run_id: str
    status: str  # "completed" | "cancelled" | "failed"
    moved_count: int
    recycled_junk_count: int
    recycled_junk_bytes: int
    unchanged_count: int
    missing_count: int
    error_count: int
    empty_dirs_removed: int
    errors: list[str] = field(default_factory=list)


def _row_to_dtos(row: dict[str, Any]) -> tuple[FileRecord, MetadataRecord, EnrichmentResult | None]:
    rec = FileRecord(
        id=int(row["file_id"] or 0),
        source_folder_id=int(row["source_folder_id"] or 0),
        abs_path=str(row["source_path"] or ""),
        rel_path=str(row["rel_path"] or ""),
        file_name=str(row["file_name"] or Path(str(row["source_path"] or "")).name),
        extension=str(row["extension"] or Path(str(row["destination_path"] or "")).suffix).lower(),
        file_type=str(row["file_type"] or ""),
        category=str(row["category"] or "photo"),
        file_size=int(row["file_size"] or 0),
        mtime_ns=int(row["mtime_ns"] or 0),
        ctime_ns=int(row["ctime_ns"] or 0),
        atime_ns=int(row["atime_ns"] or 0),
        blake3_hash=row.get("source_hash") or row.get("blake3_hash"),
        pair_group_id=row.get("pair_group_id"),
        device_platform=str(row.get("device_platform") or "Other"),
        capture_app=str(row.get("capture_app") or ""),
        is_downloaded_video=bool(row.get("is_downloaded_video", 0)),
        is_social_media=bool(row.get("is_social_media", 0)),
    )
    meta = MetadataRecord(
        capture_date=row.get("capture_date"),
        date_source=str(row.get("date_source") or "none"),
        date_confidence=str(row.get("date_confidence") or "none"),
        camera_make=row.get("camera_make"),
        camera_model=row.get("camera_model"),
        normalized_device=row.get("normalized_device"),
        device_source=str(row.get("device_source") or "none"),
        device_platform=str(row.get("device_platform") or "Other"),
        capture_app=str(row.get("capture_app") or ""),
        is_downloaded_video=bool(row.get("is_downloaded_video", 0)),
        is_social_media=bool(row.get("is_social_media", 0)),
        width=int(row["width"]) if row.get("width") is not None else None,
        height=int(row["height"]) if row.get("height") is not None else None,
        duration_sec=float(row["duration_sec"]) if row.get("duration_sec") is not None else None,
        video_codec=row.get("video_codec"),
        audio_codec=row.get("audio_codec"),
        frame_rate=float(row["frame_rate"]) if row.get("frame_rate") is not None else None,
        gps_lat=float(row["gps_lat"]) if row.get("gps_lat") is not None else None,
        gps_lon=float(row["gps_lon"]) if row.get("gps_lon") is not None else None,
        location_place=row.get("location_place"),
        location_city=row.get("location_city"),
        location_district=row.get("location_district"),
        location_state=row.get("location_state"),
        location_country=row.get("location_country"),
        location_country_code=row.get("location_country_code"),
        location_source=row.get("location_source"),
        orientation=row.get("orientation"),
        is_screenshot=bool(row.get("is_screenshot")),
        screenshot_score=float(row.get("screenshot_score") or 0.0),
        extractor_used=str(row.get("extractor_used") or "none"),
    )
    enrich: EnrichmentResult | None = None
    if row.get("ai_caption") or row.get("ai_event_label") or row.get("ai_category"):
        enrich = EnrichmentResult(
            blake3_hash=str(rec.blake3_hash or ""),
            model_name="",
            caption=str(row.get("ai_caption") or ""),
            event_label=str(row.get("ai_event_label") or ""),
            category=str(row.get("ai_category") or ""),
        )
    return rec, meta, enrich


class DestinationRearranger:
    """Computes and executes safe in-place reorganizations of already-exported files."""

    def __init__(self, db: DatabaseManager, plugin: DomainPlugin) -> None:
        self._db = db
        self._plugin = plugin

    def build_plan(
        self,
        destination_root: str | Path,
        *,
        strategy_name: str,
        naming_template: str,
        split_screenshots: bool = True,
        split_videos: bool = False,
        group_by_platform: bool = False,
        max_path_length: int = 255,
        max_filename_length: int = 120,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> RearrangePlan:
        """Build a dry-run rearrange plan without moving any file on disk."""
        dest_root = Path(os.path.normpath(to_display_path(destination_root)))
        rows = self._db.list_verified_export_items_for_root(str(dest_root))
        folder_strategy = self._plugin.get_folder_strategy(strategy_name)
        naming_strategy = self._plugin.get_naming_strategy("template")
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

        # Reserve target keys case-insensitively matching Windows NTFS semantics.
        live_old_keys: set[str] = {
            os.path.normcase(os.path.normpath(to_display_path(r["destination_path"])))
            for r in rows
            if r.get("destination_path") and os.path.isfile(to_extended_path(r["destination_path"]))
        }
        reserved_targets: set[str] = set()
        items: list[RearrangePlanItem] = []
        move_count = 0
        unchanged_count = 0
        missing_count = 0
        collision_count = 0
        total = len(rows)

        ordered = sorted(
            rows,
            key=lambda r: (
                0 if r.get("category") == "photo" else (1 if r.get("category") == "raw" else 2),
                str(r.get("pair_group_id") or ""),
                str(r.get("destination_path") or "").lower(),
            ),
        )

        for idx, row in enumerate(ordered, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Rearrange preview cancelled.")

            eid = int(row["export_item_id"])
            fid = int(row["file_id"] or 0)
            old_dest = os.path.normpath(to_display_path(str(row["destination_path"])))
            old_sc = os.path.normpath(to_display_path(str(row["sidecar_path"]))) if row.get("sidecar_path") else ""
            fsize = int(row.get("file_size") or 0)

            if not os.path.isfile(to_extended_path(old_dest)):
                missing_count += 1
                items.append(
                    RearrangePlanItem(
                        eid, fid, old_dest, "", old_sc, "", "", fsize, "missing_on_disk", "Exported file missing on disk"
                    )
                )
                continue

            rec, meta, enrich = _row_to_dtos(row)
            rel_folder = folder_strategy.compute_relative_folder(rec, meta, context, enrich)
            safe_parts = [
                sanitize_windows_name(p, fallback="misc")
                for p in rel_folder.parts
                if p not in ("", ".", "..", "/", "\\")
            ]
            bucket_label = "/".join(safe_parts) if safe_parts else "."
            target_dir = dest_root.joinpath(*safe_parts) if safe_parts else dest_root
            raw_name = naming_strategy.build_filename(rec, meta, context, enrich)
            if rec.pair_group_id and rec.pair_group_id not in context.pair_stem_map:
                context.pair_stem_map[rec.pair_group_id] = Path(raw_name).stem
            final_name, _trunc = truncate_filename_to_budget(target_dir, raw_name, max_total_len=max_path_length)
            candidate = target_dir / final_name

            old_key = os.path.normcase(old_dest)
            attempt = 0
            action = "move"
            reason = ""
            while True:
                cand_disp = os.path.normpath(to_display_path(candidate))
                cand_key = os.path.normcase(cand_disp)
                # Case-only rename or identical path is fine for the same file!
                if cand_key == old_key:
                    break
                # Avoid colliding with another planned target OR an unrelated existing file on disk.
                occupied_on_disk = (
                    os.path.exists(to_extended_path(cand_disp)) and cand_key not in live_old_keys
                )
                if cand_key not in reserved_targets and not occupied_on_disk:
                    break
                attempt += 1
                collision_count += 1
                action = "rename_collision"
                reason = "Collision resolved with numeric suffix"
                stem = Path(final_name).stem
                ext = Path(final_name).suffix
                next_name, _ = truncate_filename_to_budget(
                    target_dir, f"{stem}_{attempt:02d}{ext}", max_total_len=max_path_length
                )
                candidate = target_dir / next_name

            new_dest = os.path.normpath(to_display_path(candidate))
            reserved_targets.add(os.path.normcase(new_dest))
            new_sc = ""
            if old_sc and os.path.isfile(to_extended_path(old_sc)):
                new_sc = os.path.normpath(str(Path(new_dest).with_suffix(Path(new_dest).suffix + ".xmp")))
                # Handle sidecars stored as <stem>.xmp vs <name>.xmp cleanly.
                if not old_sc.lower().endswith(Path(old_dest).suffix.lower() + ".xmp"):
                    new_sc = os.path.normpath(str(Path(new_dest).with_suffix(".xmp")))

            if old_dest == new_dest and old_sc == new_sc:
                unchanged_count += 1
                items.append(
                    RearrangePlanItem(eid, fid, old_dest, new_dest, old_sc, new_sc, bucket_label, fsize, "unchanged")
                )
            else:
                move_count += 1
                items.append(
                    RearrangePlanItem(eid, fid, old_dest, new_dest, old_sc, new_sc, bucket_label, fsize, action, reason)
                )

            if progress_cb is not None and (idx % 50 == 0 or idx == total):
                progress_cb(
                    ProgressSnapshot(
                        stage="rearrange_plan",
                        current=idx,
                        total=max(1, total),
                        message=f"Previewing rearrange: {idx:,}/{total:,} ({move_count:,} to move)",
                        current_path=new_dest,
                    )
                )

        return RearrangePlan(
            destination_root=to_display_path(dest_root),
            items=items,
            move_count=move_count,
            unchanged_count=unchanged_count,
            missing_count=missing_count,
            collision_count=collision_count,
        )

    def execute_plan(
        self,
        plan: RearrangePlan,
        *,
        batch_size: int = 100,
        pause_controller: PauseController | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> RearrangeSummary:
        """Execute a dry-run rearrange plan safely with swap/case-only temp hops & Win32 timestamps."""
        run_id = uuid.uuid4().hex[:12]
        to_move = [i for i in plan.items if i.action in {"move", "rename_collision"}]
        dest_root = Path(os.path.normpath(to_display_path(plan.destination_root)))
        if not to_move:
            return RearrangeSummary(run_id, "completed", 0, plan.unchanged_count, plan.missing_count, 0, 0)

        # Two-phase rename when any target overlaps a source (handles case-only renames & A->B->A swaps!).
        old_keys = {os.path.normcase(i.old_dest_path): i for i in to_move}
        staged: list[tuple[RearrangePlanItem, str, str, tuple[int, int, int] | None, tuple[int, int, int] | None]] = []
        moved = 0
        errors = 0
        err_msgs: list[str] = []
        status = "completed"
        total = len(to_move)
        db_batch: list[dict[str, Any]] = []

        try:
            # Phase 1: Stage any item whose new target collides case-insensitively with an active old path
            # OR is a case-only rename of itself.
            for item in to_move:
                if pause_controller is not None:
                    pause_controller.wait_if_paused(cancel_event)
                elif cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Rearrange cancelled.")

                new_key = os.path.normcase(item.new_dest_path)
                old_key = os.path.normcase(item.old_dest_path)
                needs_hop = (new_key == old_key and item.new_dest_path != item.old_dest_path) or (
                    new_key in old_keys and new_key != old_key
                )
                try:
                    media_ts = read_file_timestamps(item.old_dest_path)
                except OSError:
                    media_ts = None
                sc_ts: tuple[int, int, int] | None = None
                if item.old_sidecar_path and os.path.isfile(to_extended_path(item.old_sidecar_path)):
                    try:
                        sc_ts = read_file_timestamps(item.old_sidecar_path)
                    except OSError:
                        sc_ts = None

                if needs_hop:
                    hop_media = f"{item.old_dest_path}.mvswap_{run_id}_{item.export_item_id}"
                    os.replace(to_extended_path(item.old_dest_path), to_extended_path(hop_media))
                    hop_sc = ""
                    if item.old_sidecar_path and os.path.isfile(to_extended_path(item.old_sidecar_path)):
                        hop_sc = f"{item.old_sidecar_path}.mvswap_{run_id}_{item.export_item_id}"
                        os.replace(to_extended_path(item.old_sidecar_path), to_extended_path(hop_sc))
                    staged.append((item, hop_media, hop_sc, media_ts, sc_ts))
                else:
                    staged.append((item, item.old_dest_path, item.old_sidecar_path, media_ts, sc_ts))

            # Phase 2: Move every file to its final destination, restore timestamps, batch DB updates.
            for idx, (item, src_media, src_sc, media_ts, sc_ts) in enumerate(staged, start=1):
                if pause_controller is not None:
                    pause_controller.wait_if_paused(cancel_event)
                elif cancel_event is not None and cancel_event.is_set():
                    # Leave remaining hopped files safely recorded or untouched.
                    raise JobCancelledError("Rearrange cancelled.")

                try:
                    os.makedirs(to_extended_path(Path(item.new_dest_path).parent), exist_ok=True)
                    os.replace(to_extended_path(src_media), to_extended_path(item.new_dest_path))
                    if media_ts is not None:
                        apply_file_timestamps(item.new_dest_path, *media_ts)

                    if src_sc and item.new_sidecar_path and os.path.isfile(to_extended_path(src_sc)):
                        os.makedirs(to_extended_path(Path(item.new_sidecar_path).parent), exist_ok=True)
                        os.replace(to_extended_path(src_sc), to_extended_path(item.new_sidecar_path))
                        if sc_ts is not None:
                            apply_file_timestamps(item.new_sidecar_path, *sc_ts)

                    moved += 1
                    db_batch.append(
                        {
                            "export_item_id": item.export_item_id,
                            "file_id": item.file_id,
                            "old_dest_path": item.old_dest_path,
                            "new_dest_path": item.new_dest_path,
                            "old_sidecar_path": item.old_sidecar_path,
                            "new_sidecar_path": item.new_sidecar_path,
                            "bucket_label": item.bucket_label,
                            "status": "moved",
                        }
                    )
                except Exception as exc:
                    errors += 1
                    err_msgs.append(f"{Path(item.old_dest_path).name}: {exc}")
                    db_batch.append(
                        {
                            "export_item_id": item.export_item_id,
                            "file_id": item.file_id,
                            "old_dest_path": item.old_dest_path,
                            "new_dest_path": item.new_dest_path,
                            "old_sidecar_path": item.old_sidecar_path,
                            "new_sidecar_path": item.new_sidecar_path,
                            "bucket_label": item.bucket_label,
                            "status": "failed",
                            "error_message": str(exc),
                        }
                    )
                    logger.warning("Rearrange failed for %s -> %s: %s", src_media, item.new_dest_path, exc)

                if len(db_batch) >= batch_size:
                    self._db.apply_rearrange_batch(run_id, db_batch)
                    db_batch.clear()

                if progress_cb is not None and (idx % 10 == 0 or idx == total):
                    progress_cb(
                        ProgressSnapshot(
                            stage="rearrange",
                            current=idx,
                            total=total,
                            message=f"Rearranging: {moved:,}/{total:,} moved ({errors:,} err)",
                            current_path=item.new_dest_path,
                        )
                    )
        except JobCancelledError:
            status = "cancelled"
        except Exception as exc:
            status = "failed"
            errors += 1
            err_msgs.append(str(exc))
            logger.exception("Rearrange run failed: %s", exc)
        finally:
            if db_batch:
                self._db.apply_rearrange_batch(run_id, db_batch)
                db_batch.clear()

        removed_dirs = _cleanup_empty_dirs(dest_root)
        return RearrangeSummary(
            run_id=run_id,
            status=status,
            moved_count=moved,
            unchanged_count=plan.unchanged_count,
            missing_count=plan.missing_count,
            error_count=errors,
            empty_dirs_removed=removed_dirs,
            errors=err_msgs[:50],
        )

    def build_sync_plan(
        self,
        destination_root: str | Path,
        *,
        strategy_name: str,
        naming_template: str,
        split_screenshots: bool = True,
        split_videos: bool = False,
        group_by_platform: bool = False,
        source_folder_ids: list[int] | None = None,
        max_path_length: int = 255,
        max_filename_length: int = 120,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> SyncPlan:
        """Build a unified dry-run Sync & Rearrange plan across 3 categories:
        move/rename, Recycle Bin newly-marked junk, and newly eligible unexported count.
        """
        dest_root = Path(os.path.normpath(to_display_path(destination_root)))
        rows = self._db.list_verified_export_items_for_root(str(dest_root))
        folder_strategy = self._plugin.get_folder_strategy(strategy_name)
        naming_strategy = self._plugin.get_naming_strategy("template")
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

        # Track only non-junk live files as movable target contenders.
        live_old_keys: set[str] = {
            os.path.normcase(os.path.normpath(to_display_path(r["destination_path"])))
            for r in rows
            if not bool(r.get("is_junk", 0))
            and r.get("destination_path")
            and os.path.isfile(to_extended_path(r["destination_path"]))
        }
        reserved_targets: set[str] = set()
        items: list[SyncPlanItem] = []
        move_count = 0
        rename_count = 0
        recycle_count = 0
        recycle_bytes = 0
        unchanged_count = 0
        missing_count = 0
        collision_count = 0
        total = len(rows)

        ordered = sorted(
            rows,
            key=lambda r: (
                0 if r.get("category") == "photo" else (1 if r.get("category") == "raw" else 2),
                str(r.get("pair_group_id") or ""),
                str(r.get("destination_path") or "").lower(),
            ),
        )

        for idx, row in enumerate(ordered, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("Sync preview cancelled.")

            eid = int(row["export_item_id"])
            fid = int(row["file_id"] or 0)
            old_dest = os.path.normpath(to_display_path(str(row["destination_path"])))
            old_sc = (
                os.path.normpath(to_display_path(str(row["sidecar_path"])))
                if row.get("sidecar_path")
                else ""
            )
            fsize = int(row.get("file_size") or 0)

            if not os.path.isfile(to_extended_path(old_dest)):
                missing_count += 1
                items.append(
                    SyncPlanItem(
                        eid, fid, old_dest, "", old_sc, "", "", fsize,
                        "missing_on_disk", "Exported file missing on disk",
                    )
                )
                continue

            if bool(row.get("is_junk", 0)):
                recycle_count += 1
                recycle_bytes += fsize
                j_reason = str(row.get("junk_reason") or "junk")
                items.append(
                    SyncPlanItem(
                        eid, fid, old_dest, "", old_sc, "", "RECYCLE_JUNK", fsize,
                        "recycle_junk", f"Newly marked junk ({j_reason})",
                    )
                )
                continue

            rec, meta, enrich = _row_to_dtos(row)
            rel_folder = folder_strategy.compute_relative_folder(rec, meta, context, enrich)
            safe_parts = [
                sanitize_windows_name(p, fallback="misc")
                for p in rel_folder.parts
                if p not in ("", ".", "..", "/", "\\")
            ]
            bucket_label = "/".join(safe_parts) if safe_parts else "."
            target_dir = dest_root.joinpath(*safe_parts) if safe_parts else dest_root
            raw_name = naming_strategy.build_filename(rec, meta, context, enrich)
            if rec.pair_group_id and rec.pair_group_id not in context.pair_stem_map:
                context.pair_stem_map[rec.pair_group_id] = Path(raw_name).stem
            final_name, _ = truncate_filename_to_budget(
                target_dir, raw_name, max_total_len=max_path_length
            )
            candidate = target_dir / final_name

            old_key = os.path.normcase(old_dest)
            attempt = 0
            action = "move"
            reason = ""
            while True:
                cand_disp = os.path.normpath(to_display_path(candidate))
                cand_key = os.path.normcase(cand_disp)
                if cand_key == old_key:
                    break
                occupied_on_disk = (
                    os.path.exists(to_extended_path(cand_disp)) and cand_key not in live_old_keys
                )
                if cand_key not in reserved_targets and not occupied_on_disk:
                    break
                attempt += 1
                collision_count += 1
                action = "rename_collision"
                reason = "Collision resolved with numeric suffix"
                stem = Path(final_name).stem
                ext = Path(final_name).suffix
                next_name, _ = truncate_filename_to_budget(
                    target_dir, f"{stem}_{attempt:02d}{ext}", max_total_len=max_path_length
                )
                candidate = target_dir / next_name

            new_dest = os.path.normpath(to_display_path(candidate))
            reserved_targets.add(os.path.normcase(new_dest))
            new_sc = ""
            if old_sc and os.path.isfile(to_extended_path(old_sc)):
                new_sc = os.path.normpath(
                    str(Path(new_dest).with_suffix(Path(new_dest).suffix + ".xmp"))
                )
                if not old_sc.lower().endswith(Path(old_dest).suffix.lower() + ".xmp"):
                    new_sc = os.path.normpath(str(Path(new_dest).with_suffix(".xmp")))

            if old_dest == new_dest and old_sc == new_sc:
                unchanged_count += 1
                items.append(
                    SyncPlanItem(
                        eid, fid, old_dest, new_dest, old_sc, new_sc, bucket_label, fsize, "unchanged"
                    )
                )
            else:
                if action == "rename_collision":
                    rename_count += 1
                else:
                    move_count += 1
                items.append(
                    SyncPlanItem(
                        eid, fid, old_dest, new_dest, old_sc, new_sc, bucket_label, fsize, action, reason
                    )
                )

            if progress_cb is not None and (idx % 50 == 0 or idx == total):
                progress_cb(
                    ProgressSnapshot(
                        stage="sync_plan",
                        current=idx,
                        total=max(1, total),
                        message=(
                            f"Previewing sync: {idx:,}/{total:,} "
                            f"({move_count + rename_count:,} move, {recycle_count:,} junk)"
                        ),
                        current_path=new_dest,
                    )
                )

        unexported = self._db.count_unexported_unique_files(
            str(dest_root), source_folder_ids=source_folder_ids
        )
        return SyncPlan(
            destination_root=to_display_path(dest_root),
            items=items,
            move_count=move_count,
            rename_count=rename_count,
            recycle_junk_count=recycle_count,
            recycle_junk_bytes=recycle_bytes,
            unchanged_count=unchanged_count,
            missing_count=missing_count,
            collision_count=collision_count,
            unexported_eligible_count=unexported,
        )

    def execute_sync_plan(
        self,
        plan: SyncPlan,
        *,
        recycle_junk: bool = True,
        trash_fn: Callable[[str | Path], None] | None = None,
        batch_size: int = 100,
        pause_controller: PauseController | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> SyncSummary:
        """Execute moves/renames atomically AND send newly-marked destination junk to Recycle Bin ONLY.

        NEVER permanently deletes any file and NEVER touches source folders.
        """
        run_id = uuid.uuid4().hex[:12]
        recycler = trash_fn or move_to_recycle_bin
        dest_root = Path(os.path.normpath(to_display_path(plan.destination_root)))

        move_items = [
            RearrangePlanItem(
                i.export_item_id, i.file_id, i.old_dest_path, i.new_dest_path,
                i.old_sidecar_path, i.new_sidecar_path, i.bucket_label,
                i.file_size, i.action, i.reason,
            )
            for i in plan.items
            if i.action in {"move", "rename_collision"}
        ]
        junk_items = [i for i in plan.items if i.action == "recycle_junk"] if recycle_junk else []

        sub_plan = RearrangePlan(
            destination_root=plan.destination_root,
            items=move_items,
            move_count=len(move_items),
            unchanged_count=plan.unchanged_count,
            missing_count=plan.missing_count,
            collision_count=plan.collision_count,
        )
        move_summary = self.execute_plan(
            sub_plan,
            batch_size=batch_size,
            pause_controller=pause_controller,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )

        recycled = 0
        recycled_bytes = 0
        errors = move_summary.error_count
        err_msgs = list(move_summary.errors)
        status = move_summary.status

        if status == "completed" and junk_items:
            total_j = len(junk_items)
            for idx, j in enumerate(junk_items, start=1):
                if pause_controller is not None:
                    pause_controller.wait_if_paused(cancel_event)
                elif cancel_event is not None and cancel_event.is_set():
                    status = "cancelled"
                    break
                try:
                    if os.path.isfile(to_extended_path(j.old_dest_path)):
                        recycler(j.old_dest_path)
                    if j.old_sidecar_path and os.path.isfile(to_extended_path(j.old_sidecar_path)):
                        recycler(j.old_sidecar_path)
                    self._db.update_export_item_status(
                        j.export_item_id, "removed_junk", error_message=j.reason
                    )
                    recycled += 1
                    recycled_bytes += j.file_size
                except Exception as exc:
                    errors += 1
                    err_msgs.append(f"Recycle junk failed for {Path(j.old_dest_path).name}: {exc}")
                    logger.warning("Failed to recycle destination junk %s: %s", j.old_dest_path, exc)

                if progress_cb is not None and (idx % 5 == 0 or idx == total_j):
                    progress_cb(
                        ProgressSnapshot(
                            stage="sync_recycle",
                            current=idx,
                            total=total_j,
                            message=f"Moved {recycled:,}/{total_j:,} junk file(s) from destination to Recycle Bin",
                            current_path=j.old_dest_path,
                        )
                    )

        removed_dirs = _cleanup_empty_dirs(dest_root)
        return SyncSummary(
            run_id=run_id,
            status=status,
            moved_count=move_summary.moved_count,
            recycled_junk_count=recycled,
            recycled_junk_bytes=recycled_bytes,
            unchanged_count=plan.unchanged_count,
            missing_count=plan.missing_count,
            error_count=errors,
            empty_dirs_removed=move_summary.empty_dirs_removed + removed_dirs,
            errors=err_msgs[:50],
        )


def _cleanup_empty_dirs(dest_root: Path) -> int:
    """Safely remove empty subdirectories strictly inside ``dest_root`` (never removes root)."""
    root_ext = to_extended_path(dest_root)
    if not os.path.isdir(root_ext):
        return 0
    root_norm = os.path.normcase(os.path.abspath(to_display_path(dest_root)))
    removed = 0
    for dirpath, _dirnames, _filenames in os.walk(root_ext, topdown=False):
        cur_norm = os.path.normcase(os.path.abspath(to_display_path(dirpath)))
        if cur_norm == root_norm:
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
                removed += 1
        except OSError:
            pass
    return removed
