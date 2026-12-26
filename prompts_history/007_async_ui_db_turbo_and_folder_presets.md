# Iteration 007: Zero-Freeze Async UI, SQLite v6 Hot/Cold + FTS5 Turbo Upgrade & 5 New Quick-Lookup Folder Presets

First, save this prompt verbatim as `prompts_history/007_async_ui_db_turbo_and_folder_presets.md` and update `prompts_history/README.md`.

CRITICAL DATA PRESERVATION RULE: The user's `mediavault.db` contains 42,000+ scanned records and 500+ AI records.
- Schema migration `v5 -> v6` MUST be 100% additive/non-destructive and migrate existing data automatically on startup without requiring a rescan.
- Do NOT remove or alter any existing folder strategies in the dropdown; ONLY append the 5 new strategies below.

---

## 1. SQLite Turbo Performance Upgrade — Schema v6 (`database.py`)

1. **Hot / Cold Table Split for Raw JSON Blobs (10x–20x Smaller Hot Table):**
   - Create a dedicated cold table:
     ```sql
     CREATE TABLE IF NOT EXISTS media_raw_metadata (
         file_id INTEGER PRIMARY KEY,
         raw_json_zlib BLOB NOT NULL
     );
     ```
   - During idempotent migration **v6**:
     - Migrate existing non-null `all_metadata_json` values from `media_metadata` into `media_raw_metadata` compressed via `zlib.compress(json_str.encode("utf-8"), level=6)`.
     - Set `media_metadata.all_metadata_json = NULL` (or rebuild `media_metadata` cleanly without storing large blobs inline) so hot queries never pull megabytes of raw ExifTool JSON into SQLite's page cache.
     - Run `PRAGMA wal_checkpoint(TRUNCATE); VACUUM; ANALYZE;` once at the end of the v6 migration (showing a brief splash/status message if running in GUI, and logging migration time).
   - Update `get_file_detail(file_id)` to lazily decompress `media_raw_metadata.raw_json_zlib` ONLY when a user clicks a single row in the Media Inspector.
   - Update metadata write paths so all new scans write compressed blobs directly to `media_raw_metadata`.

2. **SQLite `FTS5` Full-Text Search Index (`database.py`):**
   - Create an `FTS5` virtual table `media_search_fts` (using `unicode61` tokenizer, with prefix indexing `prefix='2 3'`) indexing: `file_id UNINDEXED`, `file_name`, `source_path`, `device_name`, `location_text` (place/city/district/state/country), `ai_caption`, `ai_event`, `ai_tags`.
   - Populate `media_search_fts` automatically during v6 migration, and keep it updated cleanly on scan, metadata update, override edit, and AI enrichment (plus a fast `rebuild_fts_index()` helper).
   - Update Library Catalog search queries to use `media_search_fts MATCH ?` (sanitizing special FTS operators and falling back cleanly to `LIKE` only for 1-character queries) so filtering 42,000+ rows completes in `< 15 ms`.

3. **True Lock-Free Concurrent WAL Reads & Batched Writes (`database.py`, `pipeline.py`):**
   - Audit EVERY read method in `database.py`: read-only queries MUST use thread-local WAL connections with `PRAGMA query_only = ON` and `PRAGMA busy_timeout = 5000`, and MUST NEVER acquire Python's `self._write_lock`.
   - Batch background write operations (scanning, hashing, metadata extraction, classification) into transactions of **250 rows per commit** (instead of per-file commits) and use `BEGIN IMMEDIATE` briefly per batch so WAL readers never stall.
   - Pre-index / optimize `get_ai_enrichment_counts()`, `get_pending_ai_suggestions_count()`, and `get_dashboard_stats()` using single-pass conditional SQL aggregates (`SUM(CASE WHEN ... END)`) with covering indexes so each completes in `< 20 ms` on 42,000+ rows.

---

## 2. Eliminate All "(Not Responding)" Freezes on Main UI Thread (`workers.py`, `main_window.py`, `ai_view.py`, `dashboard_view.py`, `catalog_view.py`, `duplicates_view.py`, `scan_view.py`)

1. **Zero Heavy SQLite Calls on the Main Qt Thread:**
   - Refactor tab refresh methods across **AI Enrich**, **Dashboard**, **Library Catalog**, **Duplicates**, and **Logs & History** to fetch DB data via a lightweight reusable `AsyncQueryLoader` (`QRunnable` with `setAutoDelete(False)` and strong-ref tracking).
   - Attach a monotonic `request_id` per view so rapid tab switching or fast typing in search boxes silently discards outdated query results and applies only the latest response.
   - Show a subtle non-blocking `"Refreshing..."` status label while a background tab refresh is in flight (never freezing window dragging, clicking, or tab switching).
   - Add a **200 ms debounce timer** (`QTimer`) on search boxes in **Library Catalog** and **Duplicates** so typing doesn't fire queries on every keystroke.

