"""Tests for deep video device tags, downloaded-video detection, and folder consensus inference."""

from __future__ import annotations

from pathlib import Path

from src.core.database import DatabaseManager
from src.core.plugin_base import ExportContext, FileRecord, MetadataRecord
from src.plugins.media.device_detector import detect_device_ex, redetect_devices_db_only
from src.plugins.media.strategies import HybridBucketStrategy


def test_deep_video_tags_and_filename_signatures() -> None:
    # QuickTime VendorID appl + Core Media Video -> Apple iPhone (iOS)
    d_apple = detect_device_ex(
        r"D:\Clips\clip_01.mov",
        {"QuickTime:VendorID": "appl", "QuickTime:HandlerDescription": "Core Media Video"},
        {},
    )
    assert d_apple.normalized_device == "Apple iPhone"
    assert d_apple.platform == "iOS"
    assert d_apple.device_source == "metadata"

    # ffprobe com.samsung.android.* tag -> Samsung Galaxy (Android)
    d_sam = detect_device_ex(
        r"D:\Clips\20240501_120000.mp4",
        {},
        {"format": {"tags": {"com.samsung.android.version": "14"}}},
    )
    assert d_sam.normalized_device == "Samsung Galaxy"
    assert d_sam.platform == "Android"

    # Filename signatures when hardware tags absent
    assert detect_device_ex(r"D:\Raw\PXL_20250101_120000.mp4", {}, {}).normalized_device == "Google Pixel"
    assert detect_device_ex(r"D:\Raw\GOPR0123.MP4", {}, {}).platform == "Action_Cam"
    assert detect_device_ex(r"D:\Raw\GX010456.MP4", {}, {}).normalized_device == "GoPro"
    assert detect_device_ex(r"D:\Raw\DJI_0099.MOV", {}, {}).platform == "Drone"

    d_wa = detect_device_ex(r"D:\Dump\VID-20240812-WA0005.mp4", {}, {})
    assert d_wa.is_social_media is True
    assert d_wa.capture_app == "WhatsApp"

    d_sr = detect_device_ex(r"D:\Dump\RPReplay_Final1234.mp4", {}, {})
    assert d_sr.is_screen_recording is True
    assert d_sr.platform == "iOS"

    d_svid = detect_device_ex(r"D:\Dump\SVID_20250101_101010.mp4", {}, {})
    assert d_svid.is_screen_recording is True
    assert d_svid.platform == "Android"


def test_downloaded_video_detection_and_bucket_routing() -> None:
    d_mkv = detect_device_ex(r"D:\Videos\vacation_clip.mkv", {}, {})
    assert d_mkv.is_downloaded_video is True
    assert d_mkv.normalized_device == "Downloaded_Media"
    assert d_mkv.platform == "Other"

    d_rel = detect_device_ex(r"D:\Videos\Movie.Title.2024.1080p.WEB-DL.x264.mp4", {}, {})
    assert d_rel.is_downloaded_video is True

    d_lavf = detect_device_ex(
        r"D:\Videos\long_lecture.mp4",
        {},
        {"format": {"duration": "2400.0", "tags": {"encoder": "Lavf60.16.100"}}},
    )
    assert d_lavf.is_downloaded_video is True

    # Real camera clip with hardware metadata MUST NOT be treated as downloaded even if named 4k!
    d_real = detect_device_ex(
        r"D:\DCIM\trip_4k.mp4",
        {"QuickTime:Make": "Apple", "QuickTime:Model": "iPhone 15 Pro"},
        {},
    )
    assert d_real.is_downloaded_video is False
    assert d_real.platform == "iOS"

    strat = HybridBucketStrategy()
    ctx = ExportContext(destination_root=Path("D:/Out"), strategy_name="hybrid_bucket", naming_template="{orig}")
    f_dl = FileRecord(1, 1, r"D:\Videos\Movie.1080p.mp4", "Movie.1080p.mp4", "Movie.1080p.mp4", ".mp4", "mp4", "video", 1000, 0, 0, 0, is_downloaded_video=True)
    m_dl = MetadataRecord(capture_date="2024-06-10T10:00:00", normalized_device="Downloaded_Media", is_downloaded_video=True)
    assert strat.compute_relative_folder(f_dl, m_dl, ctx) == Path("Downloaded_Videos", "2024")

    f_wa = FileRecord(2, 1, r"D:\Dump\VID-20240812-WA0005.mp4", "VID.mp4", "VID.mp4", ".mp4", "mp4", "video", 1000, 0, 0, 0, is_social_media=True)
    m_wa = MetadataRecord(capture_date="2024-08-12T10:00:00", normalized_device="Unknown", is_social_media=True)
    assert strat.compute_relative_folder(f_wa, m_wa, ctx) == Path("Social_Apps", "2024", "08 - August")


