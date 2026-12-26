# Iteration 008: Multi-Layer Device Engine & Devices Tab, Platform Subfolder Dropdown, Destination In-Place Rearrange & Permanent Dedup History

First, save this prompt verbatim as `prompts_history/008_devices_tab_platform_rearrange_and_persistent_dedup.md` and update `prompts_history/README.md`.

CRITICAL DATA PRESERVATION RULE: The user just completed a ~206 GiB verified export into `H:\Media` with 42,000+ indexed files in `mediavault.db` (schema v6).
- Schema migration `v6 -> v7` MUST be 100% additive and non-destructive.
- NEVER wipe existing catalog metadata, AI records, or `export_items`.
- Every new feature below MUST work immediately on the existing SQLite database and already-exported destination files without requiring a full re-scan or 206 GiB re-copy.

---

## 1. Multi-Layer Zero-False-Positive Device Recognition Engine (`device_detector.py`, `database.py`, `ai_enricher.py`)

Upgrade device detection into a strict, deterministic **5-Layer Pipeline** with zero false positives and automatic **Device Platform Classification** (`Android`, `iOS`, `Camera`, `PC`, `Action_Cam`, `Drone`, `Other`):

1. **Layer 1 — Authoritative Hardware Metadata:**
   - Parse `EXIF:Make` + `EXIF:Model`, `QuickTime:Make/Model/AndroidModel/AndroidManufacturer`, `XMP:Model`, `Canon/Sony/Nikon/Fuji/Apple` MakerNotes.
   - Strip stray leading/trailing folder numbers or garbage prefixes (e.g., `264 ILCE-3000` -> `Sony ILCE-3000`), deduplicate repeated makes (`Apple Apple iPhone` -> `Apple iPhone`), and collapse variant suffixes (`ASUS_Z01R_1` and `ASUS_Z01RD` -> `ASUS ZenFone 5Z`).
2. **Layer 2 — Extensive Hardware Model & Codename Registry (`device_models.json` or dict):**
   - Map real hardware codes cleanly to human-friendly names + exact platform (`Android`, `iOS`, `Camera`, `PC`, `Action_Cam`, `Drone`):
     - **Android phones:** Samsung (`SM-*`, `dm1q`/`dm2q`/`dm3q`/`e1q`-`e3q`, Galaxy S/A/M/Note/Fold), ASUS (`ASUS_Z01RD`, `ASUS_Z01R_1`, `ASUS_I00*`, ZenFone/ROG), Google Pixel, OnePlus (`CPH*`/`LE*`/`IN*`), Xiaomi/Redmi/POCO (`M2*`/`22*`/`23*`), Vivo (`V2*`), Oppo, Realme, Motorola, Nothing.
     - **iOS:** Apple iPhone / iPad models (`iOS`).
     - **Dedicated Cameras:** Canon (`EOS*`, `PowerShot*`), Sony (`ILCE-*`, `DSC-*`, `ZV-*`), Fujifilm (`X-*`, `GFX*`, `FinePix*`), Nikon (`D*`, `Z*`, `COOLPIX*`), Panasonic/Lumix, Olympus, Leica (`Camera`).
     - **Action Cams / Drones:** GoPro, Insta360, DJI (`Action_Cam` / `Drone`).
     - **PC / Desktop:** Windows Snipping Tool / ShareX / Greenshot / macOS Screen Capture (`PC`).
3. **Layer 3 — Camera App / Editor Blocklist (Anti-False-Positive Guard!):**
   - Explicitly recognize photo/filter/editing apps (e.g., `1998 Cam`, `Huji Cam`, `B612`, `Snow`, `Snapseed`, `Lightroom`, `VSCO`, `PicsArt`, `Canva`, `Photoshop`, `Instagram`, `WhatsApp`, `Snapchat`, `Remini`, `Prisma`, `GCam`/`AGC`) so an app name in EXIF `Software` or `Model` is NEVER treated as a hardware camera unless no real hardware exists—in which case preserve the app tag separately (`capture_app`) and classify platform cleanly as `Other` (or inherit true hardware Make/Model if present in other tags or ancestor device folder).