2. **Throttle Worker Progress Signals (`threading_utils.py`, `workers.py`, `scan_view.py`, `export_view.py`):**
   - Wrap progress callbacks with a `ThrottledProgressEmitter(min_interval_ms=100)` so background workers emit UI progress updates at most **10 times per second** (always emitting the final `100%` update immediately). This stops rapid scanning/hashing loops from flooding the Qt main event queue.

3. **Lazy AI Table Pagination (`ai_view.py`):**
   - Paginate the **AI Enrich** results table (250 rows/page, matching Library Catalog) instead of loading thousands of enriched rows into a `QTableWidget` on tab switch.

---

## 3. Add 5 New Quick-Lookup Destination Folder Presets (`strategies.py`, `export_view.py`, `config.py`)

KEEP ALL EXISTING PRESETS UNTOUCHED in `strategies.py` and the `Folder layout` dropdown. **Append** these 5 new pluggable strategies (respecting `Separate Screenshots` / `Separate Videos` toggles cleanly when applicable, and always routing invalid/missing dates to `Unsorted_NoDate/`):

1. **`location_year` — `Location -> Year (Places / Country / State - City / YYYY)`:**
   - If geotagged (`location_country` + `location_city`): `Places/{Country}/{State} - {City}/{YYYY}/` (or `Places/{Country}/{City}/{YYYY}/` if state is blank/same as city).
   - If no GPS location: `No_Location/{YYYY}/{MM - MonthName}/` (or `Screenshots/{YYYY}/{MM - MonthName}/` when Separate Screenshots is checked).
2. **`year_event_or_city` — `Year -> Event / City (Album Style: YYYY / MM - EventOrCity)`:**
   - Uses sanitized AI `detected_event` if present, else `location_city`, else `MonthName`: e.g., `2025/11 - Pune Trip/` or `2025/11 - Khadki/` or `2025/11 - November/`.
3. **`year_month_day_place` — `Daily Shoot / Event Day (YYYY / MM - Month / YYYY-MM-DD - City)`:**
   - Groups photos by exact day: `2025/11 - November/2025-11-08 - Pune/` (omitting ` - City` cleanly when no location exists: `2025/11 - November/2025-11-08/`).
4. **`year_quarter` — `Year -> Quarter (Compact: YYYY / Q1..Q4)`:**
   - `2025/Q1 (Jan-Mar)/`, `2025/Q2 (Apr-Jun)/`, `2025/Q3 (Jul-Sep)/`, `2025/Q4 (Oct-Dec)/`.
5. **`bucket_device_year` — `Bucket -> Device -> Year (Camera_Roll / Device / YYYY)`:**
   - `Camera_Roll/{Device}/{YYYY}/`, `RAW/{Device}/{YYYY}/`, `Screenshots/{Device}/{YYYY}/`, `Social_Apps/{YYYY}/`, `Unsorted_NoDate/`.

Add clear plain-English hover tooltips describing each strategy when selected in **Preview & Export**, and confirm all 5 render properly in the lazy **Folder Tree Preview** with zero flat-root collapse.

---

## 4. Automated Tests, Benchmark & Rebuilt Windows Executable

Add/expand pytest tests verifying every optimization and preset:
1. `test_db_turbo_v6.py`:
   - Test `v5 -> v6` migration on a populated v5 database: confirm `all_metadata_json` migrates cleanly into `zlib`-compressed `media_raw_metadata`, `get_file_detail()` decompresses identically, and zero rows are lost.
   - Insert **10,000+ synthetic rows**, verify `media_search_fts` search returns accurate matches for filename, device, city, and AI tags in `< 100 ms`.
   - Verify concurrent read threads do NOT block while a write transaction is active under WAL mode.
2. `test_async_ui_responsiveness.py`:
   - Verify `ThrottledProgressEmitter` collapses 1,000 rapid updates into `<= 15` emissions while preserving the final 100% signal.
   - Verify switching between **Dashboard**, **Library Catalog**, **Duplicates**, and **AI Enrich** dispatches async refreshes cleanly, ignores stale `request_id` responses, and paginates `AI Enrich`.
3. `test_folder_strategies.py`:
   - Assert ALL previously existing folder strategies are STILL present (count strictly increased by 5, zero removals).
   - Test all 5 new strategies (`location_year`, `year_event_or_city`, `year_month_day_place`, `year_quarter`, `bucket_device_year`) across geotagged photos, non-geotagged photos, AI-event items, RAWs, screenshots, and undated files, and verify nested Tree Preview rendering for each.

Run `python -m pytest -v`, `python -m ruff check src tests`, rebuild via `build.bat`, run `dist\MediaVault\MediaVault.exe --self-test` (confirm `schema_version: 6`, `fts5_ok: true`, `status: "ok"`), and update `docs/PLAN.md` and `docs/DECISIONS.md`.
