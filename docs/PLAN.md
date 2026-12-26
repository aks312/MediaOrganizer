# MediaVault Implementation Plan

This document tracks the phased implementation roadmap for **MediaVault** — a modular, local Windows desktop application for scanning, deduplicating, cataloging, enriching, and organizing photo and video collections.

## Status Summary

| Phase | Milestone | Status | Notes |
| --- | --- | --- | --- |
| 0 | Governance, Planning & Prompt History | Completed | Core docs, ADRs, safety constraints, and prompt log created before code |
| 1 | Project Scaffold & Dependencies | Completed | `pyproject.toml`, `requirements*.txt`, `.gitignore`, `bin/README.md`, packages verified on Python 3.13 |
| 2 | Domain-Agnostic Core Engine (`src/core/`) | Completed | WAL DB, resumable scanner, 2-stage BLAKE3 hasher, safe atomic exporter, Win32 SetFileTime, keyring config, plugin ABCs |
| 3 | Media Domain Plugin (`src/plugins/media/`) | Completed | Formats/Live Photos, junk filter, persistent ExifTool + ffprobe + Pillow fallback, date/device/screenshot, pHash, strategies, optional Gemini enricher |
| 4 | PySide6 Desktop GUI (`src/ui/`) | Completed | Light/Dark theme, 8 sidebar views, `QThreadPool` workers, pause/cancel, preview inspector, live logs |
| 5 | Test Suite & Verification (`tests/`) | Completed | 115/115 pytest tests passing (incl. 5-layer device engine & app blocklist, `device_aliases` merge + FTS5 + persistence, metadata-only AI device resolver, `bucket_device_year_month` + `group_by_platform`, safe in-place destination rearranger w/ sidecar move/swap/collision/Win32 timestamps, permanent dedup after archiving & deleting Source A, v4/v5/v6→v7 non-destructive migrations, and Devices tab async UI); `ruff check src tests` clean |
| 6 | Windows Packaging & Deployment | Verified (`MediaVault.exe`, v7) | Clean `build.bat` run built `dist\MediaVault\MediaVault.exe` + `release\MediaVault-portable-win64.zip` (`1,505 files, 192.5 MiB`); `--self-test` exits 0 with `schema_version: 7`, `fts5_ok: true`, `status: "ok"`, `icon_ok: true`, `send2trash: true`, and bundled `exiftool.exe`, `ffprobe.exe`, `ffmpeg.exe` |

---

## Phase 0: Governance, Planning & Prompt History

**Deliverables:**
- `docs/PLAN.md` (this file)
- `docs/ARCHITECTURE.md`
- `docs/RULES.md`
- `docs/CONSTRAINTS.md`
- `docs/DECISIONS.md`
- `prompts_history/001_initial_specification.md` & `prompts_history/README.md`
- `README.md`

**Acceptance Criteria:**
- All 7 governance files exist in the project root before any `src/` code is created.
- `prompts_history/001_initial_specification.md` preserves the initial specification verbatim.
- Safety invariants and modular boundaries are documented and unambiguous.

**Verification:**
- Inspect directory listing and confirm all docs exist prior to writing application code.

---

## Phase 1: Project Scaffold & Dependencies