4. **Layer 4 — Strict Validated Folder Heuristics (No Junk Prefixes):**
   - Only infer device from an ancestor folder name if it matches an explicit allowlisted hardware pattern (e.g., `iPhone 15`, `EOS_DIGITAL`, `FUJIFILM`, `Pixel 8`, `GoPro`)—NEVER grab arbitrary folder names like `264 ILCE-3000` raw without extracting the matched hardware token (`ILCE-3000` -> `Sony ILCE-3000`)!
5. **Layer 5 — Optional Metadata-Only AI Device Resolver (`ai_enricher.py`):**
   - Add a fast **"Identify Unknown / Raw Devices with AI"** action inside the new **Devices** tab that sends ONLY the **unique distinct device strings** (e.g., 15–40 raw strings + sample EXIF Make/Model/Software/Lens + sample parent folder names—just 1 single cheap text API call, ZERO images!) to Gemini and returns structured suggestions: `{raw_device, canonical_name, platform_category, is_app_not_hardware, confidence, reason}`.
   - User reviews and approves suggestions before applying (never silently overwrites).

---

## 2. New Dedicated `Devices` Tab in Sidebar (`src/ui/views/devices_view.py`, `main_window.py`, `database.py`)

Add a new **Devices** tab in the sidebar (between **Library Catalog** and **Duplicates**) powered by async SQLite queries (zero UI freeze):

1. **Schema v7 Additions (`database.py`):**
   - Add `device_platform TEXT` (`Android`, `iOS`, `Camera`, `PC`, `Action_Cam`, `Drone`, `Other`) and `capture_app TEXT` to `files` (backfilled non-destructively during v7 migration using the upgraded multi-layer detector!).
   - Create a `device_aliases` table (`raw_key TEXT PRIMARY KEY, display_name TEXT NOT NULL, platform TEXT NOT NULL, updated_at TEXT`) so user renames/merges persist permanently and automatically apply to all future scans!
2. **Devices Table & Controls (`devices_view.py`):**
   - Columns: `Device Name | Platform | Files | Unique Size | Detection Source | Sample Raw Tags | Status`.
   - Filter bar: search devices, filter by Platform (`All`, `Android`, `iOS`, `Camera`, `PC`, `Other`), toggle `Show Unknown / Raw Codes Only`.
   - **Actions:**
     - **Re-detect Devices (Local Rules, Instant):** Re-runs the 5-layer local detector across all existing SQLite metadata (no disk re-read!) respecting saved `device_aliases`.
     - **Resolve Unknown Devices with AI (1 Batch Call):** Sends only distinct unknown/messy device rows (text metadata only) to Gemini and opens a clean review dialog to approve suggested names & platforms.
     - **Rename / Merge Selected Devices:** Select 1 device to rename/change platform, OR multi-select 2+ devices (e.g., `ASUS_Z01R_1` + `ASUS_Z01RD`) to **Merge** into one clean name (`ASUS ZenFone 5Z`) and platform (`Android`).
   - **What Rename / Merge Updates:**
     - Saves rule to `device_aliases` (so future imports auto-normalize).
     - Updates `device_name`, `device_platform`, and `planned_export_path` across all matching records in SQLite + FTS5 index.
     - Displays a clear prompt/banner if matching files have **already been exported** to a destination folder: *"1,260 exported files in H:\Media can be updated to the new device name & filename — Open Preview & Export -> Rearrange Existing Destination."*

---

## 3. Folder Structure Upgrades: Add Month Variant + Separate Platform Subfolder Dropdown (`strategies.py`, `export_view.py`, `config.py`)

1. **Add New Preset to `Folder layout` Dropdown (Keep ALL existing presets untouched!):**
   - Append **`bucket_device_year_month`** — `Bucket -> Device -> Year -> Month (Camera_Roll / Device / YYYY / MM - MonthName)`:
     - `Camera_Roll/{Device}/{YYYY}/{MM - MonthName}/`
     - `RAW/{Device}/{YYYY}/{MM - MonthName}/`
     - `Screenshots/{Device}/{YYYY}/{MM - MonthName}/`
     - `Social_Apps/{YYYY}/{MM - MonthName}/`
     - `Unsorted_NoDate/`
