"""Unit tests for the domain-agnostic MediaVault core engine."""

from __future__ import annotations

import ast
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.core.config import AppConfig, SecretStore, load_config, save_config
from src.core.database import DatabaseManager
from src.core.hasher import TwoStageHasher, compute_blake3_file
from src.core.logging_config import mask_secrets
from src.core.paths import (
    is_subpath,
    sanitize_windows_name,
    to_display_path,
    to_extended_path,
    truncate_filename_to_budget,
)
from src.core.plugin_base import ClassificationResult, FileClassifier
from src.core.scanner import MediaScanner
from src.core.timestamps import (
    apply_file_timestamps,
    datetime_to_unix_ns,
    read_file_timestamps,
    unix_ns_to_filetime,
)
from tests.conftest import snapshot_tree


class _DummyClassifier(FileClassifier):
    def classify(self, path: Path, file_size: int, *, is_hidden: bool = False, is_system: bool = False) -> ClassificationResult:
        if path.name.lower() == "thumbs.db" or file_size == 0:
            return ClassificationResult(False, "junk", "junk", is_junk=True, junk_reason="dummy_junk")
        if path.suffix.lower() in {".jpg", ".bin"}:
            return ClassificationResult(True, path.suffix.lstrip("."), "photo")
        return ClassificationResult(False, "other", "unsupported")


def test_core_has_no_plugin_or_ui_imports() -> None:
    """Enforce architectural boundary: src/core must not import plugins or ui."""
    core_dir = Path("src/core")
    for py_file in core_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("src.plugins", "src.ui", "PySide6")), py_file
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("src.plugins", "src.ui", "PySide6")), py_file


def test_windows_path_helpers() -> None:
    assert sanitize_windows_name('bad<>:"/\\|?*name. ') == "bad_name"
    assert sanitize_windows_name("CON.jpg") == "CON_.jpg"
    assert sanitize_windows_name("nul") == "nul_"
    assert to_display_path(r"\\?\C:\Photos\a.jpg") == r"C:\Photos\a.jpg"
    assert to_display_path(r"\\?\UNC\server\share\a.jpg") == r"\\server\share\a.jpg"
    assert is_subpath(r"C:\Photos\2024\img.jpg", r"C:\Photos")
    assert not is_subpath(r"C:\Photos2\img.jpg", r"C:\Photos")

    deep_dir = Path("C:/" + "a" * 225)
    truncated, was_trunc = truncate_filename_to_budget(deep_dir, "very_long_filename_here_1234567890.jpg", 255)
    assert was_trunc is True
    assert truncated.endswith(".jpg")
    assert len(to_display_path(deep_dir / truncated)) <= 255

    if os.name == "nt":
        long_p = r"C:\root" + (r"\folder_name_12345" * 16) + r"\photo.jpg"
        assert to_extended_path(long_p).startswith("\\\\?\\")


def test_config_roundtrip_and_secret_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AppConfig(data_dir=str(tmp_path), worker_threads=99, phash_threshold=4, theme="dark")
    cfg = AppConfig.from_dict(cfg.to_dict())
    assert cfg.worker_threads == 32  # clamped
    save_config(cfg)

    loaded = load_config(tmp_path)
    assert loaded.theme == "dark"
    assert loaded.phash_threshold == 4
    assert "gemini_api_key" not in loaded.config_path.read_text(encoding="utf-8").lower()

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestEnvKey1234567890abcdef")
    secrets = SecretStore(service="MediaVaultTestNonexistent")
    monkeypatch.setattr(secrets, "keyring_available", lambda: False)
    key, src = secrets.get_gemini_api_key()
    assert key == "AIzaTestEnvKey1234567890abcdef"
    assert src == "env"
    assert secrets.set_gemini_api_key("AIzaSessionKey9876543210") == "session"
    assert secrets.get_gemini_api_key() == ("AIzaSessionKey9876543210", "session")
    secrets.delete_gemini_api_key()
    assert mask_secrets("error with AIzaSyDummySecretValue1234567890 and api_key=abc123") == (
        "error with [REDACTED_API_KEY] and api_key=[REDACTED]"
    )


