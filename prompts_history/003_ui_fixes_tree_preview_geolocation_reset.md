# Prompt 003 — Real-Data Bug Fixes, Destination Folder Tree Preview, Offline Geolocation, Reset Data & 180 GB Scale Hardening

- **Sequence:** `003`
- **Date:** 2026-12-25
- **Related Milestones:** Schema v3, ExifTool Offline Geolocation, Lazy Folder Tree Preview, Reset Modes, 180 GB Scale Hardening

## Verbatim Prompt

```markdown
# Iteration 003: Real-Data Bug Fixes, Destination Folder Tree Preview, Offline Geolocation, Reset Data & 180 GB Scale Hardening

First, save this prompt verbatim as `prompts_history/003_ui_fixes_tree_preview_geolocation_reset.md` and update `prompts_history/README.md`.

Implement the fixes and features below based on real-world testing of MediaVault, add thorough automated tests for every change, rebuild `MediaVault.exe`, and verify `--self-test`.

---

## 1. Bug Fixes Identified During Live Testing

1. **Fix Filename Date+Time Regex (`date_resolver.py`):**
   - Filenames like `Screenshot 2026-12-24 185427.png` currently parse as `2026-12-24 00:00:00`, dropping the time `185427`.
   - Support space-, underscore-, and hyphen-separated `HHMMSS` / `HH-MM-SS` / `HH.MM.SS` timestamps after `YYYY-MM-DD` or `YYYYMMDD` (e.g. `Screenshot 2026-12-24 185427.png` -> `2026-12-24 18:54:27`).
   - Also recognize Windows Snipping Tool patterns (`Screenshot YYYY-MM-DD HHMMSS.png` with no camera EXIF) as device `WindowsPC` (via `device_source='filename_pattern'`) instead of `Unknown`.

2. **Fix Default Export Strategy, Filename Template & XMP Mode (`export_view.py`, `config.py`, `strategies.py`):**
   - Set default `Folder strategy` to **Hybrid Bucket + Chronological** (`Camera_Roll/YYYY/MM - MonthName`, `RAW/YYYY/MM - MonthName`, `Screenshots/YYYY/MM - MonthName`, `Social_Apps/YYYY/MM - MonthName`, `Unsorted_NoDate`). Keep the other strategies selectable in the dropdown.
   - Set default `Filename template` to `[screen_]{device}_{date}_{orig}` (so screenshots get `screen_` first, device name is always included unless length guard falls back to original name, and duplicate device/date tokens are avoided).
   - Set default XMP behavior to **Embed XMP via ExifTool (dest only) with automatic `.xmp` sidecar fallback** ONLY for formats where embedded XMP is unsupported or unsafe (e.g., `.avi`, `.mkv`, or RAW when `sidecar_for_raw=True`), rather than dumping `.xmp` sidecars beside every JPEG/PNG.

3. **Library Catalog Default to Unique Items (`catalog_view.py`, `database.py`, `dashboard_view.py`):**
   - By default, Library Catalog MUST display **unique canonical items only** (keepers, not duplicate rows repeated side-by-side) with a `Copies` column showing how many source paths share that BLAKE3 hash (`1`, `2`, `3`...).
   - Add a `Show duplicate copies` toggle checkbox so the user can expand all file occurrences only when desired.
   - On Dashboard, clearly display both **Unique Media Count & Unique Size** (what will be exported) AND **Total Scanned Occurrences & Reclaimable Duplicate Size**.

4. **Fix Qt `&` Mnemonic Escaping Across UI (`dashboard_view.py`, `catalog_view.py`, `settings_view.py`, etc.):**
   - Audit all PySide6 button, groupbox, and label strings and escape literal ampersands as `&&` (e.g., `"4. Preview && Export"`, `"Save Override && Recalc Plan"`, `"Appearance && Engine"`).

5. **Add Scope Selector to AI Enrich (`ai_view.py`, `ai_enricher.py`):**
   - Add a `Scope` dropdown: `Ambiguous items only (uncertain screenshots / unknown device)`, `All unenriched unique items`, `Photos only (skip videos)`, and `Geotagged / no-caption items`.

---

## 2. New Features

### A. Interactive Destination Folder Tree Preview (`export_view.py`)
- In the **Preview & Export** view, add a tabbed preview panel below the action buttons:
  1. **Folder Tree Preview (Default Tab):** A collapsible `QTreeWidget` / `QTreeView` showing the exact destination folder hierarchy that will be created (e.g., `DestinationRoot` -> `Camera_Roll` -> `2025` -> `11 - November` showing live roll-up stats per folder like `420 files · 2.8 GiB`, expanding to individual planned filenames with original source filename in a secondary column). Include `Expand All`, `Collapse All`, and a quick filter box (`Filter tree by folder, device, or filename...`).
  2. **Flat File Table:** The existing tabular view (`Action | Source File | Planned Destination | Size | Path Check | Note`).
- Ensure building the tree preview scales smoothly to 50,000+ planned items (use lazy child population on folder expand so UI stays instant even for 180 GB libraries).

### B. Offline GPS Reverse Geocoding into SQLite (`metadata.py`, `database.py`, `catalog_view.py`)
- Upgrade SQLite schema to **v3** (with automatic idempotent migration from v2) by adding location columns to `media_metadata`:
  - `location_place` (nearest place / sublocation / locality)
  - `location_city`
  - `location_district` (subregion / county)
  - `location_state` (region / state / province)
  - `location_country`
  - `location_country_code` (ISO-2, e.g., `IN`, `US`)
  - `location_source` (`exiftool_geo`, `iptc_xmp`, or `null`)
  - Index `(location_country, location_state, location_city)` for fast filtering/search.
- Use **ExifTool 13.71's built-in offline geolocation engine** by passing `-api geolocation` during metadata extraction (zero internet calls, zero extra packages):
  - Read `GeolocationCity`, `GeolocationSubregion`, `GeolocationRegion`, `GeolocationCountry`, `GeolocationCountryCode`, plus explicit IPTC/XMP tags (`Sub-location`, `City`, `State`, `Country`, `CountryCode`) when present.
  - Prioritize explicit `Sub-location` for `location_place`, falling back to `GeolocationCity`.
  - If ExifTool is unavailable, still parse explicit IPTC/XMP location fields if present and store raw `gps_lat`/`gps_lon`.
- Display the resolved location (e.g., `Pune, Maharashtra, India`) in:
  - A `Location` column in **Library Catalog** (and make the Catalog search bar match city/state/country/place names).
  - The **Media Inspector** detail pane.
  - CSV export reports.

### C. Clear / Reset All Data Option (`settings_view.py`, `database.py`, `main_window.py`)
- Add a clearly labeled **Data Management & Reset** section in `Settings` (and a subtle "Reset Data..." link in `Scan & Sources`) with strict confirmation dialogs (blocked while any worker is active):
  1. **Clear Export Plans & Logs:** Clears `export_runs`, `export_logs`, and `planned_export_path` while preserving scanned media, metadata, and AI enrichment cache.
  2. **Clear Catalog & Scan History:** Wipes `media_items`, `file_occurrences`, `media_metadata`, `near_duplicate_clusters`, `scan_sessions`, `scan_errors`, and `export_logs`, then runs `VACUUM`—keeping Settings, source folders, and optionally letting the user choose via checkbox whether to keep the `ai_enrichment` hash cache.
  3. **Reset All Data (Factory Reset):** Clears all database tables + `VACUUM` + removes configured source folders and resets preferences to defaults (with a checkbox: `Keep saved Gemini API key in Windows Credential Manager`, checked by default).
- After any reset, immediately refresh all views (Dashboard, Scan, Catalog, Duplicates, AI, Preview & Export, Logs) so zero stale UI state remains.

---

## 3. Scale Hardening for 130–180 GB Libraries

1. **Chunked ExifTool Batching (`metadata.py`):**
   - For metadata extraction, pass batches of 50–100 file paths per persistent `-stay_open` command (with automatic fallback to single-file retry if a corrupt file poisons a batch). This makes scanning 40,000+ files dramatically faster.
2. **Resumable Export (`exporter.py`, `export_view.py`):**
   - Add a `Resume / skip already verified destination files` option (enabled by default). If an export of 180 GB is interrupted at 50%, re-running with the same destination checks existing `export_logs` / destination existence + size/hash and resumes cleanly without re-copying finished files.
3. **Export Progress ETA & Throughput (`export_view.py`):**
   - Display bytes copied / total bytes, MB/s speed, files completed / total, and estimated time remaining (ETA) during large exports.

---

## 4. Comprehensive Tests & Rebuilt Windows Executable

Add/expand pytest tests covering EVERY bugfix and new feature:
1. `test_classifiers_and_dates.py`: Verify `Screenshot 2026-12-24 185427.png` extracts exact time `18:54:27` and device `WindowsPC`.
2. `test_geolocation.py`: Create synthetic geotagged JPG (e.g., Pune coordinates `18.5204, 73.8567` and/or Paris `48.8566, 2.3522`), run through real `bin/exiftool.exe -api geolocation` (skip cleanly only if binary absent), and assert `location_city`, `location_state`, `location_country`, `location_country_code` are populated in SQLite v3 and searchable.
3. `test_reset_data.py`: Test all 3 reset modes (`clear_export_plans`, `clear_catalog` with/without preserving AI cache, `factory_reset` preserving keyring API key), verifying row counts, `VACUUM`, and clean re-scan afterward.
4. `test_exporter_integrity.py`: Verify default Hybrid Bucket + `[screen_]{device}_{date}_{orig}` naming, embedded XMP with RAW/AVI sidecar fallback, and resumable export skipping already-exported files.
5. `test_ui_interactions.py`: Verify unique-only Catalog default + `Copies` badge, `Show duplicate copies` toggle, lazy Folder Tree Preview rendering with folder counts/sizes (tested with 2,000+ synthetic rows), escaped `&&` labels (no missing ampersands), and UI refresh after Clear Data.

Then:
- Run `python -m pytest -v` and `python -m ruff check src tests` (all must pass).
- Run `build.bat` to rebuild `dist\MediaVault\MediaVault.exe` and `release\MediaVault-portable-win64.zip`.
- Run `dist\MediaVault\MediaVault.exe --self-test` (confirm `schema_version: 3`, `status: "ok"`).
- Update `docs/PLAN.md` and `docs/DECISIONS.md` (documenting ExifTool offline geolocation & lazy tree preview).
```
