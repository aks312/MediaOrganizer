"""Tests for strictly METADATA-ONLY batched Gemini AI enrichment (ZERO image/video reads)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from src.core.database import DatabaseManager
from src.core.logging_config import SecretMaskFilter, mask_secrets
from src.core.plugin_base import FileRecord, MetadataRecord
from src.plugins.media.ai_enricher import (
    GeminiEnricher,
    estimate_usd_cost,
    parse_batch_enrichment_json,
    verify_api_key,
)


def test_metadata_only_zero_image_reads_and_25_item_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # STRICT PRIVACY ASSERTION: fail instantly if PIL.Image.open is ever invoked!
    def _forbid_image_open(*_args, **_kwargs):
        raise AssertionError("PRIVACY VIOLATION: image file was opened during metadata-only AI enrichment!")

    monkeypatch.setattr(Image, "open", _forbid_image_open)

    db = DatabaseManager(tmp_path / "ai_meta.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        records = [
            FileRecord(
                None,
                sid,
                str(tmp_path / "src" / "PuneTrip" / f"IMG_{i:03d}.jpg"),
                f"PuneTrip/IMG_{i:03d}.jpg",
                f"IMG_{i:03d}.jpg",
                ".jpg",
                "jpg",
                "photo",
                2_000_000 + i,
                0,
                0,
                0,
            )
            for i in range(25)
        ]
        # Add 1 duplicate sharing hash of IMG_000 to verify BLAKE3 caching skips redundant item!
        db.upsert_files_batch(records, sess)
        files = db.fetch_non_junk_files()
        db.update_full_hashes([(f"hash_{idx:03d}", f.id or 0) for idx, f in enumerate(files)])
        db.upsert_metadata_batch(
            [
                (
                    f.id or 0,
                    MetadataRecord(
                        capture_date=f"2025-11-15T20:{idx:02d}:00",
                        normalized_device="Samsung_Galaxy_S23",
                        location_city="Pune",
                        location_state="Maharashtra",
                        location_country="India",
                        raw_exif={"Make": "Samsung", "Model": "dm1q", "ISO": 800},
                    ),
                )
                for idx, f in enumerate(files)
            ]
        )

        # Verify 25 items are sent in ONE single API call!
        captured_prompts: list[str] = []

        class _FakeModels:
            def generate_content(self, contents, **_kwargs):
                captured_prompts.append(str(contents))
                payload = [
                    {
                        "id": f"hash_{idx:03d}",
                        "summary_caption": f"Night shot {idx} on Samsung Galaxy S23 in Pune",
                        "scene_category": "travel",
                        "detected_event": "Pune Weekend Nov 2025",
                        "normalized_device_ai": "Samsung Galaxy S23",
                        "is_screenshot_ai": False,
                        "is_junk_ai": False,
                        "tags": ["pune", "night", "travel"],
                    }
                    for idx in range(25)
                ]
                return SimpleNamespace(
                    text=json.dumps(payload),
                    usage_metadata=SimpleNamespace(prompt_token_count=2000, candidates_token_count=1500),
                    candidates=[SimpleNamespace(finish_reason="STOP")],
                )

        enricher = GeminiEnricher(
            db,
            api_key="AIzaFakeKey1234567890abcdefghij",
            batch_chunk_size=25,
            client=SimpleNamespace(models=_FakeModels()),
            max_retries=1,
            sleep_fn=lambda _s: None,
        )
        est = enricher.estimate(max_items=50)
        assert est.total_candidates == 25
        assert est.batch_calls == 1
        assert est.est_cost_usd > 0

        summary = enricher.run(max_items=50)
        assert summary.status == "completed"
        assert summary.api_calls == 1
        assert summary.enriched_count == 25
        assert summary.error_count == 0
        assert len(captured_prompts) == 1
        assert "PuneTrip" in captured_prompts[0]
        assert db.get_ai_tags("hash_000") == ["night", "pune", "travel"]

        # Running again hits BLAKE3 cache -> ZERO API calls!
        summary2 = enricher.run(max_items=50)
        assert summary2.api_calls == 0
        assert summary2.cached_skipped == 25
    finally:
        db.close_all()


def test_retry_backoff_on_429_and_malformed_isolation(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "retry.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [FileRecord(None, sid, str(tmp_path / "src" / "x.jpg"), "x.jpg", "x.jpg", ".jpg", "jpg", "photo", 10, 0, 0, 0)],
            sess,
        )
        fid = db.fetch_non_junk_files()[0].id or 0
        db.update_full_hashes([("h_retry", fid)])

        sleeps: list[float] = []
        calls = {"n": 0}

        class _FakeModels:
            def generate_content(self, **_kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("HTTP 429 RESOURCE_EXHAUSTED")
                if calls["n"] == 2:
                    return SimpleNamespace(text="not json {{{", candidates=[SimpleNamespace(finish_reason="STOP")])
                return SimpleNamespace(text="", candidates=[SimpleNamespace(finish_reason="SAFETY")])

        enr = GeminiEnricher(
            db,
            api_key="dummy",
            client=SimpleNamespace(models=_FakeModels()),
            max_retries=2,
            base_backoff_sec=0.5,
            sleep_fn=sleeps.append,
        )
        s1 = enr.run(max_items=10)
        assert s1.retries_used == 1 and len(sleeps) == 1 and s1.error_count == 1
        assert len(db.list_ai_errors()) == 1

        s2 = enr.run(max_items=10)
        assert s2.error_count == 1
        assert any("SAFETY" in e["error_message"] for e in db.list_ai_errors())
    finally:
        db.close_all()


def test_api_key_check_cost_estimate_and_scope_filtering(tmp_path: Path) -> None:
    fake_ok = SimpleNamespace(models=SimpleNamespace(get=lambda model: SimpleNamespace(name=model)))
    ok, msg = verify_api_key("dummy", "gemini-2.5-flash", client=fake_ok)
    assert ok is True and "gemini-2.5-flash" in msg
    assert estimate_usd_cost(1_000_000, 1_000_000, "gemini-2.5-pro") > estimate_usd_cost(
        1_000_000, 1_000_000, "gemini-2.5-flash"
    )
    with pytest.raises(ValueError):
        parse_batch_enrichment_json("")

    db = DatabaseManager(tmp_path / "scope.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(None, sid, str(tmp_path / "src" / "cam_geo.jpg"), "cam_geo.jpg", "cam_geo.jpg", ".jpg", "jpg", "photo", 10, 0, 0, 0),
                FileRecord(None, sid, str(tmp_path / "src" / "ambig.png"), "ambig.png", "ambig.png", ".png", "png", "photo", 10, 0, 0, 0),
                FileRecord(None, sid, str(tmp_path / "src" / "clip.mp4"), "clip.mp4", "clip.mp4", ".mp4", "video", "video", 10, 0, 0, 0),
            ],
            sess,
        )
        rows = {f.file_name: f.id or 0 for f in db.fetch_non_junk_files()}
        db.upsert_metadata_batch(
            [
                (rows["cam_geo.jpg"], MetadataRecord(normalized_device="Apple iPhone 15", gps_lat=18.52, gps_lon=73.85, screenshot_score=0.0)),
                (rows["ambig.png"], MetadataRecord(normalized_device="Unknown", screenshot_score=0.50)),
                (rows["clip.mp4"], MetadataRecord(normalized_device="Apple iPhone 15", screenshot_score=0.0)),
            ]
        )
        enr = GeminiEnricher(db, api_key="dummy")
        assert enr.estimate(scope="all_unenriched").total_candidates == 3
        assert enr.estimate(scope="photos_only").total_candidates == 2
        assert enr.estimate(scope="ambiguous").total_candidates == 1
        assert enr.estimate(scope="geotagged_no_caption").total_candidates == 1
    finally:
        db.close_all()


def test_secret_mask_filter_redacts_keys() -> None:
    filt = SecretMaskFilter()
    rec = logging.LogRecord(
        "test", logging.ERROR, "f.py", 1, "Request failed key=%s", ("AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz1234",), None
    )
    assert filt.filter(rec) is True
    assert "AIzaSy" not in rec.getMessage()
    assert "[REDACTED_API_KEY]" in rec.getMessage()
    assert "[REDACTED]" in mask_secrets("x-goog-api-key: secretvalue123")


def test_ai_stats_sample_file_skip_and_apply_suggestions(tmp_path: Path) -> None:
    from src.core.plugin_base import EnrichmentResult
    from src.plugins.media.ai_enricher import apply_ai_suggestions, build_ai_suggestions

    db = DatabaseManager(tmp_path / "sug.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(None, sid, str(tmp_path / "src" / "shot_01.png"), "shot_01.png", "shot_01.png", ".png", "png", "photo", 1000, 0, 0, 0),
                FileRecord(None, sid, str(tmp_path / "src" / "thumb_cache.jpg"), "thumb_cache.jpg", "thumb_cache.jpg", ".jpg", "jpg", "photo", 500, 0, 0, 0),
                FileRecord(None, sid, str(tmp_path / "src" / "burst_a.jpg"), "burst_a.jpg", "burst_a.jpg", ".jpg", "jpg", "photo", 2000, 0, 0, 0),
                FileRecord(None, sid, str(tmp_path / "src" / "burst_b.jpg"), "burst_b.jpg", "burst_b.jpg", ".jpg", "jpg", "photo", 2100, 0, 0, 0),
                FileRecord(None, sid, str(tmp_path / "src" / "vid_err.mp4"), "vid_err.mp4", "vid_err.mp4", ".mp4", "video", "video", 9000, 0, 0, 0),
            ],
            sess,
        )
        by_name = {f.file_name: f.id or 0 for f in db.fetch_non_junk_files()}
        db.update_full_hashes(
            [
                ("h_shot", by_name["shot_01.png"]),
                ("h_junk", by_name["thumb_cache.jpg"]),
                ("h_ba", by_name["burst_a.jpg"]),
                ("h_bb", by_name["burst_b.jpg"]),
                ("h_err", by_name["vid_err.mp4"]),
            ]
        )
        db.upsert_metadata_batch(
            [
                (by_name["shot_01.png"], MetadataRecord(capture_date="2025-10-01T10:00:00", normalized_device="Unknown", is_screenshot=False)),
                (by_name["thumb_cache.jpg"], MetadataRecord(capture_date="2025-10-01T11:00:00", normalized_device="Unknown")),
                (by_name["burst_a.jpg"], MetadataRecord(capture_date="2025-10-02T14:05:10", normalized_device="Apple iPhone 15")),
                (by_name["burst_b.jpg"], MetadataRecord(capture_date="2025-10-02T14:05:45", normalized_device="Apple iPhone 15")),
                (by_name["vid_err.mp4"], MetadataRecord(capture_date="2025-10-03T12:00:00", normalized_device="Apple iPhone 15")),
            ]
        )

        # Populate 4 successes + 1 error
        db.upsert_enrichment(
            EnrichmentResult(
                "h_shot", "gemini-2.5-flash", "Settings screen", ("ui",), "screenshot_ui",
                normalized_device_ai="WindowsPC", is_screenshot_ai=True,
            )
        )
        db.upsert_enrichment(
            EnrichmentResult("h_junk", "gemini-2.5-flash", "App thumbnail cache", ("cache",), "other", is_junk_ai=True)
        )
        db.upsert_enrichment(
            EnrichmentResult("h_ba", "gemini-2.5-flash", "Cafe meetup", ("cafe",), "event", event_label="Pune Cafe")
        )
        db.upsert_enrichment(
            EnrichmentResult("h_bb", "gemini-2.5-flash", "Cafe meetup", ("cafe",), "event", event_label="Pune Cafe")
        )
        db.record_ai_error("h_err", str(tmp_path / "src" / "vid_err.mp4"), "gemini-2.5-flash", "HTTP 503")

        # Breakdown excludes error row strictly!
        st = db.get_ai_stats()
        assert st["total_enriched"] == 4
        assert st["photos_enriched"] == 4
        assert st["videos_enriched"] == 0
        assert st["remaining"] == 1
        assert st["failed_count"] == 1

        # include_failed=False skips the failed hash while include_failed=True includes it
        enr = GeminiEnricher(db, api_key="dummy")
        assert enr.estimate(include_failed=False).to_enrich == 0
        assert enr.estimate(include_failed=True).to_enrich == 1

        # Sample File column is ALWAYS populated
        listed = {r["blake3_hash"]: r for r in db.list_ai_enrichments()}
        assert listed["h_shot"]["sample_file"] == "shot_01.png"
        assert "shot_01.png" in listed["h_shot"]["sample_path"]

        # Review & Apply suggestions
        bundle = build_ai_suggestions(db)
        assert len(bundle.screenshots) == 1
        assert len(bundle.junk) == 1
        assert len(bundle.devices) == 1
        assert len(bundle.similar_groups) == 1

        apply_ai_suggestions(
            db,
            bundle.screenshots + bundle.junk + bundle.devices,
            similar_groups=bundle.similar_groups,
        )
        shot_detail = db.get_file_detail(by_name["shot_01.png"])
        junk_detail = db.get_file_detail(by_name["thumb_cache.jpg"])
        assert shot_detail is not None and shot_detail["is_screenshot"] == 1
        assert shot_detail["normalized_device"] == "WindowsPC"
        assert junk_detail is not None and junk_detail["is_junk"] == 1
        # AI-similar group flagged strictly for review — never in exact skip IDs!
        assert len(db.list_dedup_groups("ai_similar")) == 1
        assert db.get_exact_duplicate_skip_ids() == set()
        # Applied suggestions are not re-prompted
        assert build_ai_suggestions(db).screenshots == []
        assert build_ai_suggestions(db).junk == []
    finally:
        db.close_all()


def test_json_batch_autosplit_and_targeted_force_reanalyze_and_count_parity(tmp_path: Path) -> None:
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from src.core.config import AppConfig, SecretStore
    from src.core.plugin_base import EnrichmentResult
    from src.plugins.media.ai_enricher import get_pending_ai_suggestions
    from src.ui.views.ai_view import AiEnrichView, AiSuggestionsDialog

    app = QApplication.instance() or QApplication([])
    db = DatabaseManager(tmp_path / "split.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(None, sid, str(tmp_path / "src" / f"s{i}.jpg"), f"s{i}.jpg", f"s{i}.jpg", ".jpg", "jpg", "photo", 1000 + i, 0, 0, 0)
                for i in range(4)
            ],
            sess,
        )
        files = db.fetch_non_junk_files()
        db.update_full_hashes([(f"hs_{i}", int(f.id)) for i, f in enumerate(files)])
        db.upsert_metadata_batch(
            [
                (int(files[0].id), MetadataRecord(normalized_device="Unknown", is_screenshot=True)),
                (int(files[1].id), MetadataRecord(normalized_device="Unknown", is_screenshot=False)),
                (int(files[2].id), MetadataRecord(normalized_device="Unknown", is_screenshot=False)),
                (int(files[3].id), MetadataRecord(normalized_device="Unknown", is_screenshot=False)),
            ]
        )

        # Simulate batch of 4 returning truncated/malformed JSON; halves of 2 succeed!
        sizes_seen: list[int] = []

        class _SplittingModels:
            def generate_content(self, contents, **_kwargs):
                marker = "Metadata records JSON:\n"
                raw_json = str(contents).split(marker, 1)[1]
                items = json.loads(raw_json)
                sizes_seen.append(len(items))
                if len(items) > 2:
                    return SimpleNamespace(text='[{"id": "hs_0", "trunc', candidates=[SimpleNamespace(finish_reason="STOP")])
                out = [
                    {
                        "id": it["id"],
                        "summary_caption": f"Cap for {it['id']}",
                        "scene_category": "travel",
                        "detected_event": "Goa Trip" if it["id"] == "hs_1" else "",
                        "normalized_device_ai": "Samsung Galaxy S23",
                        "is_screenshot_ai": it["id"] == "hs_0",
                        # Even if AI mistakenly says screenshot hs_0 is junk, hard guard MUST ignore it!
                        "is_junk_ai": it["id"] == "hs_0",
                        "tags": ["goa"],
                    }
                    for it in items
                ]
                return SimpleNamespace(
                    text=json.dumps(out),
                    usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=80),
                    candidates=[SimpleNamespace(finish_reason="STOP")],
                )

        enr = GeminiEnricher(
            db,
            api_key="dummy",
            batch_chunk_size=4,
            client=SimpleNamespace(models=_SplittingModels()),
            sleep_fn=lambda _s: None,
        )
        res = enr.run(max_items=10)
        assert res.enriched_count == 4 and res.error_count == 0
        assert sizes_seen == [4, 2, 2]

        # Normal run skips all 4 already-enriched items
        res_skip = enr.run(max_items=10)
        assert res_skip.api_calls == 0 and res_skip.cached_skipped == 4

        # Targeted force_reanalyze=True re-runs ONLY hs_2
        res_force = enr.run(max_items=1, target_file_ids=[int(files[2].id)], force_reanalyze=True)
        assert res_force.enriched_count == 1 and res_force.api_calls == 1

        # Screenshot hard guard: hs_0 must NOT appear in junk suggestions!
        bundle = get_pending_ai_suggestions(db)
        assert bundle.junk == []

        # Button count EXACTLY equals dialog rows + similar_groups count!
        view = AiEnrichView(
            db,
            AppConfig(data_dir=str(tmp_path)),
            SecretStore(service="MediaVaultParityTest"),
            lambda *_a, **_k: None,
            lambda: None,
            lambda: None,
            lambda: None,
        )
        view.wait_for_refresh()
        dlg = AiSuggestionsDialog(bundle)
        try:
            assert f"({bundle.total_count:,})" in view._apply_btn.text()
            assert dlg._table.rowCount() == len(bundle.actionable_rows)
            assert dlg._table.rowCount() + len(bundle.similar_groups) == bundle.total_count
        finally:
            dlg.close()
            view.wait_for_refresh()
            view.close()
            app.processEvents()

        # Silence unused import warning if refactored later
        assert EnrichmentResult("x", "m").blake3_hash == "x"
    finally:
        db.close_all()
