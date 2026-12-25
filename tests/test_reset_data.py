"""Tests for all 3 Data Management & Reset modes in SQLite."""

from __future__ import annotations

from pathlib import Path

from src.core.config import SecretStore
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.hasher import TwoStageHasher
from src.core.plugin_base import EnrichmentResult
from src.core.scanner import MediaScanner
from src.plugins.media.pipeline import run_metadata_extraction
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image


def _populate(tmp_path: Path) -> tuple[DatabaseManager, MediaDomainPlugin, Path, Path]:
    src = tmp_path / "src"
    dest = tmp_path / "out"
    make_test_image(src / "a.jpg", exif_dt="2024:05:06 07:08:09")
    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    db.add_source_folder(str(src))
    MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
    TwoStageHasher(db).run(hash_unique_files=True)
    run_metadata_extraction(db, plugin)
    h = db.fetch_non_junk_files()[0].blake3_hash or "hash1"
    db.upsert_enrichment(EnrichmentResult(blake3_hash=h, model_name="gemini-2.5-flash", caption="Test cap"))
    exp = SafeExporter(db, plugin)
    plan = exp.build_export_plan(dest, strategy_name="hybrid_bucket", naming_template="{screen}{device}_{date}_{orig}")
    exp.execute_export(plan, dest, strategy_name="hybrid_bucket", naming_template="{screen}{device}_{date}_{orig}", dry_run=True)
    return db, plugin, src, dest


def test_clear_export_plans_preserves_catalog_and_ai(tmp_path: Path) -> None:
    db, plugin, _src, _dest = _populate(tmp_path)
    try:
        assert len(db.list_export_runs()) == 1
        db.clear_export_plans()
        assert db.list_export_runs() == []
        assert len(db.fetch_non_junk_files()) == 1
        assert len(db.get_enrichment_map()) == 1
        assert db.get_file_detail(db.fetch_non_junk_files()[0].id or 0)["planned_export_path"] == ""  # type: ignore[index]
    finally:
        plugin.close()
        db.close_all()


def test_clear_catalog_with_and_without_ai_cache(tmp_path: Path) -> None:
    db, plugin, _src, _dest = _populate(tmp_path)
    try:
        db.clear_catalog(keep_ai_cache=True)
        assert db.fetch_non_junk_files() == []
        assert len(db.list_source_folders()) == 1  # sources kept!
        assert len(db.get_enrichment_map()) == 1  # AI cache preserved!

        # Clean re-scan works immediately
        res = MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        assert res.new_or_updated == 1

        db.clear_catalog(keep_ai_cache=False)
        assert db.fetch_non_junk_files() == []
        assert db.get_enrichment_map() == {}
    finally:
        plugin.close()
        db.close_all()


def test_factory_reset_and_optional_keyring_preserve(tmp_path: Path, monkeypatch) -> None:
    db, plugin, _src, _dest = _populate(tmp_path)
    secrets = SecretStore(service="MediaVaultResetTest")
    monkeypatch.setattr(secrets, "keyring_available", lambda: False)
    secrets.set_gemini_api_key("AIzaKeepMe1234567890")
    try:
        db.factory_reset()
        assert db.list_source_folders() == []
        assert db.fetch_non_junk_files() == []
        assert db.get_enrichment_map() == {}
        assert db.list_export_runs() == []
        # API key stays preserved when requested
        assert secrets.get_gemini_api_key()[0] == "AIzaKeepMe1234567890"
    finally:
        plugin.close()
        db.close_all()
