"""Unit tests for the MediaVault photo/video domain plugin."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from src.core.database import DatabaseManager
from src.core.hasher import TwoStageHasher
from src.core.plugin_base import EnrichmentResult, ExportContext, FileRecord, MetadataRecord
from src.plugins.media.ai_enricher import (
    GeminiEnricher,
    build_metadata_payload,
    parse_batch_enrichment_json,
)
from src.plugins.media.date_resolver import parse_date_from_filename, resolve_capture_date
from src.plugins.media.device_detector import detect_device, normalize_device_name
from src.plugins.media.formats import classify_extension, detect_live_photo_pairs
from src.plugins.media.junk_filter import detect_junk
from src.plugins.media.metadata import MediaMetadataExtractor, write_xmp_sidecar
from src.plugins.media.phash import cluster_near_duplicates, compute_image_phashes
from src.plugins.media.plugin import MediaDomainPlugin
from src.plugins.media.screenshot_detector import classify_screenshot
from src.plugins.media.strategies import TemplateNamingStrategy, default_folder_strategies
from tests.conftest import make_test_image


def test_formats_and_live_photo_pairing() -> None:
    assert classify_extension(".HEIC") == (True, "heic", "photo")
    assert classify_extension(".CR3") == (True, "cr3", "raw")
    assert classify_extension(".MOV") == (True, "mov", "video")
    assert classify_extension(".docx")[0] is False

    heic = FileRecord(1, 1, r"C:\A\IMG_1001.HEIC", "IMG_1001.HEIC", "IMG_1001.HEIC", ".heic", "heic", "photo", 10, 0, 0, 0)
    mov = FileRecord(2, 1, r"C:\A\IMG_1001.MOV", "IMG_1001.MOV", "IMG_1001.MOV", ".mov", "mov", "video", 20, 0, 0, 0)
    other = FileRecord(3, 1, r"C:\B\IMG_1001.MOV", "IMG_1001.MOV", "IMG_1001.MOV", ".mov", "mov", "video", 20, 0, 0, 0)
    updates = detect_live_photo_pairs([heic, mov, other])
    assert len(updates) == 2
    assert updates[0][0] == updates[1][0]


def test_junk_filter() -> None:
    assert detect_junk(Path("C:/a/empty.jpg"), 0)[0] is True
    assert detect_junk(Path("C:/a/Thumbs.db"), 4096)[0] is True
    assert detect_junk(Path("C:/a/@eaDir/photo.jpg"), 50_000)[0] is True
    assert detect_junk(Path("C:/a/._IMG_1234.jpg"), 4096)[0] is True
    assert detect_junk(Path("C:/a/photo.jpg.tmp"), 50_000)[0] is True
    assert detect_junk(Path("C:/a/IMG_1234.jpg"), 50_000) == (False, "")


def test_date_resolver_precedence() -> None:
    dt, src, conf = resolve_capture_date(
        file_name="IMG_20220101_000000.jpg",
        raw_exif={"DateTimeOriginal": "2024:08:15 14:30:22"},
        raw_ffprobe={},
        ctime_ns=1_700_000_000_000_000_000,
        mtime_ns=1_700_000_000_000_000_000,
    )
    assert dt == "2024-08-15T14:30:22"
    assert src == "DateTimeOriginal"
    assert conf == "high"

    dt2, src2, conf2 = resolve_capture_date(
        file_name="WhatsApp Image 2023-05-04 at 09.12.33.jpg",
        raw_exif={"DateTimeOriginal": "0000:00:00 00:00:00"},
        raw_ffprobe={},
        ctime_ns=1_700_000_000_000_000_000,
        mtime_ns=1_700_000_000_000_000_000,
    )
    assert dt2 == "2023-05-04T09:12:33"
    assert src2 == "filename"
    assert conf2 == "medium"
    assert parse_date_from_filename("IMG-20241120-WA0003.jpg") is not None


def test_device_detector_and_normalizer() -> None:
    assert normalize_device_name("Apple", "iPhone15,2") == "Apple iPhone 14 Pro"
    assert normalize_device_name("Samsung", "SM-S918B") == "Samsung Galaxy S23 Ultra"
    assert normalize_device_name("Samsung", "dm1q") == "Samsung_Galaxy_S23"
    assert normalize_device_name("Canon", "Canon EOS R5") == "Canon EOS R5"

    _, _, dev, src = detect_device(r"D:\Backups\Pixel 8 Pro\IMG_001.jpg", {}, {})
    assert "Pixel 8 Pro" in dev
    assert src == "folder_hint"


def test_screenshot_detector_signals() -> None:
    is_shot, score, sigs = classify_screenshot(
        Path(r"C:\Users\me\Pictures\Screenshots\Screenshot_2024-08-15.png"),
        category="photo",
        width=1080,
        height=2400,
        raw_exif={},
    )
    assert is_shot is True
    assert score >= 0.60
    assert "filename_pattern" in sigs and "folder_keyword" in sigs

    is_shot2, score2, _ = classify_screenshot(
        Path(r"C:\DCIM\DSC_0001.JPG"),
        category="photo",
        width=4000,
        height=3000,
        raw_exif={"ExposureTime": 0.008, "FNumber": 2.8, "ISO": 100},
    )
    assert is_shot2 is False
    assert score2 < 0.2


def test_pillow_metadata_and_xmp_sidecar(tmp_path: Path) -> None:
    img = make_test_image(
        tmp_path / "cam.jpg",
        exif_dt="2024:06:10 18:20:30",
        make="Apple",
        model="iPhone16,1",
        with_camera_exposure=True,
    )
    extractor = MediaMetadataExtractor()
    rec = FileRecord(1, 1, str(img), "cam.jpg", "cam.jpg", ".jpg", "jpg", "photo", img.stat().st_size, 0, 0, 0)
    meta = extractor.extract(rec)
    extractor.close()

    assert meta.capture_date == "2024-06-10T18:20:30"
    assert meta.normalized_device == "Apple iPhone 15 Pro"
    assert meta.is_screenshot is False

    enrich = EnrichmentResult("abc", "gemini-2.5-flash", "Sunset beach", ("beach", "sunset"), "travel", "Goa Trip", "outdoor")
    xmp = write_xmp_sidecar(img, meta, enrich, original_filename="cam.jpg")
    assert xmp.is_file()
    tree = ET.parse(xmp)
    xml_str = ET.tostring(tree.getroot(), encoding="unicode")
    assert "Sunset beach" in xml_str and "PreservedFileName" in xml_str


def test_phash_near_duplicate_clustering(tmp_path: Path) -> None:
    orig = make_test_image(tmp_path / "orig.jpg", size=(600, 450), color=(30, 120, 200), pattern="gradient")
    resized = tmp_path / "resized.jpg"
    with Image.open(orig) as im:
        im.resize((300, 225), Image.Resampling.LANCZOS).save(resized, format="JPEG", quality=70)
    diff = make_test_image(tmp_path / "diff.jpg", size=(600, 450), color=(200, 40, 40), pattern="checker")

    p1, d1 = compute_image_phashes(orig)
    p2, d2 = compute_image_phashes(resized)
    p3, _ = compute_image_phashes(diff)
    assert p1 and d1 and p2 and d2 and p3

    groups = cluster_near_duplicates(
        [
            {"id": 1, "category": "photo", "file_size": 50000, "blake3_hash": "h1", "phash": p1, "width": 600, "height": 450},
            {"id": 2, "category": "photo", "file_size": 15000, "blake3_hash": "h2", "phash": p2, "width": 300, "height": 225},
            {"id": 3, "category": "photo", "file_size": 45000, "blake3_hash": "h3", "phash": p3, "width": 600, "height": 450},
        ],
        threshold=6,
    )
    assert len(groups) == 1
    _key, keeper_id, members = groups[0]
    assert keeper_id == 1
    assert {m[0] for m in members} == {1, 2}


def test_folder_and_naming_strategies() -> None:
    meta = MetadataRecord(
        capture_date="2024-08-15T14:30:22",
        normalized_device="Apple iPhone 15 Pro",
        is_screenshot=False,
    )
    rec = FileRecord(1, 1, r"C:\A\IMG_10.HEIC", "IMG_10.HEIC", "IMG_10.HEIC", ".heic", "heic", "photo", 10, 0, 0, 0, pair_group_id="live:1")
    ctx = ExportContext(Path("D:/Out"), "date_year_month", "{date}_{orig}", pair_stem_map={"live:1": "20240815_143022_IMG_10"})
    enrich = EnrichmentResult("h", "gemini-2.5-flash", event_label="Summer Trip")

    by_name = {s.name: s for s in default_folder_strategies()}
    assert by_name["date_year_month"].compute_relative_folder(rec, meta, ctx) == Path("2024/08")
    assert by_name["date_year_month_name"].compute_relative_folder(rec, meta, ctx) == Path("2024/08-Aug")
    assert by_name["date_year_only"].compute_relative_folder(rec, meta, ctx) == Path("2024")
    assert by_name["device_then_year_month"].compute_relative_folder(rec, meta, ctx) == Path("Apple iPhone 15 Pro/2024/08")
    assert by_name["category_then_year_month"].compute_relative_folder(rec, meta, ctx) == Path("Photos/2024/08")
    assert by_name["event_or_date"].compute_relative_folder(rec, meta, ctx, enrich) == Path("2024/Summer Trip")

    vid = FileRecord(2, 1, r"C:\A\IMG_10.MOV", "IMG_10.MOV", "IMG_10.MOV", ".mov", "mov", "video", 20, 0, 0, 0, pair_group_id="live:1")
    assert TemplateNamingStrategy().build_filename(vid, meta, ctx) == "20240815_143022_IMG_10.mov"


def test_ai_enricher_caches_by_blake3(tmp_path: Path) -> None:
    src = tmp_path / "src"
    img1 = make_test_image(src / "a.jpg", size=(1600, 1200))
    img2 = src / "b_copy.jpg"
    img2.write_bytes(img1.read_bytes())

    sample_payload = build_metadata_payload(
        {"blake3_hash": "abc", "file_name": "a.jpg", "abs_path": str(img1), "category": "photo"}
    )
    assert sample_payload["original_filename"] == "a.jpg"
    parsed = parse_batch_enrichment_json(
        '```json\n[{"id":"abc","summary_caption":"A test","tags":["Test","Demo"],"scene_category":"other","detected_event":""}]\n```'
    )
    assert parsed[0]["tags"] == ["test", "demo"]

    calls = {"count": 0}
    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        from src.core.scanner import MediaScanner

        db.add_source_folder(str(src))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run(hash_unique_files=True)
        digest = db.fetch_non_junk_files()[0].blake3_hash

        class _FakeModels:
            def generate_content(self, **_kwargs):
                calls["count"] += 1
                return SimpleNamespace(
                    text=json.dumps([
                        {
                            "id": digest,
                            "summary_caption": "Photo from archive",
                            "tags": ["archive", "photo"],
                            "scene_category": "other",
                            "detected_event": "Studio",
                        }
                    ]),
                    usage_metadata=SimpleNamespace(prompt_token_count=120, candidates_token_count=60),
                    candidates=[SimpleNamespace(finish_reason="STOP")],
                )

        enricher = GeminiEnricher(db, api_key="dummy", client=SimpleNamespace(models=_FakeModels()))
        est = enricher.estimate()
        assert est.total_candidates == 1
        assert est.to_enrich == 1

        summary = enricher.run(max_items=10)
        assert summary.status == "completed"
        assert summary.enriched_count == 1
        assert calls["count"] == 1
        assert summary.input_tokens == 120

        summary2 = enricher.run(max_items=10)
        assert summary2.enriched_count == 0
        assert calls["count"] == 1
    finally:
        plugin.close()
        db.close_all()
