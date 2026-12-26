# Prompt 006 — Fix 42k+ SQLite Variable Crash, AI Suggestions Bug, Scale Speedups, Junk/Targeted Re-Classify, App Logo & Safe Post-Export Duplicate Deletion

- **Sequence:** `006`
- **Date:** 2026-12-25
- **Related Milestones:** 42k+ SQLite Chunking & Indexes, AI Suggestions Fix & JSON Auto-Split, Junk Hardening & Re-Classify, Bulk/Category Re-Check, Brand Icon, Multi-Locked Recycle Bin Duplicate Cleanup

## Verbatim Prompt

```markdown
# Iteration 006: Fix 42k+ SQLite Variable Crash, AI Suggestions Bug, Scale Speedups, Junk/Targeted Re-Classify, App Logo & Safe Post-Export Duplicate Deletion

First, save this prompt verbatim as `prompts_history/006_scale_fixes_reclassify_logo_and_safe_dedup_delete.md` and update `prompts_history/README.md`.

CRITICAL DATA PRESERVATION RULE: The user has already scanned 42,000 files (389.4 GiB, 18,890 unique items, 507 AI records) into `C:\Users\aksni\AppData\Local\MediaVault\mediavault.db`.
- ALL schema migrations (`v4 -> v5`) MUST be strictly additive and non-destructive on existing databases.
- NEVER require wiping or re-scanning the library. Every new classification, review, performance, and cleanup feature MUST operate directly on the data already present in SQLite.

---

## 1. Fix Critical `too many SQL variables` Crash & Scale Performance (`database.py`, `exporter.py`, `duplicates_view.py`, `dashboard_view.py`)

1. **Eliminate ALL Unbounded `IN (...)` Queries (`database.py`):**
   - SQLite's `SQLITE_MAX_VARIABLE_NUMBER` is 32,766; the user now has 42,000+ rows, causing `sqlite3.OperationalError: too many SQL variables` in `get_metadata_map()` (called by `build_export_plan()` and `_open_suggestions_dialog()`).
   - Add a reusable helper `_chunked_in_query(conn, sql_template, ids, chunk_size=500)` (or use direct SQL `JOIN`s / temp tables) and audit EVERY `IN (` query across `database.py` (`get_metadata_map`, `get_ai_map`, `get_occurrences_map`, `recalc_planned_paths`, `apply_ai_suggestions`, etc.) so passing 100,000+ IDs NEVER fails.
   - Optimize `build_export_plan()`: when `skip_exact_duplicates=True`, load metadata only for the unique canonical keeper items (18,890 rows) instead of all 42,000 occurrences.
2. **42,000+ Row Performance Optimization (Schema v5 + UI Virtualization):**
   - In idempotent migration **v5**, add composite indexes on hot filter/join/sort columns if missing:
     - `idx_files_unique_junk_shot` on `(is_primary, is_junk, is_screenshot, capture_date)`
     - `idx_files_blake3_primary` on `(blake3_hash, is_primary)`
     - `idx_files_device` on `(device_name)`
     - `idx_export_items_hash_verified` on `(blake3_hash, verified_copy_hash_match)`
     - Run `ANALYZE` once after creating indexes.
   - Configure fast, safe SQLite PRAGMAs on every connection: `PRAGMA cache_size = -64000`, `PRAGMA temp_store = MEMORY`, `PRAGMA mmap_size = 268435456`, `PRAGMA synchronous = NORMAL`.
   - **Virtualize/Paginate `DuplicatesView`:** Rendering 11,172 exact duplicate groups into an unbounded `QListWidget` slows the entire app. Paginate the duplicate groups list (e.g., 200 groups/page with Previous/Next + search/filter + sort by reclaimable size) or back it with a lightweight virtualized `QAbstractListModel`.
   - **Non-Blocking Dashboard & Tab Switching:** Avoid slow full-table count queries stalling the main thread when switching tabs; compute dashboard KPIs using indexed SQL queries (single aggregated query where possible) and refresh smoothly.
   - Fix blank-white popup flicker (`QMessageBox`) by ensuring all error dialogs inherit the active dark/light application stylesheet cleanly.

---

## 2. Fix AI Suggestions Count Mismatch, Empty Dialog & JSON Batch Resilience (`ai_view.py`, `ai_enricher.py`, `database.py`)

1. **Fix AI Suggestions Bug (80 shown -> empty / crash):**
   - Root causes: `_open_suggestions_dialog()` triggered `build_export_plan()` -> `get_metadata_map()` (`too many SQL variables`), AND the button count `(80)` diverged from the dialog's loaded rows.
   - Make BOTH the button label count AND the suggestions dialog populate from the **exact same query/service function** (`get_pending_ai_suggestions()`), returning ALL actionable, unapplied AI suggestions across:
     1. Screenshots (`is_screenshot_ai = 1` where `is_screenshot = 0`)
     2. Junk / Thumbnails (`is_junk_ai = 1` where `is_junk = 0` AND `is_screenshot = 0` — NEVER suggest marking a screenshot as junk!)
     3. Cleaner Device Names (`normalized_device_ai` improving `Unknown` or raw codenames)
     4. Detected Event / Category enrichment updates
     5. AI-suggested similar/burst groups (flagged for review only)
   - Never run a full `build_export_plan()` synchronously on the main thread when opening or closing the suggestions dialog! When applying suggestions, update ONLY the affected item rows in SQLite (recalculating bucket/path for those rows) and run any broader refresh safely via worker/chunked queries.
2. **Malformed JSON Batch Auto-Split (`ai_enricher.py`):**
   - Lower default `Items/call` from `50` to `25` (still configurable up to `40`), reducing Gemini output truncation/JSON quote errors.
   - If a batch fails with `json.JSONDecodeError` (or truncated JSON) and `len(batch) > 1`, automatically split the batch in half and retry both halves before recording an item error—so a single weird filename never drops 49 valid items.

---

## 3. Harden Junk Rules & Fix False Positives on Existing Data (`junk_filter.py`, `database.py`, `catalog_view.py`, `scan_view.py`)

1. **Strict Anti-False-Positive Junk Rules:**
   - **Rule 1 (Hard Guard):** A **Screenshot** (`is_screenshot = 1` or matching screenshot filename/folder patterns) MUST NEVER be classified as `is_junk = 1`! Screenshots belong in `Screenshots/`, never Junk.
   - **Rule 2 (Real Camera Photo Guard):** Any photo with valid camera EXIF (`Make`/`Model`, `ExposureTime`, `FNumber`, `ISO`) OR normal photo resolution (`>= 320x320` and `>= 50 KiB`) MUST NEVER be flagged as junk solely due to loose folder substring matches (only explicit cache/junk folders like `.thumbnails`, `.thumbdata*`, `cache`, `.cache`, `.trashed*`, `$RECYCLE.BIN`, `Thumbs.db`, `._*`, `*.tmp`, `*.part`, `0-byte`).
   - Always store a clear human-readable `junk_reason` (e.g., `zero_byte`, `os_artifact`, `hidden_cache_dir`, `tiny_thumbnail`, `ai_suggested`).
2. **Fix Library Catalog Junk Filter & Display (`catalog_view.py`):**
   - Clarify filters in **Library Catalog** so users have BOTH:
     - `Include junk` (or a clean filter dropdown: `Hide junk (default)` | `Junk only` | `All including junk`) so inspecting false-positive junk is one click.
   - Display `Junk Reason` in the Catalog (when viewing junk) and in the **Media Inspector** detail pane.
3. **One-Click "Re-check Classification Rules (DB-Only)" Button:**
   - Add a button in **Library Catalog** / **Scan & Sources**: **"Re-check Junk & Screenshot Rules (Instant)"** that re-evaluates the hardened junk, screenshot, and device-normalization rules across all existing records using metadata already stored in SQLite (no disk re-read!), fixes false-positive junk photos/screenshots in seconds, and reports how many items were rescued from junk.

---

## 4. Targeted Re-Scan & Bulk Actions for Selected Files or Categories (`catalog_view.py`, `ai_view.py`, `pipeline.py`, `ai_enricher.py`)

1. **Multi-Row Selection & Bulk Action Toolbar in Library Catalog:**
   - Enable `ExtendedSelection` (Ctrl/Shift multi-select) on the Catalog table and show a contextual bulk action bar when 1+ rows are selected:
     - **Not Junk** (bulk clear `is_junk=0`, recalc bucket/path)
     - **Mark Screenshot** / **Not Screenshot** (bulk toggle `is_screenshot`, recalc bucket/path)
     - **Re-scan Metadata (Selected)** (re-runs ExifTool/ffprobe + local classifiers ONLY on the selected files on disk and updates SQLite)
     - **Re-check with AI (Selected)** (runs metadata-only Gemini enrichment ONLY on the selected files, forcing refresh even if previously enriched)
2. **Category-Based Targeted Re-Check (No Full Library Re-Scan):**
   - Add a **"Re-check Category..."** menu/dialog (accessible from **Library Catalog** and **AI Enrich**) letting the user target an entire existing slice:
     - `All items marked as Junk`
     - `All Screenshots`
     - `Unknown Device items`
     - `Missing Date (Unsorted_NoDate) items`
     - `Low-confidence Screenshots (0.35–0.75)`
   - User chooses method: **(a) Re-run Local Rules / Refresh File Metadata** OR **(b) Run Metadata-Only AI Re-check** (with an explicit `Force re-analyze already-enriched items in this category` toggle, while keeping the standard **Run AI Enrichment** button strictly skipping already-enriched items).

---

## 5. Custom App Logo & Windows Icon (`assets/`, `main.py`, `main_window.py`, `mediavault.spec`, `installer.iss`)

1. Programmatically generate a crisp, modern, cohesive **MediaVault** brand icon (e.g., stylized geometric camera aperture inside a sleek rounded vault/shield badge in dark navy `#0F172A` with electric blue `#3B82F6` and teal `#14B8A6` accents):
   - `assets/mediavault.ico` (multi-resolution: 16, 24, 32, 48, 64, 128, 256 px)
   - `assets/mediavault.png` (256x256 px for sidebar & about dialog)
2. Wire the icon cleanly everywhere (supporting both dev mode and PyInstaller `sys._MEIPASS` frozen mode):
   - `QApplication.setWindowIcon(...)` and `MainWindow.setWindowIcon(...)` (and set Windows AppUserModelID via `ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MediaVault.App.1")` so the Windows taskbar displays the custom icon reliably).
   - Display a crisp 28x28 icon badge beside **MediaVault** in the left sidebar header.
   - Set `icon='assets/mediavault.ico'` in `mediavault.spec` and bundle `assets/` so `MediaVault.exe` displays the icon in Windows Explorer and Taskbar.
   - Set `SetupIconFile=assets\mediavault.ico` in `installer.iss`.

---

## 6. Safe Post-Export Duplicate Deletion (Multi-Locked + Windows Recycle Bin) (`database.py`, `duplicates_view.py`, `core/trash.py`, `docs/CONSTRAINTS.md`)

Because scanning and exporting stay strictly read-only, implement **Post-Export Duplicate Cleanup** as an explicitly opt-in, multi-locked feature inside the **Duplicates** tab so users can safely reclaim redundant duplicate space ONLY AFTER verified export:

1. **Schema v5 Tracking Columns (`database.py`):**
   - Track per occurrence: `deleted_after_export INTEGER DEFAULT 0`, `deleted_at TEXT`, `deleted_verified_dest TEXT`.
   - Join `Exact Duplicates` groups with `export_items` (`verified_copy_hash_match = 1`) to compute exact live status per duplicate group:
     - `Verified Exported ✓` (shows destination path tooltip)
     - `Not Exported Yet` (deletion strictly locked/disabled)
     - `Recycled` (already cleaned up)
2. **Hard Safety Locks (ALL 5 MUST PASS PER FILE — NO EXCEPTIONS):**
   - **Lock 1:** Applies ONLY to **exact BLAKE3 duplicate copies** (`is_primary = 0`) — NEVER deletes the sole unique copy, NEVER auto-deletes unverified pHash near-duplicates, and NEVER deletes a keeper unless user explicitly opts into a separate keeper-only check (keep this feature strictly for non-keeper redundant duplicates!).
   - **Lock 2:** The duplicate's `blake3_hash` MUST have a `verified_copy_hash_match = 1` record in `export_items`.
   - **Lock 3 (Live Disk Proof at Delete Time):** Immediately before recycling each duplicate, verify the exported destination file STILL exists on disk right now AND its file size matches (plus optional fast partial/full BLAKE3 verification checkbox, default ON for <= 50 MiB or quick-hash check for huge videos). If the external drive (`H:`) is unplugged or the exported copy is missing, **SKIP & BLOCK deletion** with a clear warning!
   - **Lock 4 (Windows Recycle Bin Only):** Send deleted duplicates strictly to the **Windows Recycle Bin** using `send2trash` (install if needed and bundle in PyInstaller) or Win32 `IFileOperation`/`SHFileOperationW` (`FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT`)—NEVER permanent `os.remove()`. If a drive does not support Recycle Bin, report clearly and refuse silent permanent deletion.
   - **Lock 5 (Explicit User Confirmation):** Show a clear confirmation dialog listing: exact file count to recycle, exact GiB to reclaim, verified destination root (e.g., `H:\Media`), and require checking an explicit confirmation checkbox (`I understand these verified duplicate copies will be moved to the Windows Recycle Bin`).
3. **Duplicates UI Controls (`duplicates_view.py`):**
   - Add an `Export Status` column to the duplicate detail table and a filter (`All Exact Groups` | `Verified Exported (Safe to Clean)` | `Not Exported Yet`).
   - Add two buttons (disabled with clear plain-English hover tooltips whenever zero eligible verified exported duplicates exist):
     - **Move Selected Verified Duplicates to Recycle Bin**
     - **Clean All Verified Exported Duplicates...**
   - Update `docs/CONSTRAINTS.md` and `docs/DECISIONS.md` to clearly document that scanning/exporting remain 100% read-only, while Post-Export Duplicate Cleanup is an explicit user-initiated Recycle Bin action strictly gated by live destination verification.

---

## 7. Automated Tests & Rebuilt Windows Executable

Add/update pytest tests verifying EVERY fix and feature:
1. `test_scale_sqlite_chunks.py`:
   - Insert **35,000+ synthetic rows** (exceeding SQLite's 32,766 variable limit!) and verify `get_metadata_map()`, `build_export_plan()`, `get_pending_ai_suggestions()`, and `recalc_planned_paths()` all succeed cleanly with zero `too many SQL variables` errors.
2. `test_ai_enricher.py`:
   - Verify `get_pending_ai_suggestions()` count EXACTLY equals the rows displayed in the suggestions dialog (never 80 vs. 0).
   - Verify malformed `JSONDecodeError` batch auto-splits in half and recovers valid items.
   - Verify targeted category/selected-items AI re-check works cleanly while normal Run AI Enrichment still skips already-enriched items.
3. `test_junk_and_reclassify.py`:
   - Prove screenshots and valid EXIF camera photos are NEVER marked `is_junk = 1`.
   - Prove **"Re-check Junk & Screenshot Rules (Instant)"** rescues falsely marked junk rows in an existing DB without touching disk.
   - Prove bulk actions (`Not Junk`, `Mark Screenshot`, `Re-scan Metadata`) update SQLite and recalculate planned export paths.
4. `test_post_export_duplicate_delete.py`:
   - Prove duplicate deletion is **BLOCKED** before export (`Not Exported Yet`).
   - Prove duplicate deletion is **BLOCKED** after export if the exported destination file is moved/deleted/unplugged (live disk check).
   - Prove duplicate deletion **SUCCEEDS** (mocking Recycle Bin call) when verified export exists live on disk, ONLY removes `is_primary = 0` duplicates (never the keeper or unique copy), and records `deleted_after_export = 1` in SQLite.
5. `test_ui_and_assets.py`:
   - Verify `assets/mediavault.ico` and `assets/mediavault.png` exist, load into a non-null `QIcon`, and `MainWindow.windowIcon().isNull() == False`.
   - Verify paginated `DuplicatesView` handles large group counts cleanly.
   - Verify schema `v4 -> v5` migration is non-destructive on a populated v4 database fixture.

Run `python -m pytest -v`, `python -m ruff check src tests`, rebuild via `build.bat`, run `dist\MediaVault\MediaVault.exe --self-test` (confirm `schema_version: 5`, `status: "ok"`, icon asset verified), and update `docs/PLAN.md` and `docs/DECISIONS.md`.
```