2. **Add Separate `Device Platform Subfolder` Dropdown in `Preview & Export` (`export_view.py`, `strategies.py`, `config.py`):**
   - Add a clean dropdown right beside/below `Folder layout`:
     - Label: `Device grouping:`
     - Options:
       1. `Direct to Device (No platform folder)` *(default — preserves existing paths)*
       2. `Group by Platform (Android / iOS / Camera / PC)`
   - When **`Group by Platform`** is selected on any device-based folder strategy (`bucket_device_year`, `bucket_device_year_month`, `device_year_month`, etc.), insert the device's platform folder **between the bucket (`Camera_Roll` / `RAW` / `Screenshots` / `Videos`) and the `Device` folder**:
     - Example (Year): `Camera_Roll/Android/ASUS_ZenFone_5Z/2023/`
     - Example (Year + Month): `Camera_Roll/Camera/Canon_EOS_1300D/2023/11 - November/`
     - Example (iOS): `Camera_Roll/iOS/Apple_iPhone_8/2022/05 - May/`
     - Example (PC): `Screenshots/PC/WindowsPC/2026/12 - December/`
   - Add a clear plain-English hover tooltip explaining how this dropdown inserts `Android`, `iOS`, `Camera`, `PC`, etc. between the top bucket and device folder.

---

## 4. Safe In-Place Destination Rearrange & Rename Engine (`core/rearranger.py`, `export_view.py`, `database.py`)

Implement a rock-solid, fast **Rearrange Existing Destination** workflow so the user can switch folder layouts, toggle Platform grouping, or rename/merge devices **after** exporting 200+ GiB — without re-copying a single byte from source folders:

1. **How It Works (Same-Drive Atomic Moves = Seconds, Not Hours):**
   - Inspects verified exported records in `export_items` (matching the selected Destination folder root, e.g., `H:\Media`) where the current exported file **exists live on disk**.
   - Recomputes each exported file's **New Target Path & Filename** using the currently selected `Folder layout`, `Device grouping`, `Filename format`, and latest `device_name`/`device_platform`/`is_screenshot` from SQLite.
   - Detects every file where `current_dest_path != new_dest_path` (including renamed device prefixes in filenames AND moved folder locations).
2. **Mandatory Safety Guards:**
   - **Dry-Run Rearrange Preview First:** Clicking **"Preview Rearrange Destination"** builds and displays a clear plan (`X files to move/rename · Y unchanged · Z missing on disk · 0 collisions`) inside the **Folder Tree Preview** and **Flat File Table** (`Current Path -> New Path`).
   - **Collision & Swap Protection:** Resolves filename collisions cleanly (`_01`, `_02`) and handles case-only Windows renames or A->B->A swaps via a temporary intermediate name so zero files are ever overwritten.
   - **Companion `.xmp` Sidecars Included:** If a file has a companion `.xmp` sidecar (`sidecar_path`), move/rename the `.xmp` right alongside the media file and update `sidecar_path` in SQLite.
   - **Optional Destination Metadata Update:** If a file's `device_name` changed via Rename/Merge, optionally keep `XMP-xmpMM:PreservedFileName` untouched (always preserving the true original source filename!) and update `XPKeywords` if opted in.
   - **Win32 Timestamp Preservation:** Capture the destination file's current Windows `CreationTime`, `LastWriteTime`, `LastAccessTime` before move/rename and restore them afterward so OS dates never shift.
   - **Atomic SQLite Update + Empty Folder Cleanup:** Update `export_items.dest_path` & `sidecar_path` in SQLite per completed batch (resumable if cancelled midway!), log every move in a new `rearrange_logs` table, and safely remove now-empty old subdirectories inside the destination root (never deleting the destination root itself or any non-empty folder).
3. **UI Integration (`export_view.py`):**
   - Add a clean button next to `Copy Files to Destination`: **`Rearrange Exported Files...`** (with plain-English tooltip: *"Instantly reorganize and rename files already copied to your destination folder to match the new folder layout, platform grouping, or renamed devices — without re-copying from sources."*).
   - Runs on a GC-safe background worker with throttled progress (`X / Y moved`), instant Cancel support, and explicit confirmation summary before moving files.

---

## 5. Permanent Dedup Memory When Source Folders Are Removed or Deleted (`scanner.py`, `hasher.py`, `database.py`, `scan_view.py`)

Ensure the user can safely delete old source folders from disk (or remove them from **Scan & Sources**) and add brand-new source folders later while retaining **100% of past metadata & exact deduplication**:

