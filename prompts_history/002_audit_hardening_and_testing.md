# Prompt 002 — Code Audit, Edge-Case Hardening, Comprehensive Testing & Build Verification

- **Sequence:** `002`
- **Date:** 2026-12-25
- **Related Milestones:** Hardening Pass, Extended Test Suite, PyInstaller `--onedir` Verification

## Verbatim Prompt

```markdown
# Iteration 002: Code Audit, Edge-Case Hardening, Comprehensive Testing & Build Verification

First, save this prompt verbatim as `prompts_history/002_audit_hardening_and_testing.md`.

Now perform a thorough engineering audit of the current MediaVault codebase, fix every real bug or edge-case gap you find, dramatically expand the automated test suite, and verify an actual Windows PyInstaller build.

---

## 1. Deep Code Audit & Hardening Fixes

Inspect all modules under `src/core/`, `src/plugins/media/`, and `src/ui/` and fix any issues in the following areas:

### A. Export Safety, XMP & Timestamp Ordering
1. **Verify Order of Operations in `exporter.py`:**
   - Exact sequence MUST be: `(1) copy to .mvtmp -> (2) verify BLAKE3 against source -> (3) atomic rename to final destination -> (4) write XMP PreservedFileName (embedded or sidecar) -> (5) restore Win32 CreationTime, LastWriteTime, LastAccessTime on destination (and sidecar if created)`.
   - If embedded XMP modifies the exported file's bytes, log both `verified_copy_hash_match=1` (pre-XMP) and `post_xmp_hash` so hash verification never falsely fails.
2. **Pre-Flight Checks & Cleanup:**
   - Before starting a real export, check free disk space on the destination drive against total bytes of unique files to export (plus a safety margin) and warn/block if insufficient.
   - Clean up any stale `.mvtmp` files on cancellation or crash recovery.
3. **Windows Path & Filename Edge Cases (`paths.py`, `strategies.py`):**
   - Guard against Windows reserved basenames (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`), trailing dots/spaces in folder or filenames, control characters, and `> 240` char paths.
   - Verify filename rule strictly matches: `[screen_]{Device}_{YYYY-MM-DD_HHMMSS}_{OriginalStem}.{ext}` with `screen_` ALWAYS first for screenshots, no duplicate device/date tokens when already present, and clean fallback to original filename if length exceeds `max_filename_length`.

### B. Resilient Scanning, Subprocess Timeouts & Corrupt Media
1. **Subprocess Timeouts:** Every `ffprobe`, `ffmpeg`, and `exiftool` call MUST enforce a timeout (e.g., 15–30s per file) and automatically restart the persistent ExifTool process if it crashes or hangs.
2. **Corrupt / Locked / Cloud Placeholder Files:**
   - Handle `PermissionError`, `OSError`, truncated images, unreadable videos, and broken symlinks gracefully: log them in DB/logs with clear error reasons and continue scanning without crashing.
   - Detect Windows cloud-only placeholder files (e.g., OneDrive `FILE_ATTRIBUTE_OFFLINE` / `FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS`) and offer a setting (default: skip + warn) so scanning does not silently trigger gigabytes of cloud downloads.
3. **Deterministic Primary Selection in Deduplication:**
   - When multiple exact duplicates exist across source folders, deterministically choose `is_primary=1` by scoring: (1) richer EXIF metadata, (2) non-social-app folder path, (3) recognizable device folder name, (4) earliest filesystem timestamp, (5) shortest clean path.
   - Confirm same-name + same-date files with DIFFERENT binary content are NEVER deduplicated — both stay unique and get `_01` collision suffixes on export.

### C. UI Stability, Scale & Override Propagation
1. **Large Library Performance (`models.py`, `catalog_view.py`):**
   - Ensure `CatalogTableModel` does NOT load `all_metadata_json` blobs for all rows into memory at startup. Load lightweight columns paginated/on-demand, and fetch full metadata JSON only when a single row is selected in the inspector pane.
2. **Manual Overrides Must Recalculate Plan:**
   - Verify that editing `is_screenshot`, `device_name`, `is_junk`, or `captured_at` in the Library Catalog UI immediately updates SQLite AND recalculates `export_bucket` and `planned_export_path` so Dry-Run Preview reflects user edits.
3. **Clean Worker Cancellation & Window Close:**
   - Override `MainWindow.closeEvent` to cleanly signal pause/cancel to active workers, wait safely with a timeout, close the persistent ExifTool process, and close SQLite connections cleanly so Qt never crashes with `QThread: Destroyed while thread is still running`.
4. **Thumbnail Loader Memory Cap:**
   - Cap in-memory QPixmap/thumbnail cache size (LRU cache) so browsing thousands of photos does not leak RAM.

