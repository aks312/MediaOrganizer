"""Strictly METADATA-ONLY batched Gemini enricher (ZERO photo/video bytes ever leave the PC).

Reads ONLY text metadata already persisted in SQLite and sends compact JSON batches
(25–50 items per single API call) returning structured JSON enrichment stored in
``ai_enrichment`` and ``ai_tags``.
"""

from __future__ import annotations

import json
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.core.database import DatabaseManager
from src.core.logging_config import get_logger
from src.core.plugin_base import EnrichmentResult
from src.core.threading_utils import JobCancelledError, PauseController, ProgressSnapshot

logger = get_logger(__name__)

# Text-only batched token estimates per media record (much cheaper than vision tokens!).
EST_INPUT_TOKENS_PER_ITEM = 95
EST_OUTPUT_TOKENS_PER_ITEM = 75
_FLASH_INPUT_USD_PER_M = 0.30
_FLASH_OUTPUT_USD_PER_M = 2.50

_SYSTEM_PROMPT = (
    "You enrich a personal media catalog using ONLY text metadata records (filenames, folder names, "
    "EXIF camera/lens fields, capture timestamps, offline city/state/country, file sizes). "
    "Never invent visual details not implied by metadata. "
    "Return a JSON array where each element matches this exact schema:\n"
    "{\n"
    '  "id": "<exact blake3_hash from input>",\n'
    '  "summary_caption": "<concise metadata-derived description, <=18 words>",\n'
    '  "scene_category": "<travel|event|portrait_camera|screenshot_ui|social_forward|screen_recording|raw_archive|document|other>",\n'
    '  "detected_event": "<short event/backup label inferred from clustered date+location+folders, or empty>",\n'
    '  "normalized_device_ai": "<clean human device name, e.g. Samsung Galaxy S23, or empty>",\n'
    '  "is_screenshot_ai": true|false,\n'
    '  "is_junk_ai": true|false,\n'
    '  "tags": ["3 to 8 concise lowercase searchable keywords"]\n'
    "}"
)

_TRANSIENT_MARKERS = (
    "429",
    "500",
    "502",
    "503",
    "504",
    "resource_exhausted",
    "unavailable",
    "rate limit",
    "quota",
    "timeout",
    "timed out",
    "connection reset",
    "temporarily unavailable",
)


@dataclass(slots=True, frozen=True)
class AiEstimate:
    """Pre-run token and rough USD estimate for batched metadata-only enrichment."""

    total_candidates: int
    already_cached: int
    to_enrich: int
    batch_calls: int
    est_input_tokens: int
    est_output_tokens: int
    est_cost_usd: float = 0.0


@dataclass(slots=True, frozen=True)
class AiEnrichSummary:
    """Outcome summary returned after a batched metadata-only AI enrichment run."""

    status: str  # "completed" | "cancelled" | "failed"
    enriched_count: int
    cached_skipped: int
    error_count: int
    input_tokens: int
    output_tokens: int
    retries_used: int = 0
    api_calls: int = 0


def estimate_usd_cost(
    input_tokens: int, output_tokens: int, model_name: str = "gemini-2.5-flash"
) -> float:
    """Return a rough USD estimate for Gemini API usage (conservative reference pricing)."""
    mult = 4.0 if "pro" in model_name.lower() else 1.0
    cost = (
        (input_tokens / 1_000_000.0) * _FLASH_INPUT_USD_PER_M
        + (output_tokens / 1_000_000.0) * _FLASH_OUTPUT_USD_PER_M
    ) * mult
    return round(cost, 6)


def verify_api_key(
    api_key: str,
    model_name: str = "gemini-2.5-flash",
    *,
    client: Any | None = None,
) -> tuple[bool, str]:
    """Validate Gemini API connectivity without sending any media or metadata."""
    cleaned = api_key.strip()
    if not cleaned and client is None:
        return False, "API key is empty."
    try:
        if client is None:
            from google import genai

            client = genai.Client(api_key=cleaned)
        info = client.models.get(model=model_name)
        resolved = getattr(info, "name", model_name)
        return True, f"Connected successfully (model verified: {resolved})."
    except Exception as exc:
        return False, f"API key verification failed: {exc}"


def _is_transient_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in {429, 500, 502, 503, 504}:
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_MARKERS)


