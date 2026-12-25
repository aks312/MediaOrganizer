"""Offline GPS reverse geocoding tests using real ExifTool 13.71 (-api geolocation)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.core.database import DatabaseManager
from src.core.paths import resolve_binary
from src.core.scanner import MediaScanner
from src.plugins.media.metadata import _parse_location
from src.plugins.media.pipeline import run_metadata_extraction
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image


def test_exiftool_offline_geolocation_pune_and_paris_searchable(tmp_path: Path) -> None:
    exiftool = resolve_binary("exiftool.exe")
    if exiftool is None:
        pytest.skip("exiftool.exe not installed; skipping real offline geolocation test.")

    src = tmp_path / "geo_src"
    pune = make_test_image(src / "pune.jpg", color=(20, 120, 200))
    paris = make_test_image(src / "paris.jpg", color=(200, 80, 60), pattern="checker")

    # Tag synthetic test copies with GPS coordinates
    subprocess.run(
        [
            str(exiftool),
            "-overwrite_original",
            "-GPSLatitude=18.5204",
            "-GPSLatitudeRef=N",
            "-GPSLongitude=73.8567",
            "-GPSLongitudeRef=E",
            str(pune),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            str(exiftool),
            "-overwrite_original",
            "-GPSLatitude=48.8566",
            "-GPSLatitudeRef=N",
            "-GPSLongitude=2.3522",
            "-GPSLongitudeRef=E",
            str(paris),
        ],
        check=True,
        capture_output=True,
    )

    db = DatabaseManager(tmp_path / "geo.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        run_metadata_extraction(db, plugin)

        with db.read_connection() as conn:
            ver = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
        assert ver >= 3

        pune_rows = db.query_catalog(search="Pune")
        assert len(pune_rows) == 1
        assert pune_rows[0]["location_city"] == "Pune"
        assert pune_rows[0]["location_state"] == "Maharashtra"
        assert pune_rows[0]["location_country"] == "India"
        assert pune_rows[0]["location_country_code"] == "IN"
        assert pune_rows[0]["location_source"] == "exiftool_geo"

        paris_rows = db.query_catalog(search="France")
        assert len(paris_rows) == 1
        assert "Paris" in (paris_rows[0]["location_city"] or "")
        assert paris_rows[0]["location_country_code"] == "FR"

        stats = db.get_dashboard_stats()
        assert stats["geolocated_count"] == 2
    finally:
        plugin.close()
        db.close_all()


def test_iptc_xmp_location_fallback_priority() -> None:
    place, city, district, state, country, cc, source = _parse_location(
        {
            "IPTC:Sub-location": "Shaniwar Wada",
            "IPTC:City": "Pune",
            "ExifTool:GeolocationCity": "Pune",
            "ExifTool:GeolocationSubregion": "Pune Division",
            "ExifTool:GeolocationRegion": "Maharashtra",
            "ExifTool:GeolocationCountry": "India",
            "ExifTool:GeolocationCountryCode": "in",
        }
    )
    assert (place, city, district, state, country, cc, source) == (
        "Shaniwar Wada",
        "Pune",
        "Pune Division",
        "Maharashtra",
        "India",
        "IN",
        "iptc_xmp",
    )
