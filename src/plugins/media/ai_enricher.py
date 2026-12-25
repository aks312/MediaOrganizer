"""Optional Gemini Vision / Video-keyframe enricher (strictly DB-only, content-hashed).

Features:
- Official ``google-genai`` SDK defaulting to ``gemini-2.5-flash``
- In-memory resized JPEG thumbnails (max 768px) to minimize token cost
- Single call per unique ``blake3_hash`` (never re-analyzes duplicates)
- Exponential backoff with jitter on HTTP 429 / 503 / transient network errors
- Per-item error isolation (malformed JSON, safety blocks, corrupt video keyframes)
- Connectivity check (``test_api_key``) without uploading media
"""

from __future__ import annotations

import io
import json
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageOps

from src.core.database import DatabaseManager
from src.core.hasher import compute_blake3_file
from src.core.logging_config import get_logger
from src.core.paths import resolve_binary, to_extended_path
from src.core.plugin_base import EnrichmentResult
from src.core.threading_utils import JobCancelledError, PauseController, ProgressSnapshot

from .phash import extract_video_keyframe

logger = get_logger(__name__)

_PROMPT = (
    "Analyze this photo or video frame for a personal media archive. "
    "Return compact JSON with these exact keys: "
    '{"caption": "short 1-sentence description", '
    '"tags": ["3 to 8 concise lowercase keywords"], '
    '"category": "one of: family, travel, nature, food, portrait, document, screenshot, pets, architecture, vehicle, event, object, other", '
    '"event_label": "short 1-3 word folder label or empty string", '
    '"scene_type": "indoor | outdoor | screen | document | unknown", '
    '"quality_notes": "brief note e.g. sharp, blurry, dark, overexposed, clean"}.'
)

# Conservative approximate token counts & Gemini Flash blended estimate per request.
EST_INPUT_TOKENS_PER_ITEM = 360
EST_OUTPUT_TOKENS_PER_ITEM = 110
_FLASH_INPUT_USD_PER_M = 0.30
_FLASH_OUTPUT_USD_PER_M = 2.50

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
    """Pre-run token and rough USD estimate shown in GUI before spending Gemini tokens."""

    total_candidates: int
    already_cached: int
    to_enrich: int
    est_input_tokens: int
    est_output_tokens: int
    est_cost_usd: float = 0.0


@dataclass(slots=True, frozen=True)
class AiEnrichSummary:
    """Outcome summary returned after an AI enrichment batch."""

    status: str  # "completed" | "cancelled" | "failed"
    enriched_count: int
    cached_skipped: int
    error_count: int
    input_tokens: int
    output_tokens: int
    retries_used: int = 0


def estimate_usd_cost(input_tokens: int, output_tokens: int, model_name: str = "gemini-2.5-flash") -> float:
    """Return a rough USD estimate for Gemini API usage (conservative reference pricing)."""
    mult = 4.0 if "pro" in model_name.lower() else 1.0
    cost = (
        (input_tokens / 1_000_000.0) * _FLASH_INPUT_USD_PER_M
        + (output_tokens / 1_000_000.0) * _FLASH_OUTPUT_USD_PER_M
    ) * mult
    return round(cost, 6)


def verify_api_key(api_key: str, model_name: str = "gemini-2.5-flash", *, client: Any | None = None) -> tuple[bool, str]:
    """Validate Gemini API connectivity without uploading any user media."""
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


def encode_thumbnail_jpeg(
    path: str,
    *,
    category: str,
    max_dim: int = 768,
    quality: int = 80,
    ffmpeg_override: str = "",
) -> bytes | None:
    """Load an image (or extract one video keyframe) and return resized JPEG bytes."""
    img: Image.Image | None = None
    try:
        if category == "video":
            ffmpeg_path = resolve_binary("ffmpeg.exe", ffmpeg_override or None)
            if ffmpeg_path is None:
                return None
            img = extract_video_keyframe(path, ffmpeg_path)
            if img is None:
                return None
        elif category == "photo":
            with Image.open(to_extended_path(path)) as src:
                img = ImageOps.exif_transpose(src).convert("RGB")
        else:
            return None

        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue()
    except Exception as exc:
        logger.debug("Thumbnail encode failed for %s: %s", path, exc)
        return None
    finally:
        if img is not None:
            img.close()


def parse_enrichment_json(raw_text: str) -> dict[str, Any]:
    """Parse structured JSON returned by Gemini (tolerating markdown code fences)."""
    cleaned = raw_text.strip()
    if not cleaned:
        raise ValueError("Gemini returned empty response text (possibly safety-blocked).")
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        cleaned = "\n".join(
            lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]
        ).strip()
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Gemini response JSON was not an object.")
    tags = data.get("tags") or []
    if not isinstance(tags, list):
        tags = []
    return {
        "caption": str(data.get("caption") or "").strip(),
        "tags": [str(t).strip().lower() for t in tags if str(t).strip()][:12],
        "category": str(data.get("category") or "other").strip().lower(),
        "event_label": str(data.get("event_label") or "").strip(),
        "scene_type": str(data.get("scene_type") or "unknown").strip().lower(),
        "quality_notes": str(data.get("quality_notes") or "").strip(),
    }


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