def _check_safety_blocked(response: Any) -> str | None:
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        finish_reason = str(getattr(candidates[0], "finish_reason", "") or "").upper()
        if any(flag in finish_reason for flag in ("SAFETY", "PROHIBITED", "BLOCKLIST", "RECITATION")):
            return f"Response blocked ({finish_reason})."
    prompt_fb = getattr(response, "prompt_feedback", None)
    if prompt_fb is not None:
        block_reason = getattr(prompt_fb, "block_reason", None)
        if block_reason:
            return f"Prompt blocked ({block_reason})."
    return None


def parse_batch_enrichment_json(raw_text: str) -> list[dict[str, Any]]:
    """Parse batched JSON array returned by Gemini (tolerating markdown code fences)."""
    cleaned = raw_text.strip()
    if not cleaned:
        raise ValueError("Gemini returned empty response text (possibly safety-blocked).")
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        cleaned = "\n".join(
            lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]
        ).strip()
    data = json.loads(cleaned)
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        data = data["items"]
    if not isinstance(data, list):
        raise ValueError("Gemini batched response JSON was not an array.")

    normalized: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        item_id = str(entry.get("id") or entry.get("blake3_hash") or "").strip()
        if not item_id:
            continue
        raw_tags = entry.get("tags") or []
        tags = (
            [str(t).strip().lower() for t in raw_tags if str(t).strip()][:12]
            if isinstance(raw_tags, list)
            else []
        )
        normalized.append(
            {
                "id": item_id,
                "summary_caption": str(
                    entry.get("summary_caption") or entry.get("caption") or ""
                ).strip(),
                "scene_category": str(
                    entry.get("scene_category") or entry.get("category") or "other"
                ).strip().lower(),
                "detected_event": str(
                    entry.get("detected_event") or entry.get("event_label") or ""
                ).strip(),
                "normalized_device_ai": str(entry.get("normalized_device_ai") or "").strip(),
                "is_screenshot_ai": (
                    bool(entry["is_screenshot_ai"])
                    if isinstance(entry.get("is_screenshot_ai"), bool)
                    else None
                ),
                "is_junk_ai": (
                    bool(entry["is_junk_ai"])
                    if isinstance(entry.get("is_junk_ai"), bool)
                    else None
                ),
                "tags": tags,
                "raw": entry,
            }
        )
    return normalized


