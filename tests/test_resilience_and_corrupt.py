"""Resilience tests: corrupt media, 0-byte MP4, PermissionError, broken symlinks, subprocess timeouts, cloud stubs."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.database import DatabaseManager
from src.core.plugin_base import FileRecord
from src.core.scanner import MediaScanner
from src.plugins.media.metadata import ExifToolClient, FfprobeClient, MediaMetadataExtractor
from src.plugins.media.plugin import MediaDomainPlugin
from tests.conftest import make_test_image


def test_corrupt_jpeg_and_zero_byte_mp4(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    corrupt = src / "broken.jpg"
    corrupt.write_bytes(b"\xff\xd8\xff\xe0CORRUPT_TRUNCATED_BYTES" * 10)
    zero_mp4 = src / "empty.mp4"
    zero_mp4.write_bytes(b"")
    good = make_test_image(src / "ok.jpg", exif_dt="2024:02:03 04:05:06")

    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        res = MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        assert res.status == "completed"
        assert res.junk_files == 1  # empty.mp4 marked junk

        # Corrupt JPEG extracts gracefully without raising
        rec = FileRecord(1, 1, str(corrupt), "broken.jpg", "broken.jpg", ".jpg", "jpg", "photo", corrupt.stat().st_size, 0, 0, 0)
        extractor = MediaMetadataExtractor()
        meta = extractor.extract(rec)
        extractor.close()
        assert meta.width is None
        assert good.is_file()
    finally:
        plugin.close()
        db.close_all()


def test_permission_error_and_cloud_placeholder_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src"
    src.mkdir()
    locked = src / "locked.jpg"
    locked.write_bytes(b"x" * 300)
    cloud = src / "onedrive_stub.jpg"
    cloud.write_bytes(b"y" * 300)
    normal = src / "local.jpg"
    normal.write_bytes(b"z" * 300)

    real_scandir = os.scandir

    class _FakeEntry:
        def __init__(self, real_entry):
            self._e = real_entry
            self.name = real_entry.name
            self.path = real_entry.path

        def stat(self, follow_symlinks: bool = False):
            if self.name == "locked.jpg":
                raise PermissionError("Access is denied")
            if self.name == "onedrive_stub.jpg":
                return SimpleNamespace(
                    st_mode=0o100644,
                    st_size=300,
                    st_mtime_ns=1_700_000_000_000_000_000,
                    st_ctime_ns=1_700_000_000_000_000_000,
                    st_atime_ns=1_700_000_000_000_000_000,
                    st_file_attributes=0x00400000,  # FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
                )
            return self._e.stat(follow_symlinks=follow_symlinks)

    class _FakeCtx:
        def __init__(self, path):
            self._ctx = real_scandir(path)

        def __enter__(self):
            return [_FakeEntry(e) for e in self._ctx.__enter__()]

        def __exit__(self, *args):
            return self._ctx.__exit__(*args)

    monkeypatch.setattr(os, "scandir", _FakeCtx)

    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        res = MediaScanner(db, plugin.classifier, plugin.plugin_id, skip_cloud_placeholders=True).scan_sources(
            db.list_source_folders()
        )
        assert res.status == "completed"
        assert res.errors == 1
        assert res.cloud_skipped == 1
        assert res.new_or_updated == 1

        err_types = {e["error_type"] for e in db.list_scan_errors()}
        assert "PermissionError" in err_types
        assert "cloud_placeholder" in err_types
    finally:
        plugin.close()
        db.close_all()


def test_broken_symlink_handled_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import stat

    src = tmp_path / "src"
    src.mkdir()
    make_test_image(src / "real.jpg")
    fake_link = src / "dangling.jpg"
    fake_link.write_bytes(b"placeholder")
    real_scandir = os.scandir

    class _SymEntry:
        def __init__(self, e):
            self._e = e
            self.name = e.name
            self.path = e.path

        def stat(self, follow_symlinks: bool = False):
            if self.name == "dangling.jpg":
                return SimpleNamespace(
                    st_mode=stat.S_IFLNK | 0o777,
                    st_size=0,
                    st_mtime_ns=0,
                    st_ctime_ns=0,
                    st_atime_ns=0,
                    st_file_attributes=0,
                )
            return self._e.stat(follow_symlinks=follow_symlinks)

    class _SymCtx:
        def __init__(self, path):
            self._ctx = real_scandir(path)

        def __enter__(self):
            return [_SymEntry(e) for e in self._ctx.__enter__()]

        def __exit__(self, *args):
            return self._ctx.__exit__(*args)

    real_exists = os.path.exists
    monkeypatch.setattr(os, "scandir", _SymCtx)
    monkeypatch.setattr(os.path, "exists", lambda p: False if "dangling.jpg" in str(p) else real_exists(p))

    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        res = MediaScanner(db, plugin.classifier, plugin.plugin_id).scan_sources(db.list_source_folders())
        assert res.status == "completed"
        assert res.new_or_updated == 1
        assert any(e["error_type"] == "broken_symlink" for e in db.list_scan_errors())
    finally:
        plugin.close()
        db.close_all()


def test_ffprobe_and_exiftool_timeout_recovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # ffprobe timeout returns {} cleanly
    def _timeout_run(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="ffprobe", timeout=20)

    monkeypatch.setattr(subprocess, "run", _timeout_run)
    ffp = FfprobeClient(tmp_path / "ffprobe.exe", timeout_sec=0.1)
    assert ffp.probe(tmp_path / "vid.mp4") == {}

    # ExifTool persistent pipe timeout triggers close & restart cleanly
    import queue as q_mod

    client = ExifToolClient(tmp_path / "exiftool.exe", timeout_sec=0.05)
    attempts = {"n": 0}

    class _DummyStdin:
        def write(self, _s: str) -> int:
            return len(_s)

        def flush(self) -> None:
            return None

    class _DummyProc:
        def __init__(self) -> None:
            self.stdin = _DummyStdin()
            self.stdout = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            return None

    def _fake_start() -> _DummyProc:
        attempts["n"] += 1
        proc = _DummyProc()
        client._proc = proc  # type: ignore[assignment]
        q: q_mod.Queue[str | None] = q_mod.Queue()
        if attempts["n"] >= 2:
            q.put('[{"SourceFile":"a.jpg"}]\n')
            q.put("{ready}\n")
        client._stdout_queue = q
        return proc

    monkeypatch.setattr(client, "_ensure_started", _fake_start)
    out = client.execute(["-json", "a.jpg"])
    assert '"SourceFile"' in out
    assert attempts["n"] == 2  # first timed out, second restarted & succeeded!
    client.close()


def test_scan_checkpoint_resume_after_interrupt(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    for i in range(6):
        make_test_image(src / f"img_{i}.jpg", color=(i * 30, 100, 150))

    db = DatabaseManager(tmp_path / "vault.db")
    plugin = MediaDomainPlugin()
    try:
        db.add_source_folder(str(src))
        s1 = MediaScanner(db, plugin.classifier, plugin.plugin_id, batch_size=2).scan_sources(
            db.list_source_folders(), resume=True
        )
        assert s1.new_or_updated == 6
        # Add 1 new photo and re-scan -> 6 skipped unchanged, 1 newly indexed!
        make_test_image(src / "img_new.jpg", color=(10, 200, 10))
        s2 = MediaScanner(db, plugin.classifier, plugin.plugin_id, batch_size=2).scan_sources(
            db.list_source_folders(), resume=True
        )
        assert s2.skipped_unchanged == 6
        assert s2.new_or_updated == 1
    finally:
        plugin.close()
        db.close_all()