class GeminiEnricher:
    """Optional content-addressed Gemini enricher storing results strictly in SQLite."""

    def __init__(
        self,
        db: DatabaseManager,
        *,
        api_key: str,
        model_name: str = "gemini-2.5-flash",
        max_image_dim: int = 768,
        ffmpeg_override: str = "",
        client: Any | None = None,
        max_retries: int = 3,
        base_backoff_sec: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._db = db
        self._api_key = api_key
        self.model_name = model_name
        self._max_image_dim = max_image_dim
        self._ffmpeg_override = ffmpeg_override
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

    def estimate(self, *, max_items: int | None = None) -> AiEstimate:
        """Estimate unique uncached items, tokens, and rough USD cost before running."""
        rows = self._select_unique_candidates()
        cached_hashes = set(self._db.get_enrichment_map().keys())
        already = 0
        pending = 0
        for row in rows:
            h = row.get("blake3_hash")
            if h and h in cached_hashes:
                already += 1
            else:
                pending += 1
        target = min(pending, max_items) if max_items is not None else pending
        est_in = target * EST_INPUT_TOKENS_PER_ITEM
        est_out = target * EST_OUTPUT_TOKENS_PER_ITEM
        return AiEstimate(
            total_candidates=len(rows),
            already_cached=already,
            to_enrich=target,
            est_input_tokens=est_in,
            est_output_tokens=est_out,
            est_cost_usd=estimate_usd_cost(est_in, est_out, self.model_name),
        )

    def _select_unique_candidates(self) -> list[dict[str, Any]]:
        with self._db.read_connection() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, abs_path, category, blake3_hash
                    FROM files
                    WHERE is_junk = 0 AND category IN ('photo', 'video')
                    ORDER BY id ASC
                    """
                ).fetchall()
            ]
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

    def _generate_with_retry(self, client: Any, thumb: bytes) -> tuple[Any, int]:
        from google.genai import types

        retries_used = 0
        for attempt in range(self._max_retries + 1):
            try:
                response = client.models.generate_content(
                    model=self.model_name,
                    contents=[
                        types.Part.from_bytes(data=thumb, mime_type="image/jpeg"),
                        _PROMPT,
                    ],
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

    def run(
        self,
        *,
        max_items: int = 50,
        pause_controller: PauseController | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
    ) -> AiEnrichSummary:
        """Enrich up to ``max_items`` unique media items and persist strictly to SQLite."""
        candidates = self._select_unique_candidates()
        cached = set(self._db.get_enrichment_map().keys())
        client = self._get_client()

        enriched = 0
        cached_skipped = 0
        errors = 0
        retries_total = 0
        in_tok_total = 0
        out_tok_total = 0
        status = "completed"
        attempted = 0

        try:
            for row in candidates:
                if attempted >= max_items:
                    break
                if pause_controller is not None:
                    pause_controller.wait_if_paused(cancel_event)
                elif cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("AI enrichment cancelled.")

                abs_path = str(row["abs_path"])
                category = str(row["category"])
                digest = row.get("blake3_hash")
                if not digest:
                    try:
                        digest = compute_blake3_file(abs_path, cancel_event=cancel_event)
                        self._db.update_full_hashes([(digest, int(row["id"]))])
                    except JobCancelledError:
                        raise
                    except OSError as exc:
                        errors += 1
                        logger.warning("Could not hash %s before AI enrichment: %s", abs_path, exc)
                        continue

                if digest in cached:
                    cached_skipped += 1
                    continue

                attempted += 1
                thumb = encode_thumbnail_jpeg(
                    abs_path,
                    category=category,
                    max_dim=self._max_image_dim,
                    ffmpeg_override=self._ffmpeg_override,
                )
                if not thumb:
                    errors += 1
                    self._db.record_ai_error(
                        str(digest),
                        abs_path,
                        self.model_name,
                        "Could not decode image or extract video keyframe.",
                    )
                    continue

                try:
                    response, retries_used = self._generate_with_retry(client, thumb)
                    retries_total += retries_used
                    blocked_reason = _check_safety_blocked(response)
                    if blocked_reason:
                        raise ValueError(blocked_reason)

                    parsed = parse_enrichment_json(getattr(response, "text", None) or "")
                    usage = getattr(response, "usage_metadata", None)
                    in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                    out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
                    in_tok_total += in_tok
                    out_tok_total += out_tok

                    result = EnrichmentResult(
                        blake3_hash=str(digest),
                        model_name=self.model_name,
                        caption=parsed["caption"],
                        tags=tuple(parsed["tags"]),
                        category=parsed["category"],
                        event_label=parsed["event_label"],
                        scene_type=parsed["scene_type"],
                        quality_notes=parsed["quality_notes"],
                        raw_response=parsed,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                    )
                    self._db.upsert_enrichment(result)
                    cached.add(str(digest))
                    enriched += 1
                except Exception as exc:
                    errors += 1
                    self._db.record_ai_error(str(digest), abs_path, self.model_name, str(exc))
                    logger.warning("AI enrichment failed for %s: %s", abs_path, exc)

                if progress_cb is not None:
                    progress_cb(
                        ProgressSnapshot(
                            stage="ai_enrich",
                            current=attempted,
                            total=min(max_items, len(candidates)),
                            message=(
                                f"AI enriched {enriched}/{max_items} "
                                f"({errors} errors, {in_tok_total + out_tok_total} tokens)"
                            ),
                            current_path=abs_path,
                        )
                    )
        except JobCancelledError:
            status = "cancelled"
        except Exception as exc:
            status = "failed"
            errors += 1
            logger.exception("AI enrichment batch failed: %s", exc)

        return AiEnrichSummary(
            status=status,
            enriched_count=enriched,
            cached_skipped=cached_skipped,
            error_count=errors,
            input_tokens=in_tok_total,
            output_tokens=out_tok_total,
            retries_used=retries_total,
        )