def build_metadata_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Build a compact text-only metadata record for Gemini (ZERO file bytes ever read)."""
    abs_path = str(row.get("abs_path") or "")
    parent_folders = [p for p in Path(abs_path).parts[-4:-1] if p]
    raw_exif: dict[str, Any] = {}
    raw_exif_str = row.get("raw_exif_json")
    if isinstance(raw_exif_str, str) and raw_exif_str not in ("", "{}"):
        try:
            loaded = json.loads(raw_exif_str)
            if isinstance(loaded, dict):
                raw_exif = loaded
        except ValueError:
            raw_exif = {}

    interesting_exif = {}
    for k in (
        "LensModel",
        "EXIF:LensModel",
        "Software",
        "EXIF:Software",
        "FocalLength",
        "EXIF:FocalLength",
        "FNumber",
        "EXIF:FNumber",
        "ISO",
        "EXIF:ISO",
        "SceneCaptureType",
        "EXIF:SceneCaptureType",
        "Flash",
        "EXIF:Flash",
        "UserComment",
        "EXIF:UserComment",
        "Make",
        "Model",
    ):
        if k in raw_exif and raw_exif[k] not in (None, ""):
            interesting_exif[k.split(":")[-1]] = raw_exif[k]

    dev_name = str(row.get("normalized_device") or "")
    pair_id = str(row.get("pair_group_id") or "")
    return {
        "id": str(row.get("blake3_hash") or f"file:{row.get('id')}"),
        "original_filename": str(row.get("file_name") or ""),
        "parent_folders": parent_folders,
        "media_type": str(row.get("category") or ""),
        "extension": str(row.get("extension") or ""),
        "file_size": int(row.get("file_size") or 0),
        "is_raw": row.get("category") == "raw",
        "is_iphone": "iphone" in dev_name.lower() or "apple" in dev_name.lower(),
        "is_live_photo": pair_id.startswith("live:"),
        "is_screenshot": bool(row.get("is_screenshot")),
        "screenshot_score": round(float(row.get("screenshot_score") or 0.0), 2),
        "device_name": dev_name or "Unknown",
        "captured_at": row.get("capture_date") or "",
        "date_source": row.get("date_source") or "none",
        "width": row.get("width"),
        "height": row.get("height"),
        "duration_sec": row.get("duration_sec"),
        "location_place": row.get("location_place") or "",
        "location_city": row.get("location_city") or "",
        "location_district": row.get("location_district") or "",
        "location_state": row.get("location_state") or "",
        "location_country": row.get("location_country") or "",
        "exif": interesting_exif,
    }


class GeminiEnricher:
    """Strictly metadata-only batched Gemini enricher (zero media uploads, DB-only storage)."""

    def __init__(
        self,
        db: DatabaseManager,
        *,
        api_key: str,
        model_name: str = "gemini-2.5-flash",
        batch_chunk_size: int = 25,
        client: Any | None = None,
        max_retries: int = 3,
        base_backoff_sec: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._db = db
        self._api_key = api_key
        self.model_name = model_name
        self.batch_chunk_size = max(1, min(40, int(batch_chunk_size)))
        self._client = client
        self._max_retries = max(0, max_retries)
        self._base_backoff_sec = max(0.0, base_backoff_sec)
        self._sleep = sleep_fn

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        from google import genai

        self._client = genai.Client(api_key=self._api_key)
        return self._client

    def estimate(
        self,
        *,
        max_items: int | None = None,
        scope: str = "all_unenriched",
        include_failed: bool = True,
        target_file_ids: list[int] | None = None,
        force_reanalyze: bool = False,
    ) -> AiEstimate:
        """Estimate unique uncached items, batch calls, text tokens, and rough USD cost."""
        rows = self._select_unique_candidates(scope=scope, target_file_ids=target_file_ids)
        cached_hashes = set() if force_reanalyze else set(self._db.get_enrichment_map().keys())
        failed_hashes = self._db.get_ai_failed_hashes() if not include_failed else set()
        already = 0
        pending = 0
        for row in rows:
            h = str(row.get("blake3_hash") or "")
            if h and h in cached_hashes:
                already += 1
            elif h and h in failed_hashes and not force_reanalyze:
                continue
            else:
                pending += 1
        target = min(pending, max_items) if max_items is not None else pending
        calls = (target + self.batch_chunk_size - 1) // self.batch_chunk_size if target > 0 else 0
        est_in = target * EST_INPUT_TOKENS_PER_ITEM
        est_out = target * EST_OUTPUT_TOKENS_PER_ITEM
        return AiEstimate(
            total_candidates=len(rows),
            already_cached=already,
            to_enrich=target,
            batch_calls=calls,
            est_input_tokens=est_in,
            est_output_tokens=est_out,
            est_cost_usd=estimate_usd_cost(est_in, est_out, self.model_name),
        )

    def _select_unique_candidates(
        self,
        *,
        scope: str = "all_unenriched",
        target_file_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        if target_file_ids is not None:
            rows = self._db.fetch_ai_candidates_by_ids(target_file_ids)
        else:
            clauses = [
                "f.is_junk = 0",
                "COALESCE(f.deleted_after_export, 0) = 0",
                "f.category IN ('photo', 'video', 'raw')",
            ]
            if scope == "photos_only":
                clauses.append("f.category = 'photo'")
            elif scope == "ambiguous":
                clauses.append(
                    "((COALESCE(m.screenshot_score, 0) >= 0.25 AND COALESCE(m.screenshot_score, 0) < 0.80) "
                    "OR COALESCE(m.normalized_device, 'Unknown') IN ('Unknown', ''))"
                )
            elif scope == "geotagged_no_caption":
                clauses.append("m.gps_lat IS NOT NULL AND (ai.caption IS NULL OR ai.caption = '')")

            sql = f"""
                SELECT
                    f.id, f.abs_path, f.file_name, f.extension, f.category,
                    f.file_size, f.blake3_hash, f.pair_group_id,
                    m.capture_date, m.date_source, m.normalized_device,
                    m.width, m.height, m.duration_sec,
                    m.is_screenshot, m.screenshot_score,
                    m.location_place, m.location_city, m.location_district,
                    m.location_state, m.location_country, m.raw_exif_json
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
                WHERE {' AND '.join(clauses)}
                ORDER BY COALESCE(m.capture_date, '') ASC, f.id ASC
            """
            with self._db.read_connection() as conn:
                rows = [dict(r) for r in conn.execute(sql).fetchall()]

        seen_hashes: set[str] = set()
        unique: list[dict[str, Any]] = []
        for row in rows:
            h = row.get("blake3_hash")
            if h:
                if h in seen_hashes:
                    continue
                seen_hashes.add(str(h))
            unique.append(row)
        return unique

    def _call_batch_with_retry(self, client: Any, payload_items: list[dict[str, Any]]) -> tuple[Any, int]:
        from google.genai import types

        user_msg = (
            _SYSTEM_PROMPT
            + "\n\nMetadata records JSON:\n"
            + json.dumps(payload_items, ensure_ascii=False)
        )
        retries_used = 0
        for attempt in range(self._max_retries + 1):
            try:
                response = client.models.generate_content(
                    model=self.model_name,
                    contents=user_msg,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                return response, retries_used
            except Exception as exc:
                if attempt < self._max_retries and _is_transient_error(exc):
                    retries_used += 1
                    jitter = random.uniform(0.0, 0.35 * self._base_backoff_sec)
                    delay = (self._base_backoff_sec * (2**attempt)) + jitter
                    logger.warning(
                        "Transient Gemini error (attempt %d/%d): %s; retrying in %.2fs",
                        attempt + 1,
                        self._max_retries + 1,
                        exc,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                raise
        raise RuntimeError("Exceeded retry loop unexpectedly.")

    def _process_batch_with_split(
        self,
        client: Any,
        batch_rows: list[dict[str, Any]],
        cached: set[str],
        *,
        force_reanalyze: bool,
        cancel_event: threading.Event | None,
    ) -> tuple[int, int, int, int, int, int]:
        """Process a metadata batch; auto-splits in half on malformed/truncated JSON errors.

        Returns:
            Tuple ``(enriched, errors, retries, in_tokens, out_tokens, api_calls)``.
        """
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("AI enrichment cancelled.")

        payload = [build_metadata_payload(r) for r in batch_rows]
        row_by_id = {p["id"]: r for p, r in zip(payload, batch_rows, strict=True)}
        api_calls = 0
        retries_used = 0
        try:
            api_calls += 1
            response, retries_used = self._call_batch_with_retry(client, payload)
            blocked_reason = _check_safety_blocked(response)
            if blocked_reason:
                raise ValueError(blocked_reason)
            parsed_items = parse_batch_enrichment_json(getattr(response, "text", None) or "")
        except (json.JSONDecodeError, ValueError) as exc:
            # Auto-split malformed/truncated JSON batches in half before recording errors.
            if len(batch_rows) > 1 and "blocked" not in str(exc).lower():
                mid = len(batch_rows) // 2
                logger.warning(
                    "Malformed/truncated AI JSON for batch of %d items (%s); splitting into %d + %d.",
                    len(batch_rows),
                    exc,
                    mid,
                    len(batch_rows) - mid,
                )
                l_res = self._process_batch_with_split(
                    client, batch_rows[:mid], cached, force_reanalyze=force_reanalyze, cancel_event=cancel_event
                )
                r_res = self._process_batch_with_split(
                    client, batch_rows[mid:], cached, force_reanalyze=force_reanalyze, cancel_event=cancel_event
                )
                return (
                    l_res[0] + r_res[0],
                    l_res[1] + r_res[1],
                    retries_used + l_res[2] + r_res[2],
                    l_res[3] + r_res[3],
                    l_res[4] + r_res[4],
                    api_calls + l_res[5] + r_res[5],
                )
            for pid, failed_row in row_by_id.items():
                self._db.record_ai_error(
                    pid,
                    str(failed_row.get("abs_path") or ""),
                    self.model_name,
                    str(exc),
                )
            logger.warning("Metadata AI batch (%d items) failed: %s", len(batch_rows), exc)
            return 0, len(batch_rows), retries_used, 0, 0, api_calls
        except Exception as exc:
            for pid, failed_row in row_by_id.items():
                self._db.record_ai_error(
                    pid,
                    str(failed_row.get("abs_path") or ""),
                    self.model_name,
                    str(exc),
                )
            logger.warning("Metadata AI batch (%d items) failed: %s", len(batch_rows), exc)
            return 0, len(batch_rows), retries_used, 0, 0, api_calls

        usage = getattr(response, "usage_metadata", None)
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        per_in = in_tok // max(1, len(parsed_items))
        per_out = out_tok // max(1, len(parsed_items))
        matched_ids: set[str] = set()
        enriched = 0
        errors = 0

        for entry in parsed_items:
            eid = entry["id"]
            if eid not in row_by_id:
                continue
            matched_ids.add(eid)
            self._db.upsert_enrichment(
                EnrichmentResult(
                    blake3_hash=eid,
                    model_name=self.model_name,
                    caption=entry["summary_caption"],
                    tags=tuple(entry["tags"]),
                    category=entry["scene_category"],
                    event_label=entry["detected_event"],
                    scene_type=entry["scene_category"],
                    normalized_device_ai=entry["normalized_device_ai"],
                    is_screenshot_ai=entry["is_screenshot_ai"],
                    is_junk_ai=entry["is_junk_ai"],
                    raw_response=entry["raw"],
                    input_tokens=per_in,
                    output_tokens=per_out,
                ),
                reset_suggestions_applied=force_reanalyze,
            )
            cached.add(eid)
            enriched += 1

        for pid, missing_row in row_by_id.items():
            if pid not in matched_ids:
                errors += 1
                self._db.record_ai_error(
                    pid,
                    str(missing_row.get("abs_path") or ""),
                    self.model_name,
                    "Item omitted from Gemini batch JSON response.",
                )
        return enriched, errors, retries_used, in_tok, out_tok, api_calls

    def run(
        self,
        *,
        max_items: int = 200,
        scope: str = "all_unenriched",
        include_failed: bool = True,
        target_file_ids: list[int] | None = None,
        force_reanalyze: bool = False,
        pause_controller: PauseController | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> AiEnrichSummary:
        """Enrich up to ``max_items`` unique items using ONLY SQLite text metadata."""
        candidates = self._select_unique_candidates(scope=scope, target_file_ids=target_file_ids)
        cached = set() if force_reanalyze else set(self._db.get_enrichment_map().keys())
        skip_failed = self._db.get_ai_failed_hashes() if (not include_failed and not force_reanalyze) else set()

        pending_rows: list[dict[str, Any]] = []
        cached_skipped = 0
        for row in candidates:
            h = row.get("blake3_hash")
            if not force_reanalyze and h and str(h) in cached:
                cached_skipped += 1
                continue
            if not force_reanalyze and h and str(h) in skip_failed:
                continue
            pending_rows.append(row)
            if len(pending_rows) >= max_items:
                break

        if not pending_rows:
            return AiEnrichSummary("completed", 0, cached_skipped, 0, 0, 0, 0, 0)

        client = self._get_client()
        enriched = 0
        errors = 0
        retries_total = 0
        in_tok_total = 0
        out_tok_total = 0
        api_calls = 0
        status = "completed"
        total = len(pending_rows)

        try:
            for start in range(0, total, self.batch_chunk_size):
                if pause_controller is not None:
                    pause_controller.wait_if_paused(cancel_event)
                elif cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("AI enrichment cancelled.")

                raw_chunk = pending_rows[start : start + self.batch_chunk_size]
                if force_reanalyze:
                    batch_rows = raw_chunk
                else:
                    # Double-check live DB/cached set right before every API call.
                    live_cached = set(self._db.get_enrichment_map().keys()) | cached
                    batch_rows = [
                        r
                        for r in raw_chunk
                        if not (r.get("blake3_hash") and str(r["blake3_hash"]) in live_cached)
                    ]
                    if not batch_rows:
                        cached_skipped += len(raw_chunk)
                        continue

                b_enr, b_err, b_ret, b_in, b_out, b_calls = self._process_batch_with_split(
                    client,
                    batch_rows,
                    cached,
                    force_reanalyze=force_reanalyze,
                    cancel_event=cancel_event,
                )
                enriched += b_enr
                errors += b_err
                retries_total += b_ret
                in_tok_total += b_in
                out_tok_total += b_out
                api_calls += b_calls

                if progress_cb is not None:
                    done = min(total, start + len(raw_chunk))
                    progress_cb(
                        ProgressSnapshot(
                            stage="ai_enrich",
                            current=done,
                            total=total,
                            message=(
                                f"Metadata AI: {done:,}/{total:,} "
                                f"({enriched:,} ok, {errors:,} err, {api_calls} API calls, {in_tok_total + out_tok_total:,} tok)"
                            ),
                        )
                    )
        except JobCancelledError:
            status = "cancelled"
        except Exception as exc:
            status = "failed"
            errors += 1
            logger.exception("AI enrichment run failed: %s", exc)

        return AiEnrichSummary(
            status=status,
            enriched_count=enriched,
            cached_skipped=cached_skipped,
            error_count=errors,
            input_tokens=in_tok_total,
            output_tokens=out_tok_total,
            retries_used=retries_total,
            api_calls=api_calls,
        )


@dataclass(slots=True, frozen=True)
class AiSuggestion:
    """Single actionable AI suggestion awaiting user review before modifying SQLite."""

    kind: str  # "screenshot" | "junk" | "device" | "event"
    file_id: int
    blake3_hash: str
    file_name: str
    current_value: str
    suggested_value: str
    reason: str


@dataclass(slots=True, frozen=True)
class AiSuggestionsBundle:
    """Grouped non-destructive AI cleanup/classification suggestions."""

    screenshots: list[AiSuggestion]
    junk: list[AiSuggestion]
    devices: list[AiSuggestion]
    events: list[AiSuggestion]
    similar_groups: list[tuple[str, int, list[tuple[int, int]]]]

    @property
    def actionable_rows(self) -> list[AiSuggestion]:
        return [*self.screenshots, *self.junk, *self.devices, *self.events]

    @property
    def total_count(self) -> int:
        return (
            len(self.screenshots)
            + len(self.junk)
            + len(self.devices)
            + len(self.events)
            + len(self.similar_groups)
        )


def _is_weak_device(current_device: str) -> bool:
    low = (current_device or "").strip().lower()
    return low in {"", "unknown", "unknowndevice", "unknown device"} or low in {
        "dm1q",
        "dm2q",
        "dm3q",
        "e1q",
        "e2q",
        "e3q",
    } or low.startswith("sm-") or low.startswith("iphone1")


def get_pending_ai_suggestions(db: DatabaseManager) -> AiSuggestionsBundle:
    """Single unified source of truth for AI Suggestions button count AND dialog rows.

    Strictly DB-only (never touches files or runs ``build_export_plan()``).
    Hard guard: NEVER suggests marking a screenshot as junk.
    """
    from collections import defaultdict

    with db.read_connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT
                    f.id, f.file_name, f.abs_path, f.file_size, f.is_junk, f.blake3_hash,
                    COALESCE(m.is_screenshot, 0) AS is_screenshot,
                    COALESCE(m.normalized_device, 'Unknown') AS normalized_device,
                    m.capture_date,
                    ai.caption, ai.event_label, ai.category AS scene_category,
                    ai.normalized_device_ai, ai.is_screenshot_ai, ai.is_junk_ai,
                    COALESCE(ai.suggestions_applied, 0) AS suggestions_applied
                FROM files f
                JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
                LEFT JOIN media_metadata m ON m.file_id = f.id
                WHERE COALESCE(f.deleted_after_export, 0) = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM dedup_members dm
                      JOIN dedup_groups dg ON dg.id = dm.group_id
                      WHERE dm.file_id = f.id AND dg.group_type = 'exact' AND dm.is_keeper = 0
                  )
                ORDER BY f.id ASC
                """
            ).fetchall()
        ]

    screenshots: list[AiSuggestion] = []
    junk: list[AiSuggestion] = []
    devices: list[AiSuggestion] = []
    events: list[AiSuggestion] = []
    by_burst_key: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    by_stem_diff_size: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for r in rows:
        fid = int(r["id"])
        digest = str(r["blake3_hash"] or "")
        fname = str(r["file_name"] or "")
        applied = bool(r["suggestions_applied"])
        is_shot_now = bool(int(r["is_screenshot"]))
        is_shot_ai = r["is_screenshot_ai"] == 1

        if not applied:
            if is_shot_ai and not is_shot_now:
                screenshots.append(
                    AiSuggestion(
                        kind="screenshot",
                        file_id=fid,
                        blake3_hash=digest,
                        file_name=fname,
                        current_value="Photo",
                        suggested_value="Screenshot",
                        reason=str(r["caption"] or r["scene_category"] or "AI detected UI screenshot"),
                    )
                )
            # Hard Guard: NEVER suggest marking a screenshot (current or AI-flagged) as junk!
            if r["is_junk_ai"] == 1 and not int(r["is_junk"]) and not is_shot_now and not is_shot_ai:
                junk.append(
                    AiSuggestion(
                        kind="junk",
                        file_id=fid,
                        blake3_hash=digest,
                        file_name=fname,
                        current_value="Keep",
                        suggested_value="Junk (exclude from export)",
                        reason=str(r["caption"] or r["scene_category"] or "AI detected cache/trash artifact"),
                    )
                )
            ai_dev = str(r["normalized_device_ai"] or "").strip()
            cur_dev = str(r["normalized_device"] or "Unknown")
            if ai_dev and _is_weak_device(cur_dev) and ai_dev.lower() != cur_dev.lower():
                devices.append(
                    AiSuggestion(
                        kind="device",
                        file_id=fid,
                        blake3_hash=digest,
                        file_name=fname,
                        current_value=cur_dev,
                        suggested_value=ai_dev,
                        reason="Cleaner human-readable device name from metadata",
                    )
                )
            event_lbl = str(r["event_label"] or "").strip()
            scene_cat = str(r["scene_category"] or "").strip()
            if event_lbl and scene_cat not in {"", "other"}:
                events.append(
                    AiSuggestion(
                        kind="event",
                        file_id=fid,
                        blake3_hash=digest,
                        file_name=fname,
                        current_value="Unreviewed",
                        suggested_value=f"{event_lbl} ({scene_cat})",
                        reason=str(r["caption"] or "Detected event / scene label (stored in DB & exported XMP)"),
                    )
                )

        if not int(r["is_junk"]):
            cap_min = str(r["capture_date"] or "")[:16]
            dev_key = (
                ai_dev if (ai_dev := str(r["normalized_device_ai"] or "").strip()) else str(r["normalized_device"] or "")
            ).lower()
            event_or_cap = str(r["event_label"] or r["caption"] or "").strip().lower()[:40]
            if cap_min and dev_key and event_or_cap:
                by_burst_key[(cap_min, dev_key, event_or_cap)].append(r)
            stem = Path(fname).stem.lower()
            if stem:
                by_stem_diff_size[stem].append(r)

    similar_groups: list[tuple[str, int, list[tuple[int, int]]]] = []
    seen_member_sets: set[frozenset[int]] = set()
    for (cap_min, dev_key, _sig), members in by_burst_key.items():
        if len(members) >= 2:
            ids = frozenset(int(m["id"]) for m in members)
            if ids not in seen_member_sets:
                seen_member_sets.add(ids)
                keeper = max(members, key=lambda m: int(m["file_size"]))
                similar_groups.append(
                    (
                        f"ai_sim:{cap_min}:{dev_key}:{keeper['id']}",
                        int(keeper["id"]),
                        [(int(m["id"]), 0) for m in members],
                    )
                )
    for stem, members in by_stem_diff_size.items():
        sizes = {int(m["file_size"]) for m in members}
        if len(members) >= 2 and len(sizes) >= 2:
            ids = frozenset(int(m["id"]) for m in members)
            if ids not in seen_member_sets:
                seen_member_sets.add(ids)
                keeper = max(members, key=lambda m: int(m["file_size"]))
                similar_groups.append(
                    (
                        f"ai_stem:{stem}:{keeper['id']}",
                        int(keeper["id"]),
                        [(int(m["id"]), 0) for m in members],
                    )
                )

    return AiSuggestionsBundle(screenshots, junk, devices, events, similar_groups)