def test_database_wal_and_scanner_checkpoint(tmp_path: Path) -> None:
    src = tmp_path / "source"
    src.mkdir()
    (src / "a.jpg").write_bytes(b"photo-bytes-1" * 20)
    (src / "Thumbs.db").write_bytes(b"thumb")
    (src / "empty.jpg").write_bytes(b"")
    (src / "notes.txt").write_text("ignore unsupported", encoding="utf-8")
    ignored_dir = src / "$RECYCLE.BIN"
    ignored_dir.mkdir()
    (ignored_dir / "old.jpg").write_bytes(b"x" * 300)

    before = snapshot_tree(src)
    db = DatabaseManager(tmp_path / "vault.db")
    try:
        with db.read_connection() as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        fid = db.add_source_folder(str(src))
        assert fid > 0
        scanner = MediaScanner(db, _DummyClassifier(), "dummy", ignore_patterns=["$RECYCLE.BIN"])

        res1 = scanner.scan_sources(db.list_source_folders(enabled_only=True), resume=True)
        assert res1.status == "completed"
        assert res1.new_or_updated == 3  # a.jpg + Thumbs.db + empty.jpg
        assert res1.junk_files == 2
        assert res1.unsupported_files == 1

        # Second scan with resume skips unchanged files.
        res2 = scanner.scan_sources(db.list_source_folders(enabled_only=True), resume=True)
        assert res2.skipped_unchanged == 3
        assert res2.new_or_updated == 0

        # Cancel token exits promptly.
        cancel = threading.Event()
        cancel.set()
        res3 = scanner.scan_sources(db.list_source_folders(enabled_only=True), resume=False, cancel_event=cancel)
        assert res3.status == "cancelled"

        assert snapshot_tree(src) == before
    finally:
        db.close_all()


def test_two_stage_blake3_hasher_large_files(tmp_path: Path) -> None:
    """Verify same-size different-middle files are separated and exact duplicates grouped."""
    src = tmp_path / "src"
    src.mkdir()
    head = b"H" * (70 * 1024)
    tail = b"T" * (70 * 1024)
    payload_a = head + (b"A" * 10_000) + tail
    payload_b = head + (b"B" * 10_000) + tail

    (src / "unique.bin").write_bytes(b"U" * 500)
    (src / "dup1.bin").write_bytes(payload_a)
    (src / "dup2.bin").write_bytes(payload_a)
    (src / "same_ends_diff_mid.bin").write_bytes(payload_b)

    db = DatabaseManager(tmp_path / "vault.db")
    try:
        db.add_source_folder(str(src))
        MediaScanner(db, _DummyClassifier(), "dummy").scan_sources(db.list_source_folders())
        summary = TwoStageHasher(db).run(hash_unique_files=False)

        assert summary.status == "completed"
        assert summary.unique_size_files == 1
        assert summary.duplicate_groups == 1
        assert summary.duplicate_files == 1
        assert summary.reclaimable_bytes == len(payload_a)

        # Unique-size file should NOT have needed a full hash.
        rows = db.query_catalog()
        unique_row = next(r for r in rows if r["file_name"] == "unique.bin")
        assert unique_row["blake3_hash"] is None
        assert compute_blake3_file(src / "dup1.bin") == compute_blake3_file(src / "dup2.bin")
    finally:
        db.close_all()


def test_win32_timestamps_preservation(tmp_path: Path) -> None:
    target = tmp_path / "stamp.bin"
    target.write_bytes(b"hello timestamp")

    dt_create = datetime(2020, 5, 10, 8, 30, 0, tzinfo=UTC)
    dt_mod = datetime(2021, 7, 15, 14, 45, 0, tzinfo=UTC)
    ns_create = datetime_to_unix_ns(dt_create)
    ns_mod = datetime_to_unix_ns(dt_mod)

    ft = unix_ns_to_filetime(ns_create)
    assert ft.dwHighDateTime > 0

    ok = apply_file_timestamps(target, ns_create, ns_mod, ns_mod)
    assert ok is True
    time.sleep(0.02)
    got_c, got_m, _got_a = read_file_timestamps(target)
    assert abs(got_m - ns_mod) < 2_000_000_000
    if os.name == "nt":
        assert abs(got_c - ns_create) < 2_000_000_000
