"""Tests for 5-layer device engine, persistent device_aliases merge, and AI device resolver."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from src.core.database import DatabaseManager
from src.core.plugin_base import FileRecord, MetadataRecord
from src.plugins.media.ai_enricher import resolve_devices_with_ai
from src.plugins.media.device_detector import detect_device_ex, redetect_devices_db_only


def test_five_layer_device_engine_and_app_blocklist() -> None:
    d_asus1 = detect_device_ex(r"D:\Photos\a.jpg", {"Make": "asus", "Model": "ASUS_Z01RD"}, {})
    d_asus2 = detect_device_ex(r"D:\Photos\b.jpg", {"Make": "ASUS", "Model": "ASUS_Z01R_1"}, {})
    assert d_asus1.normalized_device == "ASUS ZenFone 5Z" and d_asus1.platform == "Android"
    assert d_asus2.normalized_device == "ASUS ZenFone 5Z" and d_asus2.platform == "Android"

    d_sony_dirty = detect_device_ex(r"D:\Backup\264 ILCE-3000\DSC0001.JPG", {}, {})
    assert d_sony_dirty.normalized_device == "Sony ILCE-3000" and d_sony_dirty.platform == "Camera"
    assert not d_sony_dirty.normalized_device.startswith("264")

    d_iphone = detect_device_ex(r"D:\Photos\IMG_1.HEIC", {"Make": "Apple", "Model": "iPhone 8"}, {})
    assert d_iphone.normalized_device == "Apple iPhone 8" and d_iphone.platform == "iOS"

    d_pc = detect_device_ex(r"D:\Shots\Screenshot 2026-12-24 185427.png", {}, {})
    assert d_pc.normalized_device == "WindowsPC" and d_pc.platform == "PC"

    # App blocklist guard: 1998 Cam MUST NOT become hardware camera!
    d_app_only = detect_device_ex(r"D:\Photos\x.jpg", {"Model": "1998 Cam", "Software": "1998 Cam 2.1"}, {})
    assert d_app_only.normalized_device == "Unknown"
    assert d_app_only.capture_app == "1998 Cam"
    assert d_app_only.platform == "Other"
    assert d_app_only.device_source == "app_only"

    # When real hardware exists alongside an app in Software, keep real hardware + preserve capture_app!
    d_hw_and_app = detect_device_ex(
        r"D:\Photos\y.jpg",
        {"Make": "Samsung", "Model": "SM-S918B", "Software": "Snapseed"},
        {},
    )
    assert d_hw_and_app.normalized_device == "Samsung Galaxy S23 Ultra"
    assert d_hw_and_app.platform == "Android"
    assert d_hw_and_app.capture_app == "Snapseed"


def test_device_aliases_merge_updates_db_fts5_and_persists(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "dev_merge.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")
        db.upsert_files_batch(
            [
                FileRecord(None, sid, str(tmp_path / "src" / "a.jpg"), "a.jpg", "a.jpg", ".jpg", "jpg", "photo", 1000, 0, 0, 0),
                FileRecord(None, sid, str(tmp_path / "src" / "b.jpg"), "b.jpg", "b.jpg", ".jpg", "jpg", "photo", 1200, 0, 0, 0),
            ],
            sess,
        )
        files = db.fetch_non_junk_files()
        db.upsert_metadata_batch(
            [
                (int(files[0].id), MetadataRecord(normalized_device="RAW_CODE_A", device_platform="Other")),
                (int(files[1].id), MetadataRecord(normalized_device="RAW_CODE_B", device_platform="Other")),
            ]
        )

        updated, exp_cnt, fids = db.rename_or_merge_devices(
            ["RAW_CODE_A", "RAW_CODE_B"], "ASUS ZenFone 5Z", "Android"
        )
        assert updated == 2 and exp_cnt == 0 and len(fids) == 2

        # FTS5 immediately searchable by new canonical name!
        assert db.count_catalog(search="ZenFone") == 2

        # Re-detect respects persisted device_aliases!
        redet = redetect_devices_db_only(db)
        assert redet.checked == 2
        det = db.get_file_detail(int(files[0].id))
        assert det is not None and det["normalized_device"] == "ASUS ZenFone 5Z"
        assert det["device_platform"] == "Android"
    finally:
        db.close_all()


def test_ai_device_resolver_sends_only_text_zero_images(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid_open(*_a, **_k):
        raise AssertionError("Image opened during metadata-only AI device resolver!")

    monkeypatch.setattr(Image, "open", _forbid_open)
    captured: list[str] = []

    class _FakeModels:
        def generate_content(self, contents, **_k):
            captured.append(str(contents))
            return SimpleNamespace(
                text=json.dumps(
                    [
                        {
                            "raw_device": "264 ILCE-3000",
                            "canonical_name": "Sony ILCE-3000",
                            "platform_category": "Camera",
                            "is_app_not_hardware": False,
                            "confidence": "high",
                            "reason": "Sony Alpha mirrorless model",
                        }
                    ]
                ),
                candidates=[SimpleNamespace(finish_reason="STOP")],
            )

    suggestions = resolve_devices_with_ai(
        [{"device_name": "264 ILCE-3000", "sample_raw_tags": "ILCE-3000", "sample_folders": "Backup", "file_count": 42}],
        api_key="dummy",
        client=SimpleNamespace(models=_FakeModels()),
    )
    assert len(suggestions) == 1
    assert suggestions[0].canonical_name == "Sony ILCE-3000"
    assert suggestions[0].platform_category == "Camera"
    assert len(captured) == 1 and "264 ILCE-3000" in captured[0]