def build_ai_suggestions(db: DatabaseManager) -> AiSuggestionsBundle:
    """Backward-compatible alias for :func:`get_pending_ai_suggestions`."""
    return get_pending_ai_suggestions(db)


def apply_ai_suggestions(
    db: DatabaseManager,
    selected: list[AiSuggestion],
    *,
    similar_groups: list[tuple[str, int, list[tuple[int, int]]]] | None = None,
) -> tuple[int, list[int]]:
    """Apply user-selected AI suggestions in SQLite (NEVER deletes or modifies source files).

    Returns:
        Tuple ``(applied_count, affected_file_ids)``.
    """
    applied_hashes: list[str] = []
    affected_ids: set[int] = set()
    count = 0
    for s in selected:
        if s.kind == "screenshot":
            db.apply_manual_override(s.file_id, is_screenshot=True)
            affected_ids.add(s.file_id)
        elif s.kind == "junk":
            db.apply_manual_override(s.file_id, is_junk=True)
            affected_ids.add(s.file_id)
        elif s.kind == "device":
            db.apply_manual_override(s.file_id, normalized_device=s.suggested_value)
            affected_ids.add(s.file_id)
        elif s.kind == "event":
            # Event/scene label is already stored in ai_enrichment; mark reviewed.
            affected_ids.add(s.file_id)
        if s.blake3_hash:
            applied_hashes.append(s.blake3_hash)
        count += 1

    if similar_groups:
        all_member_ids = [fid for _, _, members in similar_groups for fid, _ in members]
        files = db.fetch_files_by_ids(all_member_ids)
        sizes = {int(f.id): int(f.file_size) for f in files if f.id is not None}
        db.replace_dedup_groups("ai_similar", similar_groups, sizes)
        count += len(similar_groups)

    if applied_hashes:
        db.mark_ai_suggestions_applied(list(set(applied_hashes)))
    return count, sorted(affected_ids)