### D. Gemini AI Enricher Hardening (`ai_enricher.py`)
1. Enforce exponential backoff with jitter on HTTP 429 / 503 / transient network errors.
2. Isolate per-item failures (malformed JSON, safety-blocked responses, corrupt video keyframe extraction) so one bad file never aborts the batch; record `error_message` cleanly.
3. Add a configurable batch cap / cost estimate readout in `ai_view.py` before starting, plus a "Test API Key" button that validates connectivity without processing media.
4. Ensure API keys are NEVER written to logs, crash dumps, or config JSON.

---

## 2. Comprehensive Automated Test Suite Expansion

Expand `tests/` into well-organized modules covering EVERY feature and edge case (target 60+ focused, meaningful assertions across unit, integration, concurrency, and UI tests):

1. `tests/test_paths_and_naming.py` — Illegal chars, Unicode/emoji names, Windows reserved names (`CON`, `NUL`), trailing spaces/dots, >260 char paths, `screen_` prefix priority, duplicate token avoidance, max-length fallback, `_01`/`_02` collision numbering.
2. `tests/test_dedup_and_pairing.py` — 2-stage BLAKE3 dedup across nested folders, deterministic primary selection, same-name/same-date DIFFERENT-bytes preservation, RAW+JPG pairing, Live Photo `.HEIC`+`.MOV` pairing, pHash near-duplicate clustering (compressed/resized copies vs. distinct images).
3. `tests/test_classifiers_and_dates.py` — Multi-signal screenshot scorer (clear screenshot, clear camera photo, ambiguous 0.35–0.75 band, iOS PNG with/without EXIF, WhatsApp PNGs), device detection (EXIF normalization, no doubled Make, folder fallback, app patterns), junk filter (hidden/cache/temp/zero-byte/tiny thumbnails), date resolution hierarchy (EXIF > filename regex > FS min timestamp > invalid 1970 epoch -> `Unsorted_NoDate`).
4. `tests/test_exporter_integrity.py` — Full order verification (copy -> hash check -> rename -> XMP write -> Win32 `SetFileTime` Creation+Modified+Accessed assertion), XMP `PreservedFileName` read-back check, sidecar fallback vs. embedded mode, read-only source byte-for-byte + mtime invariance, overlap guard (dest inside source AND source inside dest), insufficient disk space mock check, mid-export cancellation leaving zero `.mvtmp` files and cleanly resumable state.
5. `tests/test_resilience_and_corrupt.py` — Corrupt JPEG, 0-byte MP4, locked/unreadable file (`PermissionError`), broken symlink, subprocess timeout recovery for `ffprobe`/`exiftool`, interrupted scan checkpoint resume, cloud-placeholder attribute skipping.
6. `tests/test_ai_enricher.py` — Mocked Gemini structured JSON parsing, DB-only guarantee (files untouched), `blake3_hash` cache hit skipping redundant API calls, HTTP 429 retry backoff, malformed JSON/blocked response isolation, video keyframe extraction fallback, secret redaction in logs.
7. `tests/test_ui_interactions.py` — Offscreen PySide6 tests verifying: all 8 views render in light & dark themes, adding/removing source folders, filtering/searching Catalog with 2,000 synthetic DB rows (verifying fast pagination & low memory), toggling manual overrides updates `planned_export_path`, safe `closeEvent` shutdown while workers exist.
8. Keep the AST core-boundary test proving `src/core/` has zero imports from `src/plugins/` or `src/ui/`.

---

## 3. Real Windows Executable Build & Smoke Test

1. Add a lightweight `--self-test` CLI flag in `src/main.py` that initializes config, SQLite migrations, core imports (`PySide6`, `blake3`, `pillow_heif`, `keyring`, `google.genai`, `piexif`), checks `bin/` + `PATH` tool discovery (`exiftool`, `ffprobe`, `ffmpeg`), verifies QSS theme loading, prints a JSON diagnostic summary, and exits with code 0 (without blocking on the GUI event loop).
2. Fix any hidden imports or data-file bundling gaps in `mediavault.spec` (check `pillow_heif`, `blake3`, `keyring.backends.Windows`, `google.genai`, QSS/assets, `bin/`).
3. Actually execute `build.bat` (or PyInstaller directly) to build `dist\MediaVault\MediaVault.exe`.
4. Run `dist\MediaVault\MediaVault.exe --self-test` and confirm it exits cleanly with code 0 outside the Python interpreter.

---

## 4. Reporting & Governance Updates

After completing all fixes and verifications:
- Update `docs/PLAN.md` and `docs/DECISIONS.md` with any newly discovered architectural fixes.
- Report: (a) every bug found and fixed during the audit, (b) full `pytest -v` and `ruff` results, (c) `MediaVault.exe --self-test` output, and (d) any remaining manual steps (like dropping `exiftool.exe` into `bin/`).
```
