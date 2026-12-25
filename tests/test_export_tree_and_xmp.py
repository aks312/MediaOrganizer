"""Tests fixing the flat folder tree bug (H:/test vs H:\\test), defaults, and AI XMP export."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.hasher import TwoStageHasher
from src.core.paths import resolve_binary
from src.core.plugin_base import (
    EnrichmentResult,
    ExportContext,
    ExportPlanItem,
    FileRecord,
    MetadataRecord,
)
from src.core.scanner import MediaScanner
from src.core.timestamps import apply_file_timestamps, datetime_to_unix_ns, read_file_timestamps
from src.plugins.media.pipeline import run_metadata_extraction
from src.plugins.media.plugin import MediaDomainPlugin
from src.plugins.media.strategies import HybridBucketStrategy
from src.ui.main_window import MainWindow
from src.ui.views.export_view import build_export_tree_index
from tests.conftest import make_test_image, snapshot_tree


def test_default_checkbox_flags() -> None:
    cfg = AppConfig()
    assert cfg.use_capture_date_for_timestamps is False
    assert cfg.split_videos is False
    assert cfg.write_ai_xmp is True
    assert cfg.default_folder_strategy == "hybrid_bucket"


def test_hybrid_tree_nesting_mixed_slashes_never_flat(tmp_path: Path) -> None:
    strat = HybridBucketStrategy()
    # Test forward-slash Windows style root (H:/test) vs backslash normalized destinations (H:\test\...)
    ctx_fwd = ExportContext(Path("H:/test"), "hybrid_bucket", "{screen}{device}_{date}_{orig}", split_videos=False)

    cam_img = FileRecord(1, 1, r"C:\DCIM\IMG_1.jpg", "IMG_1.jpg", "IMG_1.jpg", ".jpg", "jpg", "photo", 1000, 0, 0, 0)
    cam_vid = FileRecord(2, 1, r"C:\DCIM\VID_1.mp4", "VID_1.mp4", "VID_1.mp4", ".mp4", "video", "video", 5000, 0, 0, 0)
    raw = FileRecord(3, 1, r"C:\DCIM\DSC_1.cr3", "DSC_1.cr3", "DSC_1.cr3", ".cr3", "raw", "raw", 9000, 0, 0, 0)
    shot = FileRecord(4, 1, r"C:\Screenshots\s.png", "s.png", "s.png", ".png", "png", "photo", 2000, 0, 0, 0)
    wa = FileRecord(5, 1, r"C:\WhatsApp Images\w.jpg", "w.jpg", "w.jpg", ".jpg", "jpg", "photo", 1500, 0, 0, 0)

    m_cam = MetadataRecord(capture_date="2025-11-10T12:00:00", normalized_device="Canon EOS M200")
    m_shot = MetadataRecord(capture_date="2025-11-10T12:00:00", normalized_device="WindowsPC", is_screenshot=True)

    # With split_videos=False, photo & video stay together in Camera_Roll/2025/11 - November
    assert strat.compute_relative_folder(cam_img, m_cam, ctx_fwd) == Path("Camera_Roll/2025/11 - November")
    assert strat.compute_relative_folder(cam_vid, m_cam, ctx_fwd) == Path("Camera_Roll/2025/11 - November")
    assert strat.compute_relative_folder(raw, m_cam, ctx_fwd) == Path("RAW/2025/11 - November")
    assert strat.compute_relative_folder(shot, m_shot, ctx_fwd) == Path("Screenshots/2025/11 - November")
    assert strat.compute_relative_folder(wa, m_cam, ctx_fwd) == Path("Social_Apps/2025/11 - November")

    plan = [
        ExportPlanItem(1, cam_img.abs_path, r"H:\test\Camera_Roll\2025\11 - November\Canon_EOS_M200_2025-11-10_120000_IMG_1.jpg", 1000, None, "copy", metadata=m_cam),
        ExportPlanItem(2, raw.abs_path, r"H:\test\RAW\2025\11 - November\Canon_EOS_M200_2025-11-10_120000_DSC_1.cr3", 9000, None, "copy", metadata=m_cam),
        ExportPlanItem(3, shot.abs_path, r"H:\test\Screenshots\2025\11 - November\screen_WindowsPC_2025-11-10_120000_s.png", 2000, None, "copy", metadata=m_shot),
        ExportPlanItem(4, wa.abs_path, r"H:\test\Social_Apps\2025\11 - November\Canon_EOS_M200_2025-11-10_120000_w.jpg", 1500, None, "copy", metadata=m_cam),
    ]

    for dest_style in ("H:/test", r"H:\test"):
        tree = build_export_tree_index(plan, dest_style)
        assert tree.files == [], f"Files collapsed flat under root for {dest_style}!"
        assert set(tree.subfolders.keys()) == {"Camera_Roll", "RAW", "Screenshots", "Social_Apps"}
        assert tree.subfolders["Camera_Roll"].subfolders["2025"].subfolders["11 - November"].file_count == 1

    # Verify ExportView QTreeWidget renders nested folder children (not flat files under root)
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path), default_destination="H:/test")
    db = DatabaseManager(cfg.db_path)
    plugin = MediaDomainPlugin()
    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=SecretStore(service="MediaVaultTreeTest"))
    try:
        win._export._dest_edit.setText("H:/test")
        win._export._on_plan_ready(plan)
        root_item = win._export._tree.topLevelItem(0)
        assert root_item is not None
        child_labels = {root_item.child(i).text(0) for i in range(root_item.childCount())}
        assert child_labels == {"Camera_Roll", "RAW", "Screenshots", "Social_Apps"}
    finally:
        win.close()
        app.processEvents()


def test_ai_xmp_export_preserves_exif_date_and_win32_timestamps(tmp_path: Path) -> None:
    exiftool = resolve_binary("exiftool.exe")
    if exiftool is None:
        return  # Verified via real ExifTool when bundled

    src = tmp_path / "src"
    dest = tmp_path / "dest"
    img = make_test_image(src / "ORIG_PUNE_01.jpg", exif_dt="2024:11:15 20:30:45", make="Samsung", model="dm1q")
    c_ns = datetime_to_unix_ns(datetime(2023, 2, 10, 9, 0, 0, tzinfo=UTC))
    m_ns = datetime_to_unix_ns(datetime(2024, 11, 16, 10, 0, 0, tzinfo=UTC))
    apply_file_timestamps(img, c_ns, m_ns, m_ns)
    before = snapshot_tree(src)

    db = DatabaseManager(tmp_path / "xmp.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        TwoStageHasher(db).run(hash_unique_files=True)
        run_metadata_extraction(db, plugin)

        rec = db.fetch_non_junk_files()[0]
        assert rec.blake3_hash is not None
        db.upsert_enrichment(
            EnrichmentResult(
                blake3_hash=rec.blake3_hash,
                model_name="gemini-2.5-flash",
                caption="Night photo shot on Samsung Galaxy S23 in Pune",
                tags=("pune", "night", "samsung"),
                category="travel",
                event_label="Pune Weekend Nov 2024",
                scene_type="travel",
            )
        )

        exporter = SafeExporter(db, plugin)
        plan = exporter.build_export_plan(dest, strategy_name="hybrid_bucket", naming_template="{screen}{device}_{date}_{orig}")
        summary = exporter.execute_export(
            plan,
            dest,
            strategy_name="hybrid_bucket",
            naming_template="{screen}{device}_{date}_{orig}",
            dry_run=False,
            write_xmp_sidecars=False,
            embed_xmp_tags=True,
            write_ai_xmp=True,
            preserve_timestamps=True,
            use_capture_date_for_timestamps=False,
            disk_space_margin_bytes=1024,
        )
        assert summary.copied_count == 1
        item = db.list_export_items(summary.run_id)[0]
        assert item["verified_copy_hash_match"] == 1
        assert item["post_xmp_hash"] is not None

        dest_file = Path(item["destination_path"])
        assert "Camera_Roll" in dest_file.parts
        assert "Samsung_Galaxy_S23" in dest_file.name

        # Read back embedded XMP + Windows Explorer native Properties->Details tags!
        raw = subprocess.run(
            [str(exiftool), "-json", "-G1", str(dest_file)],
            capture_output=True,
            text=True,
            check=True,
        )
        tags = json.loads(raw.stdout)[0]
        assert tags.get("XMP-xmpMM:PreservedFileName") == "ORIG_PUNE_01.jpg"
        assert "Night photo shot on Samsung Galaxy S23" in str(tags.get("XMP-dc:Description", ""))
        assert "Pune Weekend Nov 2024" in str(tags.get("XMP-iptcExt:Event", ""))
        assert "pune" in str(tags.get("XMP-dc:Subject", ""))
        assert "Pune Weekend Nov 2024" in str(tags.get("IFD0:XPTitle") or tags.get("EXIF:XPTitle") or "")
        assert "ORIG_PUNE_01.jpg" in str(tags.get("IFD0:XPComment") or tags.get("EXIF:XPComment") or "")
        assert "pune" in str(tags.get("IFD0:XPKeywords") or tags.get("EXIF:XPKeywords") or "").lower()
        assert "pune" in str(tags.get("IPTC:Keywords") or "").lower()
        assert (
            tags.get("ExifIFD:DateTimeOriginal") or tags.get("EXIF:DateTimeOriginal")
        ) == "2024:11:15 20:30:45"

        # Original Win32 Creation & Modified restored AFTER ExifTool write!
        got_c, got_m, _ = read_file_timestamps(dest_file)
        assert abs(got_m - m_ns) < 2_000_000_000
        if os.name == "nt":
            assert abs(got_c - c_ns) < 2_000_000_000

        # Source untouched!
        assert snapshot_tree(src) == before
    finally:
        plugin.close()
        db.close_all()