@dataclass(slots=True, frozen=True)
class AiDeviceSuggestion:
    """Structured metadata-only AI suggestion for a distinct unknown/raw device string."""

    raw_device: str
    canonical_name: str
    platform_category: str  # Android | iOS | Camera | PC | Action_Cam | Drone | Other
    is_app_not_hardware: bool
    confidence: str
    reason: str


_DEVICE_RESOLVER_PROMPT = (
    "You are normalizing camera/phone device identifiers for a personal photo catalog using ONLY text metadata "
    "(distinct raw Make/Model/Software strings and sample parent folder names). Never invent models. "
    "Return a JSON array where each element matches:\n"
    "{\n"
    '  "raw_device": "<exact raw_device from input>",\n'
    '  "canonical_name": "<clean human name, e.g. ASUS ZenFone 5Z or Sony ILCE-3000>",\n'
    '  "platform_category": "<Android|iOS|Camera|PC|Action_Cam|Drone|Other>",\n'
    '  "is_app_not_hardware": true|false,\n'
    '  "confidence": "<high|medium|low>",\n'
    '  "reason": "<brief explanation>"\n'
    "}"
)


def resolve_devices_with_ai(
    distinct_rows: list[dict[str, Any]],
    *,
    api_key: str,
    model_name: str = "gemini-2.5-flash",
    client: Any | None = None,
) -> list[AiDeviceSuggestion]:
    """Identify distinct unknown/raw device strings in 1 cheap text-only Gemini call (ZERO images)."""
    if not distinct_rows:
        return []
    payload = [
        {
            "raw_device": str(r.get("device_name") or r.get("raw_device") or "Unknown"),
            "sample_make_model": str(r.get("sample_raw_tags") or ""),
            "sample_folders": str(r.get("sample_folders") or ""),
            "file_count": int(r.get("file_count") or 0),
        }
        for r in distinct_rows[:60]
    ]
    if client is None:
        from google import genai

        client = genai.Client(api_key=api_key)
    from google.genai import types

    prompt = _DEVICE_RESOLVER_PROMPT + "\n\nDistinct device rows JSON:\n" + json.dumps(payload, ensure_ascii=False)
    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
    )
    blocked = _check_safety_blocked(response)
    if blocked:
        raise ValueError(blocked)
    cleaned = (getattr(response, "text", None) or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        cleaned = "\n".join(lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]).strip()
    data = json.loads(cleaned)
    if not isinstance(data, list):
        raise ValueError("AI device resolver response was not a JSON array.")
    valid_platforms = {"Android", "iOS", "Camera", "PC", "Action_Cam", "Drone", "Other"}
    out: list[AiDeviceSuggestion] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        raw_dev = str(entry.get("raw_device") or "").strip()
        canon = str(entry.get("canonical_name") or "").strip()
        plat = str(entry.get("platform_category") or "Other").strip()
        if plat not in valid_platforms:
            plat = "Other"
        if not raw_dev or not canon:
            continue
        out.append(
            AiDeviceSuggestion(
                raw_device=raw_dev,
                canonical_name=canon,
                platform_category=plat,
                is_app_not_hardware=bool(entry.get("is_app_not_hardware")),
                confidence=str(entry.get("confidence") or "medium").lower(),
                reason=str(entry.get("reason") or ""),
            )
        )
    return out
