"""Tests for Gemini AI enricher: retry backoff, error isolation, cache hits, key test, secret redaction."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

from src.core.database import DatabaseManager
from src.core.hasher import TwoStageHasher
from src.core.logging_config import SecretMaskFilter, mask_secrets
from src.core.scanner import MediaScanner
from src.plugins.media.ai_enricher import (
    GeminiEnricher,
    encode_thumbnail_jpeg,
    estimate_usd_cost,
    parse_enrichment_json,
    verify_api_key,
)
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image, snapshot_tree


def test_retry_backoff_on_429_and_error_isolation(tmp_path: Path) -> None:
    src = tmp_path / "src"
    p_ok = make_test_image(src / "1_ok_after_retry.jpg", color=(20, 80, 160))
    p_bad_json = make_test_image(src / "2_bad_json.jpg", color=(180, 40, 40), pattern="checker")
    p_blocked = make_test_image(src / "3_blocked.jpg", color=(40, 180, 40), pattern="gradient")
    p_dup = src / "4_dup_of_1.jpg"
    p_dup.write_bytes(p_ok.read_bytes())

    before = snapshot_tree(src)
    sleeps: list[float] = []
    call_counter = {"n": 0}

    class _FakeModels:
        def generate_content(self, **_kwargs):
            call_counter["n"] += 1
            n = call_counter["n"]
            if n == 1:
                raise RuntimeError("HTTP 429 RESOURCE_EXHAUSTED rate limit")
            if n == 2:
                return SimpleNamespace(
                    text=json.dumps(
                        {
                            "caption": "Blue striped scene",
                            "tags": ["blue", "stripes"],
                            "category": "object",
                            "event_label": "Studio",
                            "scene_type": "indoor",
                            "quality_notes": "sharp",
                        }
                    ),
                    usage_metadata=SimpleNamespace(prompt_token_count=350, candidates_token_count=90),
                    candidates=[SimpleNamespace(finish_reason="STOP")],
                )
            if n == 3:
                return SimpleNamespace(
                    text="not valid json {{{",
                    usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=10),
                    candidates=[SimpleNamespace(finish_reason="STOP")],
                )
            return SimpleNamespace(
                text="",
                candidates=[SimpleNamespace(finish_reason="SAFETY")],
                prompt_feedback=None,
            )

    fake_client = SimpleNamespace(models=_FakeModels())
    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run()

        enricher = GeminiEnricher(
            db,
            api_key="AIzaFakeKey1234567890abcdefghij",
            client=fake_client,
            max_retries=2,
            base_backoff_sec=0.5,
            sleep_fn=sleeps.append,
        )
        est = enricher.estimate(max_items=10)
        assert est.total_candidates == 3  # p_dup deduplicated!
        assert est.est_cost_usd > 0

        summary = enricher.run(max_items=10)
        assert summary.status == "completed"
        assert summary.enriched_count == 1
        assert summary.error_count == 2  # malformed JSON + safety-blocked isolated
        assert summary.retries_used == 1
        assert len(sleeps) == 1 and sleeps[0] >= 0.5

        ai_errors = db.list_ai_errors()
        assert len(ai_errors) == 2
        assert any("SAFETY" in e["error_message"] for e in ai_errors)

        # Duplicate & already-succeeded hash NEVER trigger another API call!
        prev_calls = call_counter["n"]
        assert p_bad_json.exists() and p_blocked.exists() and p_dup.exists()
        summary2 = enricher.run(max_items=10)
        # Only 2 previously failed uncached items retry; succeeded #1 and its dup stay cached.
        assert call_counter["n"] == prev_calls + 2
        assert summary2.cached_skipped == 1

        # Strictly DB-only: zero source bytes/mtimes changed!
        assert snapshot_tree(src) == before
    finally:
        plugin.close()
        db.close_all()


def test_api_key_check_cost_estimate_and_video_fallback(tmp_path: Path) -> None:
    fake_ok = SimpleNamespace(models=SimpleNamespace(get=lambda model: SimpleNamespace(name=model)))
    ok, msg = verify_api_key("dummy", "gemini-2.5-flash", client=fake_ok)
    assert ok is True and "gemini-2.5-flash" in msg

    fake_bad = SimpleNamespace(models=SimpleNamespace(get=lambda **_k: (_ for _ in ()).throw(RuntimeError("403 forbidden"))))
    ok2, msg2 = verify_api_key("dummy", "gemini-2.5-flash", client=fake_bad)
    assert ok2 is False and "failed" in msg2.lower()

    assert estimate_usd_cost(1_000_000, 1_000_000, "gemini-2.5-pro") > estimate_usd_cost(
        1_000_000, 1_000_000, "gemini-2.5-flash"
    )

    # Corrupt/missing video returns None cleanly without crashing
    assert encode_thumbnail_jpeg(str(tmp_path / "missing.mp4"), category="video") is None

    try:
        parse_enrichment_json("")
        raise AssertionError("Expected ValueError for empty JSON")
    except ValueError:
        pass


def test_secret_mask_filter_redacts_keys() -> None:
    filt = SecretMaskFilter()
    rec = logging.LogRecord("test", logging.ERROR, "f.py", 1, "Request failed key=%s", ("AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz1234",), None)
    assert filt.filter(rec) is True
    assert "AIzaSy" not in rec.getMessage()
    assert "[REDACTED_API_KEY]" in rec.getMessage()
    assert "[REDACTED]" in mask_secrets("x-goog-api-key: secretvalue123")