**Deliverables:**
- `pyproject.toml` with project metadata, dependencies, optional extras, `ruff` & `pytest` configuration.
- `requirements.txt` and `requirements-dev.txt`.
- `.gitignore` covering `.venv/`, `dist/`, `build/`, `*.db*`, `logs/`, `__pycache__/`, `bin/*.exe` (with `bin/README.md` retained).
- `bin/README.md` explaining portable `exiftool.exe` and `ffprobe.exe` placement and auto-detection precedence.
- Package skeleton for `src/core`, `src/plugins/media`, `src/ui`, and `tests`.
- `src/core/logging_config.py` and `src/core/paths.py` (centralized path resolution, frozen PyInstaller support, Windows `\\?\` extended-length path helper).

**Acceptance Criteria:**
- All packages import cleanly under Python 3.12+ / 3.13.
- Runtime dependencies (`PySide6`, `blake3`, `Pillow`, `pillow-heif`, `ImageHash`, `piexif`, `keyring`, `google-genai`) are declared and verified.

**Verification:**
- Run `python -c "import PySide6, blake3, PIL, pillow_heif, imagehash, keyring"` (and `google.genai` when installed).

---

## Phase 2: Domain-Agnostic Core Engine (`src/core/`)

**Deliverables:**
- `plugin_base.py`: Abstract Base Classes (`FileClassifier`, `MetadataExtractor`, `NamingStrategy`, `FolderStrategy`, `DomainPlugin`) plus typed DTOs (`FileRecord`, `MetadataRecord`, `ClassificationResult`, `ExportPlanItem`).
- `database.py`: SQLite3 connection manager with `WAL` mode, busy timeout, foreign keys, schema migration runner, and thread-safe generic repository covering scan sessions, source folders, files, dedup groups, metadata, AI enrichment, export runs/logs, and settings.
- `scanner.py`: Recursive directory walker with configurable ignore rules, junk hook via plugin, symlink loop guard, Windows extended path handling, pause/cancel tokens, and resumable SQLite checkpoints.
- `hasher.py`: Two-stage deduplication engine (`file_size` grouping -> partial BLAKE3 hash [first 64 KiB + last 64 KiB] -> full streaming BLAKE3 hash) with cancellation and progress callbacks.
- `timestamps.py`: Windows Win32 `SetFileTime` implementation via `ctypes` (`kernel32.CreateFileW` / `SetFileTime`) preserving Creation, Last Modified, and Last Accessed times (with POSIX fallback for non-Windows test runners).
- `exporter.py`: Safe copy-only exporter supporting dry-run mode, deterministic collision resolution, post-copy BLAKE3 hash verification, XMP sidecar write hook (destination-only), Win32 timestamp application, resume-safe DB logging, and atomic `.mvtmp` staging-and-rename so partial files never appear as completed outputs.
- `config.py`: JSON-backed application settings + secure API key storage via Windows Credential Manager (`keyring`) with explicit fallback status if keyring is unavailable (never plaintext logging).

**Acceptance Criteria:**
- Zero imports from `src/plugins/` or `src/ui/` inside `src/core/`.
- Source files are never opened for writing, moved, renamed, or deleted.
- Resuming an interrupted scan skips already-checkpointed unchanged files.
- Duplicate detection correctly groups exact matches and avoids full-hashing unique-size files.
- Exported files match source BLAKE3 hashes and preserve Creation/Modified/Accessed timestamps on Windows.

**Verification:**
- Unit and integration tests in `tests/test_core_*.py`.

---

## Phase 3: Media Domain Plugin (`src/plugins/media/`)

**Deliverables:**
- `formats.py`: Comprehensive registry of photo, RAW, video, Live Photo/motion photo, and sidecar extensions (JPEG, PNG, GIF, BMP, TIFF, WebP, HEIC/HEIF, AVIF, JXL, DNG, CR2/CR3, NEF, ARW, ORF, RW2, RAF, PEF, SRW, MP4, MOV, M4V, MKV, AVI, MTS/M2TS, 3GP, WMV, WebM, etc.) plus Live Photo pairing helpers.
- `junk_filter.py`: Detector for temporary, thumbnail, cache, Windows/macOS system clutter (`Thumbs.db`, `desktop.ini`, `.DS_Store`, `._*`, `@eaDir`, `$RECYCLE.BIN`, `.thumbnails`, etc.), and zero-byte files with reason codes.
- `metadata.py`: Persistent `ExifTool` `-stay_open True -@ -` batch subprocess wrapper (with automatic fallback to `Pillow`/`pillow-heif`/`piexif` when `exiftool.exe` is not installed), deep video metadata extraction via `ffprobe` JSON output, and destination-only XMP sidecar/tag writer.
- `date_resolver.py`: Precedence-based true capture date resolver (`SubSecDateTimeOriginal` -> `DateTimeOriginal` -> `CreateDate` -> QuickTime/ffprobe `creation_time` -> XMP -> filename regex -> earliest trustworthy filesystem timestamp), rejecting bogus epoch/zero dates and flagging low-confidence dates.
- `device_detector.py`: Camera/phone make & model extractor using EXIF/QuickTime metadata + folder-path heuristics + canonical model normalizer (e.g., normalizing raw Apple/Samsung/Pixel/Canon/Sony identifiers).
- `screenshot_detector.py`: Multi-signal weighted screenshot classifier (filename patterns, folder names, exact screen aspect/resolution matches, PNG/lossless without camera EXIF, software/user-comment hints, color/UI heuristics) returning score, boolean classification, and itemized signal breakdown.
- `phash.py`: Perceptual hashing (`dHash` / `pHash` via `ImageHash` + `Pillow`/`pillow-heif`, plus optional `ffmpeg` keyframe extraction for videos) and Hamming-distance near-duplicate clustering using Union-Find.
- `strategies.py`: Configurable folder organization strategies (Date-based `YYYY/MM`, `YYYY/MM-Month`, Device-first, Category-separated, Flat-by-year, Screenshot/Video splits) and deterministic filename templates with Windows-safe sanitization and path-length budgeting.
- `ai_enricher.py`: Optional `google-genai` Gemini Vision/Video-keyframe enricher (default `gemini-2.5-flash`) with resized JPEG thumbnails, deduplicated single-call-per-content-hash caching, batched/rate-limited execution, structured JSON schema output (caption, tags, category, event, scene, quality hint), and strictly DB-only storage (no source mutation).

**Acceptance Criteria:**
- Works cleanly with `exiftool.exe` present OR absent (degraded gracefully with clear status badge and Pillow/piexif/ffprobe extraction).
- Live Photo pairs (e.g., `IMG_1234.HEIC` + `IMG_1234.MOV`) are identified and kept together under consistent naming.
- AI enricher never calls Gemini for duplicate content hashes already enriched and never crashes when no API key is configured.

**Verification:**
- Unit and integration tests in `tests/test_media_*.py` using synthetic images, mock ExifTool/ffprobe responses, and mocked Gemini client.

---

## Phase 4: PySide6 Desktop GUI (`src/ui/`)

**Deliverables:**
- `theme.py`: Clean modern Light & Dark QSS themes with cohesive spacing, color tokens, and typography (auto-detect OS preference or user toggle).
- `workers.py`: Reusable `QRunnable` / `QThreadPool` task runners with `QObject` signals (`progress`, `log`, `status`, `error`, `finished`, `result`), thread-safe `PauseController` (`threading.Event`), and cancellation tokens.
- `models.py`: Efficient Qt `QAbstractTableModel` implementations for large catalogs (files, duplicates, near-duplicates, export preview) with sorting/filtering via `QSortFilterProxyModel`.
- `widgets/`: Reusable components — KPI stat cards, thumbnail preview pane (with async loading + EXIF inspector), interactive source folder manager, live color-coded log console.
- `views/`: Sidebar-driven views:
  1. **Dashboard** — Tool health (`ExifTool`, `ffprobe`, `AI Key`), catalog KPIs, quick actions, recent runs.
  2. **Scan & Sources** — Multi-source folder picker (read-only indicator), ignore rules, resume toggle, scan progress/pause/cancel, junk summary.
  3. **Library Catalog** — Searchable/filterable media table, category/device/date-confidence filters, side-by-side detail & metadata inspector, thumbnail preview.
  4. **Duplicates** — Exact BLAKE3 duplicate groups + perceptual near-duplicate clusters with visual comparison and keeper selection override.
  5. **AI Enrich** — Optional Gemini configuration status, model selector, token/cost estimate before running, dry-check, run/pause/cancel, enriched tags/caption review.
  6. **Preview & Export** — Strategy & filename template builder, dry-run diff table (source -> target, collision alerts, MAX_PATH warnings), XMP sidecar toggle, timestamp preservation toggle, verified copy execution.
  7. **Logs & History** — Live filterable session log viewer, export audit history, DB maintenance / CSV report export.
  8. **Settings** — Theme, DB path, hashing/pHash thresholds, worker threads, tool binary overrides, secure Gemini API key management (`keyring`).
- `main_window.py` & `src/main.py`: Single-window sidebar layout, clean shutdown (joins active workers cleanly and terminates persistent `ExifTool` process), crash-safe exception hook.

**Acceptance Criteria:**
- Zero heavy I/O, hashing, metadata extraction, AI requests, or file copying execute on the Qt GUI thread.
- Pause, resume, and cancel respond promptly without leaving orphaned subprocesses or corrupt DB transactions.
- Offscreen Qt smoke test instantiates all views cleanly without exceptions.

**Verification:**
- `QT_QPA_PLATFORM=offscreen` GUI smoke test in `tests/test_ui_smoke.py` plus manual launch verification when display is available.

---

## Phase 5: Test Suite & Verification

**Deliverables:**
- `tests/conftest.py` with temporary fixture factories (synthetic JPEG/PNG/EXIF images, exact duplicates, visually similar resized images, screenshots, junk files, deep paths).
- Unit tests for every core module and media plugin module.
- End-to-end pipeline integration test: Scan -> Dedup -> Metadata -> Date/Device/Screenshot -> Preview -> Dry-run -> Real Verified Export -> Verify source folders untouched byte-for-byte + verify Win32 timestamps + verify BLAKE3 integrity + verify idempotent re-run.
- Static lint/type check via `ruff` (and syntax check via `py_compile`).

**Acceptance Criteria:**
- All pytest tests pass with zero failures.
- Source folder integrity snapshot (file list, sizes, hashes, mtimes) is identical before and after full pipeline export.

**Verification:**
- `python -m pytest -v` and `ruff check src tests` (when installed).

---

## Phase 6: Windows Packaging & Deployment

**Deliverables:**
- `mediavault.spec` — PyInstaller `--onedir` spec bundling Python app, PySide6 plugins, `pillow-heif`, `blake3`, `imagehash`, and `bin/` binaries (if present).
- `build.bat` — Automated Windows build script checking venv/dependencies, running pytest sanity check, invoking PyInstaller `--onedir`, staging portable `exiftool.exe`/`ffprobe.exe` from `bin/` when present, and creating a portable ZIP archive in `release/`.
- `installer.iss` — Inno Setup 6 script producing a per-user/admin Windows installer with Start Menu shortcut, optional Desktop shortcut, clean uninstaller, and preserving user catalog data outside install directory.

**Acceptance Criteria:**
- Scripts reference correct relative paths, include clear prerequisite checks and error messages, and require zero Python installation on the target Windows machine once built.

**Verification:**
- Review `mediavault.spec`, `build.bat`, and `installer.iss`; run PyInstaller build check on this machine if prerequisites permit (document clearly if `exiftool.exe` or Inno Setup `ISCC.exe` need to be installed by the user).

---

## Completed Iterations Status
- **Iterations 001–008:** Complete through SQLite schema v7 (5-layer device engine + `Devices` tab, 13 folder presets + platform grouping, atomic in-place destination rearranger, permanent dedup memory).
- **Iteration 009 (Schema v8 — Complete):** Deep video QuickTime/ffprobe device parsing, `Downloaded_Videos/` routing, fallback ancestor + folder/subtree consensus inference, Lightroom/Photoshop `.dng` preset & editing-asset junk detection, unified `Sync & Rearrange Destination` (atomic move/rename + Recycle Bin newly-marked junk), per-source custom destinations with independent BLAKE3 dedup, `Export target` + `Destination` filters, and `Devices`/`Export` UI polish.
- **Iteration 010 (Zero Schema Changes — Complete):** Isolated instances via `--data-dir`, `--name`, and automatic `portable.flag` mode (`<app_dir>/data/`), sidebar profile badge & window title indicator, shared Credential Manager keyring, and `--self-test` instance fields.
- **Iteration 010b (Zero Schema Changes — Active Verification):** Safe in-app Profile Switcher (`src/core/profiles.py` `ProfileManager`, `AppSessionController` crash-proof `MainWindow` swap, sidebar `Active Library` selector + accent border for non-default profiles, themed `ManageProfilesDialog`, Settings `Active Profile` + `Manage Profiles...`, `--profile` CLI flag, and Recycle-Bin-safe deletion blocking `default`/active).