1. **Schema v7 Source Archival (`database.py`):**
   - Add `is_archived INTEGER DEFAULT 0` and `archived_at TEXT` to `source_folders` (and `source_missing INTEGER DEFAULT 0` on `files`).
   - When the user clicks **Remove Selected** in **Scan & Sources**, present a clear 2-choice dialog (defaulting to the safe option):
     - **Archive & Remove from Active Scans (Recommended):** Removes the folder from future scans, but **KEEPS** all its file hashes, metadata, AI records, and export history in SQLite so future scans still recognize and skip duplicates!
     - **Remove & Delete Unexported Catalog Records:** Only removes unexported records from that source (never deletes `export_items` history or files on disk).
2. **Missing Source Folder Resilience (`scanner.py`):**
   - If an enabled source folder no longer exists on disk (e.g., deleted or unplugged drive), log a clear non-fatal warning (`Source folder offline/deleted — keeping existing catalog & dedup records intact`), mark `source_missing = 1`, and NEVER purge its hashes from the DB.
3. **Cross-History Deduplication (`hasher.py`, `exporter.py`):**
   - When new source folders are scanned in the future, 2-stage BLAKE3 deduplication MUST check against ALL historical cataloged hashes AND `export_items` (`verified_copy_hash_match = 1`).
   - If a newly scanned file matches an already-exported hash (even if its original source folder was deleted!), mark it as `Already Exported (Duplicate of Historical Archive)` and skip copying it again during export.
   - Add a subtle toggle/indicator in **Scan & Sources** (`View Archived Sources`) so users can see how many historical hashes remain protected for dedup.

---

## 6. Automated Tests, Benchmark & Rebuilt Windows Executable

Add/expand pytest tests covering EVERY new feature:
1. `test_device_recognition_and_tab.py`:
   - Prove `ASUS_Z01RD` & `ASUS_Z01R_1` normalize to `ASUS ZenFone 5Z` (`Android`), `264 ILCE-3000` normalizes to `Sony ILCE-3000` (`Camera`), `Apple iPhone 8` -> `iOS`, Windows Snipping Tool -> `PC`, and `1998 Cam` is flagged as an app (`capture_app`), not a false-positive hardware camera.
   - Test merging 2 devices in `device_aliases` updates all matching SQLite rows, FTS5 index, and persists across new scans.
   - Test mocked metadata-only AI device resolver sends ONLY distinct raw device strings (ZERO image files opened).
2. `test_folder_strategies.py`:
   - Confirm ALL existing presets remain untouched and `bucket_device_year_month` is added.
   - Test `Device grouping = Group by Platform` inserts `Android`, `iOS`, `Camera`, `PC` directly between `Camera_Roll`/`RAW`/`Screenshots` and `{Device}` across both Year and Year+Month layouts.
3. `test_destination_rearranger.py`:
   - Export synthetic files (including RAW + `.xmp` sidecar and renamed device files), change layout to `bucket_device_year_month` + `Group by Platform` + rename a device, run **Dry-Run Rearrange** + **Execute Rearrange**, and assert:
     - Files moved to exact new nested paths & updated filenames on disk.
     - Companion `.xmp` sidecar moved and renamed alongside its media file.
     - Original Win32 `CreationTime` and `LastWriteTime` remained intact after rearrange.
     - `export_items.dest_path` updated in SQLite and old empty folders cleaned up.
     - Case-only rename & collision (`_01`) handled without data loss; cancellation midway leaves consistent state.
4. `test_persistent_dedup_after_source_delete.py`:
   - Scan Source A -> Export to Dest -> Remove/archive Source A AND physically delete Source A from disk -> Add Source B containing identical copies + 1 brand-new file -> Scan & Build Export Plan -> Assert identical files are recognized as already-exported duplicates (skipped!) and ONLY the 1 brand-new file is planned for export.
5. `test_ui_interactions.py`:
   - Verify the new **Devices** tab renders asynchronously in Light & Dark themes, supports rename/merge dialog, and **Preview & Export** renders the new `Device grouping` dropdown and `Rearrange Exported Files...` button with non-empty plain-English tooltips.
   - Verify `v6 -> v7` migration is 100% non-destructive on a populated v6 DB.

Run `python -m pytest -v`, `python -m ruff check src tests`, rebuild via `build.bat`, run `dist\MediaVault\MediaVault.exe --self-test` (confirm `schema_version: 7`, `status: "ok"`), and update `docs/PLAN.md` and `docs/DECISIONS.md`.
