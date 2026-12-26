"""Tests verifying all 7 existing + 5 new quick-lookup folder strategies and nested Tree Preview."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from src.core.config import AppConfig, SecretStore
from src.core.database import DatabaseManager
from src.core.plugin_base import (
    EnrichmentResult,
    ExportContext,
    ExportPlanItem,
    FileRecord,
    MetadataRecord,
)
from src.plugins.media.plugin import MediaDomainPlugin
from src.plugins.media.strategies import default_folder_strategies
from src.ui.main_window import MainWindow
from src.ui.views.export_view import build_export_tree_index


def _rec(name: str, *, category: str = "photo", path: str | None = None) -> FileRecord:
    return FileRecord(
        1, 1, path or rf"C:\Src\{name}", name, name, Path(name).suffix.lower(), "jpg", category, 1024, 0, 0, 0
    )


def test_all_existing_strategies_retained_plus_five_new() -> None:
    names = [s.name for s in default_folder_strategies()]
    expected_existing = [
        "hybrid_bucket",
        "date_year_month",
        "date_year_month_name",
        "date_year_only",
        "device_then_year_month",
        "category_then_year_month",
        "event_or_date",
    ]
    expected_new = [
        "location_year",
        "year_event_or_city",
        "year_month_day_place",
        "year_quarter",
        "bucket_device_year",
        "bucket_device_year_month",
    ]
    for old in expected_existing:
        assert old in names, f"Existing strategy removed: {old}"
    for new in expected_new:
        assert new in names, f"New strategy missing: {new}"
    assert len(names) == len(expected_existing) + len(expected_new) == 13


def test_five_new_strategies_routing_and_nested_tree_preview(tmp_path: Path) -> None:
    plugin = MediaDomainPlugin()
    ctx = ExportContext(destination_root=tmp_path / "dest", strategy_name="", naming_template="", split_screenshots=True, split_videos=False)
    ctx_split_vid = ExportContext(destination_root=tmp_path / "dest", strategy_name="", naming_template="", split_screenshots=True, split_videos=True)

    geo_meta = MetadataRecord(
        capture_date="2025-11-08T14:00:00",
        normalized_device="Apple_iPhone_15",
        location_country="India",
        location_state="Maharashtra",
        location_city="Pune",
    )
    same_state_meta = MetadataRecord(
        capture_date="2025-02-10T10:00:00",
        normalized_device="Google_Pixel_9",
        location_country="Singapore",
        location_state="Singapore",
        location_city="Singapore",
    )
    nogps_meta = MetadataRecord(capture_date="2025-05-03T09:00:00", normalized_device="Canon_EOS_R6")
    shot_meta = MetadataRecord(capture_date="2025-08-20T12:00:00", normalized_device="WindowsPC", is_screenshot=True)
    nodate_meta = MetadataRecord(capture_date=None, normalized_device="Unknown")
    ai_event = EnrichmentResult("h1", "gemini-2.5-flash", event_label="Pune Trip")

    # 1. location_year
    s1 = plugin.get_folder_strategy("location_year")
    assert s1.compute_relative_folder(_rec("a.jpg"), geo_meta, ctx).parts == ("Places", "India", "Maharashtra - Pune", "2025")
    assert s1.compute_relative_folder(_rec("b.jpg"), same_state_meta, ctx).parts == ("Places", "Singapore", "Singapore", "2025")
    assert s1.compute_relative_folder(_rec("c.jpg"), nogps_meta, ctx).parts == ("No_Location", "2025", "05 - May")
    assert s1.compute_relative_folder(_rec("s.png"), shot_meta, ctx).parts == ("Screenshots", "2025", "08 - August")
    assert s1.compute_relative_folder(_rec("u.jpg"), nodate_meta, ctx).parts == ("Unsorted_NoDate",)

    # 2. year_event_or_city
    s2 = plugin.get_folder_strategy("year_event_or_city")
    assert s2.compute_relative_folder(_rec("a.jpg"), geo_meta, ctx, ai_event).parts == ("2025", "11 - Pune Trip")
    assert s2.compute_relative_folder(_rec("a.jpg"), geo_meta, ctx).parts == ("2025", "11 - Pune")
    assert s2.compute_relative_folder(_rec("c.jpg"), nogps_meta, ctx).parts == ("2025", "05 - May")
    assert s2.compute_relative_folder(_rec("u.jpg"), nodate_meta, ctx).parts == ("Unsorted_NoDate",)

    # 3. year_month_day_place
    s3 = plugin.get_folder_strategy("year_month_day_place")
    assert s3.compute_relative_folder(_rec("a.jpg"), geo_meta, ctx).parts == ("2025", "11 - November", "2025-11-08 - Pune")
    assert s3.compute_relative_folder(_rec("c.jpg"), nogps_meta, ctx).parts == ("2025", "05 - May", "2025-05-03")
    assert s3.compute_relative_folder(_rec("u.jpg"), nodate_meta, ctx).parts == ("Unsorted_NoDate",)

    # 4. year_quarter
    s4 = plugin.get_folder_strategy("year_quarter")
    assert s4.compute_relative_folder(_rec("b.jpg"), same_state_meta, ctx).parts == ("2025", "Q1 (Jan-Mar)")
    assert s4.compute_relative_folder(_rec("c.jpg"), nogps_meta, ctx).parts == ("2025", "Q2 (Apr-Jun)")
    assert s4.compute_relative_folder(_rec("s.png"), shot_meta, ctx).parts == ("Screenshots", "2025", "Q3 (Jul-Sep)")
    assert s4.compute_relative_folder(_rec("a.jpg"), geo_meta, ctx).parts == ("2025", "Q4 (Oct-Dec)")
    assert s4.compute_relative_folder(_rec("u.jpg"), nodate_meta, ctx).parts == ("Unsorted_NoDate",)

    # 5. bucket_device_year
    s5 = plugin.get_folder_strategy("bucket_device_year")
    assert s5.compute_relative_folder(_rec("a.jpg"), geo_meta, ctx).parts == ("Camera_Roll", "Apple_iPhone_15", "2025")
    assert s5.compute_relative_folder(_rec("r.cr3", category="raw"), nogps_meta, ctx).parts == ("RAW", "Canon_EOS_R6", "2025")
    assert s5.compute_relative_folder(_rec("s.png"), shot_meta, ctx).parts == ("Screenshots", "WindowsPC", "2025")
    assert s5.compute_relative_folder(_rec("wa.jpg", path=r"C:\WhatsApp Images\wa.jpg"), geo_meta, ctx).parts == ("Social_Apps", "2025")
    assert s5.compute_relative_folder(_rec("v.mp4", category="video"), geo_meta, ctx_split_vid).parts == ("Videos", "Apple_iPhone_15", "2025")
    assert s5.compute_relative_folder(_rec("u.jpg"), nodate_meta, ctx).parts == ("Unsorted_NoDate",)

    # 6. bucket_device_year_month + Group by Platform (Android / iOS / Camera / PC)
    ctx_plat = ExportContext(
        destination_root=tmp_path / "dest", strategy_name="", naming_template="",
        split_screenshots=True, split_videos=True, group_by_platform=True,
    )
    s6 = plugin.get_folder_strategy("bucket_device_year_month")
    asus_meta = MetadataRecord(capture_date="2023-11-10T08:00:00", normalized_device="ASUS ZenFone 5Z", device_platform="Android")
    canon_meta = MetadataRecord(capture_date="2023-11-10T08:00:00", normalized_device="Canon EOS 1300D", device_platform="Camera")
    iphone_meta = MetadataRecord(capture_date="2022-05-01T08:00:00", normalized_device="Apple iPhone 8", device_platform="iOS")
    pc_meta = MetadataRecord(capture_date="2026-12-25T10:00:00", normalized_device="WindowsPC", device_platform="PC", is_screenshot=True)
    assert s5.compute_relative_folder(_rec("a.jpg"), asus_meta, ctx_plat).parts == ("Camera_Roll", "Android", "ASUS ZenFone 5Z", "2023")
    assert s6.compute_relative_folder(_rec("c.jpg"), canon_meta, ctx_plat).parts == ("Camera_Roll", "Camera", "Canon EOS 1300D", "2023", "11 - November")
    assert s6.compute_relative_folder(_rec("i.jpg"), iphone_meta, ctx_plat).parts == ("Camera_Roll", "iOS", "Apple iPhone 8", "2022", "05 - May")
    assert s6.compute_relative_folder(_rec("p.png"), pc_meta, ctx_plat).parts == ("Screenshots", "PC", "WindowsPC", "2026", "12 - December")
    assert s6.compute_relative_folder(_rec("wa.jpg", path=r"C:\WhatsApp\wa.jpg"), asus_meta, ctx_plat).parts == ("Social_Apps", "2023", "11 - November")
    assert s6.compute_relative_folder(_rec("u.jpg"), nodate_meta, ctx_plat).parts == ("Unsorted_NoDate",)

    # Verify nested lazy tree preview for every single new preset (zero flat collapse!)
    dest_root = r"H:\MediaOut"
    for name in ("location_year", "year_event_or_city", "year_month_day_place", "year_quarter", "bucket_device_year", "bucket_device_year_month"):
        rel = plugin.get_folder_strategy(name).compute_relative_folder(_rec("a.jpg"), geo_meta, ctx, ai_event)
        plan = [
            ExportPlanItem(1, r"C:\Src\a.jpg", str(Path(dest_root) / rel / "a.jpg"), 1024, "h1", "copy")
        ]
        root_node = build_export_tree_index(plan, dest_root)
        assert len(root_node.subfolders) == 1 and not root_node.files, f"Tree collapsed flat for {name}"

    # Verify dropdown contains all 13 items with non-empty tooltips
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(data_dir=str(tmp_path))
    db = DatabaseManager(cfg.db_path)
    win = MainWindow(config=cfg, db=db, plugin=plugin, secrets=SecretStore(service="MediaVaultStratTest"))
    try:
        combo = win._export._strategy_combo
        assert combo.count() == 13
        for i in range(combo.count()):
            tip = combo.itemData(i, Qt.ItemDataRole.ToolTipRole)
            assert isinstance(tip, str) and tip.strip() != ""
    finally:
        win.close()
        app.processEvents()
