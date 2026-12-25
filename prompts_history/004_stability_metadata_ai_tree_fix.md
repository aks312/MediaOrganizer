# Prompt 004 — Crash & Cancellation Fixes, Flat Tree Bug Fix, Metadata-Only AI + Export XMP, and UI Polish

- **Sequence:** `004`
- **Date:** 2026-12-25
- **Related Milestones:** Stability Hardening, Instant Subprocess Cancellation, Flat Tree Fix, Metadata-Only Batched AI, Schema v4, Device Codenames

## Verbatim Prompt

```markdown
# Iteration 004: Crash & Cancellation Fixes, Flat Tree Bug Fix, Metadata-Only AI + Export XMP, and UI Polish

First, save this prompt verbatim as `prompts_history/004_stability_metadata_ai_tree_fix.md` and update `prompts_history/README.md`.

Live testing on 5 real folders (7,221 files / ~90 GiB) surfaced critical runtime stability bugs and a few behavioral mismatches. Audit, fix, test every single item below, rebuild `MediaVault.exe`, and verify `--self-test`.

---

## 1. Crash Elimination, Crash Logging & Guaranteed Busy-State Reset

1. **Global Crash & Exception Diagnostics (`main.py`, `logging_config.py`):**
   - Enable Python `faulthandler.enable(...)` writing to `%LOCALAPPDATA%\MediaVault\logs\crash.log` on startup.
   - Install `sys.excepthook` and `threading.excepthook` (and catch unhandled exceptions inside every Qt slot) so frozen builds NEVER silently vanish—always write full tracebacks to `crash.log` and show a clean non-fatal error dialog / status message when possible.
2. **Fix Worker Lifecycle & Completion Crashes (`workers.py`, `scan_view.py`, `export_view.py`, `ai_view.py`, `duplicates_view.py`, `main_window.py`):**
   - Audit every `QRunnable` / `QThread` worker: set `setAutoDelete(False)` and store active worker references in a main-thread registry (`self._active_workers`) until the main-thread `finished` slot removes them, preventing Qt6/Python GC access violations when a job finishes or starts rapidly.
   - Ensure NO worker ever touches a Qt widget or shares a SQLite connection across threads.
   - Wrap every worker's `run()` in `try / except / finally` so `finished` ALWAYS fires—eliminating the "stuck at 100%" bug (Scan & Sources) and the "spinning marquee after plan completed" bug (Preview & Export).
   - Ensure `ProgressBar` explicitly switches out of indeterminate `(0, 0)` mode back to `(0, 100)` when finished, cancelled, or errored, and immediately re-enables all action buttons.

---

## 2. Real Instant Cancellation Across ALL Jobs (`threading_utils.py`, `scanner.py`, `metadata.py`, `exporter.py`, `export_view.py`, `scan_view.py`)

1. Wire `cancel_token` into **every** long-running loop: file scanning, hashing/dedup, metadata extraction, Live Photo pairing, `build_plan` dry-run planning, AI enrichment, and export copying.
2. Check `cancel_token.is_cancelled()` at fine granularity (every file or every 50 DB rows).
3. Add a `terminate_active_subprocesses()` hook on `cancel_token` / `ExifToolWrapper` / `ffprobe` so clicking **Cancel** immediately kills any in-flight `exiftool`/`ffprobe` process instead of staying stuck in `"Cancelling..."` until the app is closed.
4. When cancelled, cleanly roll back any partial transaction/staging `.mvtmp` files, emit `cancelled`, reset buttons/progress immediately, and allow starting a fresh job right away without restarting the app.

---

## 3. Fix Preview & Export Plan Progress, Flat Folder Tree Bug & Default Flags (`strategies.py`, `exporter.py`, `export_view.py`)

1. **Fix Flat Folder Tree Bug (CRITICAL):**
   - During live testing with `Hybrid Bucket + Date` selected and destination `H:/test`, all 9,489 files appeared flat directly under `test` (`H:/test/Canon_EOS_M200_...jpg`) instead of nested under `Camera_Roll/YYYY/MM - MonthName/`, `RAW/YYYY/MM - MonthName/`, `Screenshots/YYYY/MM - MonthName/`, `Social_Apps/YYYY/MM - MonthName/`, and `Unsorted_NoDate/`.
   - Trace and fix BOTH `HybridBucketStrategy` (ensure it always builds the bucket + `YYYY` + `MM - MonthName` relative subdirectories) AND the Tree Preview builder in `export_view.py` (compute relative path parts strictly via `Path(dest_path).relative_to(Path(dest_root)).parts`, normalizing Windows `\` and `/` slashes so folders nest properly and never collapse to root).
2. **Determinate Dry-Run Progress:**
   - Emit determinate progress (`current / total`, e.g., `Planning 2,400 / 9,489 files...`) during `Build Preview Plan (Dry-Run)` instead of an endless indeterminate marquee.
   - Ensure tree population completes cleanly and resets the progress bar to idle (`100%` / `"Plan ready"`).
3. **Fix Default Checkbox States (`config.py`, `export_view.py`):**
   - `Use capture date for timestamps` MUST default to **UNCHECKED** (`False`) so original filesystem `Date Created` and `Date Modified` are preserved as requested.
   - `Separate Videos/` MUST default to **UNCHECKED** (`False`) under `Hybrid Bucket + Date` so photos and videos from the same day/trip stay together in `Camera_Roll/YYYY/MM - MonthName/` (still selectable if the user checks it).

---

## 4. Switch Gemini AI Enrichment to Strictly METADATA-ONLY (Zero Image/Video Uploads) + Optional Export XMP Writing

1. **STRICT PRIVACY RULE — NEVER Send Photos or Videos to the Cloud (`ai_enricher.py`, `ai_view.py`, `docs/CONSTRAINTS.md`, `docs/DECISIONS.md`):**
   - Remove ALL image loading, thumbnail resizing, base64 encoding, and video keyframe extraction from `ai_enricher.py`.
   - `ai_enricher.py` MUST ONLY read metadata already stored in SQLite (`original_filename`, `primary_source_path`/parent folder names, `media_type`, `extension`, `file_size`, `is_raw`, `is_iphone`, `is_live_photo`, `is_screenshot`, `screenshot_score`, `device_name`, `captured_at`, `date_source`, `width`, `height`, `duration_sec`, `location_place/city/district/state/country`, key EXIF camera/lens/software/night-mode fields).
   - **Batching for Speed & Low Cost:** Send compact JSON batches of **25–50 items per single Gemini API call** (configurable batch chunk size) using structured JSON output (`response_schema`) returning an array keyed by `media_item_id` / `blake3_hash`.
   - Have Gemini enrich each item in SQLite (`ai_enrichment` + `ai_tags`) with:
     - `summary_caption` (concise metadata-derived description, e.g., `"Night photo shot on Samsung Galaxy S23 in Pune, Maharashtra"`)
     - `scene_category` (e.g., `travel`, `event`, `portrait_camera`, `screenshot_ui`, `social_forward`, `screen_recording`, `raw_archive`)
     - `detected_event` (inferred from clustered timestamps + location + folder names, e.g., `"Pune Weekend Nov 2025"` or `"Amruta iPhone Backup"`)
     - `normalized_device_ai` (clean human device name when raw model codes like `dm1q` appear)
     - `is_screenshot_ai` & `is_junk_ai` (metadata-based refinement)
     - `tags[]` (clean searchable keywords: location, year/season, device, media type, event)
   - Update UI wording in `ai_view.py` to clearly state: **"100% Privacy-Safe: Sends ONLY SQLite text metadata in fast batches — NO photos or videos ever leave your PC."**
   - Update token/cost estimation to reflect text-only batched token counts.

2. **Database Completeness Verification & Writing AI Metadata to Exported Copies (`database.py`, `metadata.py`, `exporter.py`, `export_view.py`):**
   - Confirm 100% of extracted ExifTool + ffprobe metadata AND all generated fields (device, screenshot score, flags, dates, geolocation, hashes) are persisted in SQLite.
   - Add an option in **Preview & Export**: `Write AI metadata (summary, tags, event) to exported XMP (dest only, dates preserved)` (default **CHECKED**, automatically skipped for items with no AI record).
   - During export (strictly on the **destination copy**, NEVER on source files):
     - Write `XMP-xmpMM:PreservedFileName` (original filename), plus when available: `XMP-dc:Description` (AI summary), `XMP-dc:Subject` (AI tags), `XMP-iptcExt:Event` (detected event), and `XMP-photoshop:City` / `State` / `Country` (from offline geolocation if missing).
     - NEVER alter `EXIF:DateTimeOriginal` / `CreateDate` / `MediaCreateDate`.
     - ALWAYS restore original Win32 `CreationTime`, `LastWriteTime`, and `LastAccessTime` AFTER ExifTool finishes writing XMP.

---

## 5. UI Polish & Device Codename Normalization

1. **Fix Literal `&&` in `QLabel` Headers (`scan_view.py`, `export_view.py`, `dashboard_view.py`, `settings_view.py`, `logs_view.py`, etc.):**
   - `QLabel` without a buddy renders `&&` literally (`Scan && Sources`, `Preview && Export`). Use single `&` in plain `QLabel` titles/text, and keep `&&` ONLY on mnemonic widgets (`QPushButton`, `QCheckBox`, `QRadioButton`, `QGroupBox`, `QAction`). Update the automated UI ampersand test accordingly.
2. **Fix Clipped Checkboxes (`scan_view.py`, `export_view.py`):**
   - Replace overcrowded single-row `QHBoxLayout` checkbox bars with clean 2-row `QGridLayout` layouts so zero checkbox labels get truncated at standard window widths (1280px+).
3. **Add Android/GCam Device Codename Normalization (`device_detector.py`):**
   - Expand model lookup to map common Samsung/Android codenames cleanly (e.g., `dm1q` -> `Samsung_Galaxy_S23`, `dm2q` -> `Samsung_Galaxy_S23_Plus`, `dm3q` -> `Samsung_Galaxy_S23_Ultra`, `e1q`/`e2q`/`e3q` -> `Samsung_Galaxy_S24`/`Plus`/`Ultra`, plus Vivo/Pixel/iPhone codes).

---

## 6. Automated Tests & Rebuilt Windows Executable

Add targeted automated tests proving every single bug above is permanently fixed:
1. `test_worker_lifecycle_and_cancel.py`:
   - Test worker completion under load resets busy state to idle (never stuck at 100%) and preserves worker refs safely.
   - Test cancelling during `scan`, `metadata`, and `build_plan` aborts cleanly in `< 2 seconds`, resets UI busy state, and allows an immediate follow-up run without restarting.
   - Test unhandled worker exceptions log cleanly and reset UI state without crashing the app.
2. `test_export_tree_and_xmp.py`:
   - Verify `HybridBucketStrategy` produces nested `Camera_Roll/YYYY/MM - MonthName/`, `RAW/YYYY/MM - MonthName/`, `Screenshots/YYYY/MM - MonthName/`, and `Social_Apps/YYYY/MM - MonthName/` folders (NEVER flat under destination root!).
   - Verify `ExportView` Folder Tree Preview renders actual nested folder nodes (not flat files under root) with Windows backslash & forward-slash destination paths (`H:/test` and `H:\test`).
   - Verify default `use_capture_date_for_timestamps == False` and `separate_videos == False`.
   - Verify AI summary/tags/event + `PreservedFileName` are written into the **exported copy's** XMP metadata while source remains untouched AND destination `EXIF:DateTimeOriginal`, Windows `CreationTime`, and `LastWriteTime` match the original file.
3. `test_ai_enricher.py`:
   - Assert ZERO image files are opened/read (`mock` / monkeypatch `open` or `PIL.Image.open` to fail if called!) during metadata-only AI enrichment.
   - Test batched JSON payload (e.g., 25 items in 1 API call), response parsing into `ai_enrichment` + `ai_tags`, and `blake3_hash` caching.
4. `test_ui_interactions.py`:
   - Assert NO `QLabel` contains literal `&&` while mnemonic buttons/groupboxes properly escape `&&`.
   - Verify `Samsung dm1q` normalizes to `Samsung_Galaxy_S23`.

Run `python -m pytest -v`, `python -m ruff check src tests`, rebuild via `build.bat`, run `dist\MediaVault\MediaVault.exe --self-test`, and update `docs/PLAN.md` and `docs/DECISIONS.md`.
```