def test_folder_consensus_guards_and_excluded_dirs(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "consensus.db")
    try:
        sid = db.add_source_folder(str(tmp_path / "src"))
        sess = db.create_scan_session("media")

        # Folder 1: 4 authoritative Canon EOS M200 + 1 Unknown video -> resolves via folder_consensus
        canon_dir = tmp_path / "src" / "Trip_Ooty"
        canon_files = [
            FileRecord(None, sid, str(canon_dir / f"IMG_{i}.JPG"), f"Trip_Ooty/IMG_{i}.JPG", f"IMG_{i}.JPG", ".jpg", "jpg", "photo", 1000, 0, 0, 0)
            for i in range(4)
        ] + [
            FileRecord(None, sid, str(canon_dir / "MVI_0099.MP4"), "Trip_Ooty/MVI_0099.MP4", "MVI_0099.MP4", ".mp4", "video", "video", 5000, 0, 0, 0)
        ]

        # Folder 2: Mixed 2 iPhone + 2 Pixel + 1 Unknown -> MUST stay Unknown (50% < 80%)
        mixed_dir = tmp_path / "src" / "Family_Event"
        mixed_files = [
            FileRecord(None, sid, str(mixed_dir / f"m_{i}.jpg"), f"Family_Event/m_{i}.jpg", f"m_{i}.jpg", ".jpg", "jpg", "photo", 1000, 0, 0, 0)
            for i in range(4)
        ] + [
            FileRecord(None, sid, str(mixed_dir / "clip_unk.mp4"), "Family_Event/clip_unk.mp4", "clip_unk.mp4", ".mp4", "video", "video", 5000, 0, 0, 0)
        ]

        # Folder 3: Excluded generic dir (WhatsApp) with 4 Canon + 1 Unknown -> MUST stay Unknown
        wa_dir = tmp_path / "src" / "WhatsApp"
        wa_files = [
            FileRecord(None, sid, str(wa_dir / f"w_{i}.jpg"), f"WhatsApp/w_{i}.jpg", f"w_{i}.jpg", ".jpg", "jpg", "photo", 1000, 0, 0, 0)
            for i in range(4)
        ] + [
            FileRecord(None, sid, str(wa_dir / "w_unk.mp4"), "WhatsApp/w_unk.mp4", "w_unk.mp4", ".mp4", "video", "video", 5000, 0, 0, 0)
        ]

        db.upsert_files_batch(canon_files + mixed_files + wa_files, sess)
        all_rows = {Path(f.abs_path).name: int(f.id) for f in db.fetch_non_junk_files() if f.id is not None}

        meta_items = []
        for i in range(4):
            meta_items.append((all_rows[f"IMG_{i}.JPG"], MetadataRecord(camera_make="Canon", camera_model="EOS M200", normalized_device="Canon EOS M200", device_source="metadata", device_platform="Camera", capture_date="2025-02-01T10:00:00", raw_exif={"Make": "Canon", "Model": "EOS M200"})))
        meta_items.append((all_rows["MVI_0099.MP4"], MetadataRecord(normalized_device="Unknown", device_source="none", capture_date="2025-02-05T10:00:00")))

        for i in (0, 1):
            meta_items.append((all_rows[f"m_{i}.jpg"], MetadataRecord(camera_make="Apple", camera_model="iPhone 15", normalized_device="Apple iPhone 15", device_source="metadata", device_platform="iOS", capture_date="2025-03-01T10:00:00", raw_exif={"Make": "Apple", "Model": "iPhone 15"})))
        for i in (2, 3):
            meta_items.append((all_rows[f"m_{i}.jpg"], MetadataRecord(camera_make="Google", camera_model="Pixel 8", normalized_device="Google Pixel 8", device_source="metadata", device_platform="Android", capture_date="2025-03-01T10:00:00", raw_exif={"Make": "Google", "Model": "Pixel 8"})))
        meta_items.append((all_rows["clip_unk.mp4"], MetadataRecord(normalized_device="Unknown", device_source="none", capture_date="2025-03-09T10:00:00")))

        for i in range(4):
            meta_items.append((all_rows[f"w_{i}.jpg"], MetadataRecord(camera_make="Canon", camera_model="EOS M200", normalized_device="Canon EOS M200", device_source="metadata", device_platform="Camera", raw_exif={"Make": "Canon", "Model": "EOS M200"})))
        meta_items.append((all_rows["w_unk.mp4"], MetadataRecord(normalized_device="Unknown", device_source="none")))

        db.upsert_metadata_batch(meta_items)
        summary = redetect_devices_db_only(db)
        assert summary.via_consensus == 1

        meta_after = db.get_metadata_map(list(all_rows.values()))
        assert meta_after[all_rows["MVI_0099.MP4"]].normalized_device == "Canon EOS M200"
        assert meta_after[all_rows["MVI_0099.MP4"]].device_source == "folder_consensus"
        assert meta_after[all_rows["clip_unk.mp4"]].normalized_device == "Unknown"
        assert meta_after[all_rows["w_unk.mp4"]].normalized_device == "Unknown"
    finally:
        db.close_all()
