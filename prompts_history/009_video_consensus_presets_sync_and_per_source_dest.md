# Iteration 009: Deep Video & Folder-Consensus Device Engine, Preset/Asset Junk Cleanup, Destination Sync & Per-Source Destinations

First, save this prompt verbatim as `prompts_history/009_video_consensus_presets_sync_and_per_source_dest.md` and update `prompts_history/README.md`.

CRITICAL DATA PRESERVATION RULE: The user has 42,000+ indexed files in `mediavault.db` (schema v7) and ~206 GiB already exported to `H:\Media`.
- Schema migration `v7 -> v8` MUST be 100% additive and non-destructive.
- All new device detection, preset junk detection, and destination sync features MUST work directly on existing SQLite metadata (`media_raw_metadata` + `media_metadata` + `files` + `export_items`) without forcing a full disk rescan or 206 GiB re-copy.

---

## 1. Deep Video Device Identification & Downloaded-Video Classification (`device_detector.py`, `metadata.py`, `strategies.py`, `formats.py`)

Significantly reduce the `Unknown` device bucket (currently 62–93 GiB of mostly videos) using metadata already stored in `media_raw_metadata` + `media_metadata`:

1. **Deep Video Container & Stream Device Parsing (`device_detector.py`):**
   - Inspect QuickTime/MP4/MOV/M4V/MTS/AVI/MKV raw tags inside `media_raw_metadata`:
     - `QuickTime:Make`, `QuickTime:Model`, `QuickTime:AndroidManufacturer`, `QuickTime:AndroidModel`, `QuickTime:CameraModelName`, `QuickTime:VendorID` (`appl` -> Apple iOS hint, `Canon`, `Sony`, `GoPro`, `DJI`, `Samsung`), `QuickTime:CompressorName` / `HandlerDescription` (e.g., `Apple Video Media Handler`, `Core Media Video`, `Sony`, `GoPro`), `QuickTime:Software`, `XMP:CreatorTool`, `ffprobe` tags (`com.apple.quicktime.make`, `com.apple.quicktime.model`, `com.android.manufacturer`, `com.android.model`, `com.samsung.android.*`, `com.xiaomi.*`, `encoder`).
   - Add strict, high-confidence camera video filename signatures (ONLY when hardware metadata is absent):
     - `MVI_XXXX.MP4`/`.MOV` -> Canon camera hint (refined by folder consensus when available)
     - `PXL_YYYYMMDD_*.mp4` -> Google Pixel (`Android`)
     - `GX01XXXX.MP4` / `GH01XXXX.MP4` / `GOPRXXXX.MP4` -> GoPro (`Action_Cam`)
     - `DJI_XXXX.MP4`/`.MOV` -> DJI (`Drone`)
     - `VID_YYYYMMDD_*.mp4` / `YYYYMMDD_HHMMSS.mp4` -> check QuickTime/Android/Samsung tags + folder consensus
     - `VID-YYYYMMDD-WAXXXX.mp4` -> WhatsApp (`is_social_media = 1`, bucket `Social_Apps`, NOT `Unknown` camera!)
     - `Screen_Recording*` / `screen-*.mp4` / `SVID_*` / `RPReplay_*` -> Screen recording (`is_screenshot = 1`, platform `iOS`/`Android`/`PC`, bucket `Screenshots`).
2. **Downloaded Movies & Non-Camera Clips Detection (`formats.py`, `device_detector.py`, `strategies.py`):**
   - Add `is_downloaded_video INTEGER DEFAULT 0` (schema v8) for videos that have **NO camera/phone hardware metadata** AND match strong non-camera indicators:
     - Containers rarely shot by consumer cameras (`.mkv`, `.flv`, `.wmv`) without camera tags, OR
     - Release/download naming tokens (`1080p`, `720p`, `2160p`, `4k`, `bluray`, `brrip`, `web-dl`, `webrip`, `hdrip`, `x264`, `x265`, `hevc`, `aac`, `dual audio`, `hindi`, `yify`, `rarbg`, `esub`, `s01e01`, `episode`, `movie`, `trailer`, `youtube`, `ytdl`), OR
     - Long duration (`>= 25 minutes`) with encoder tags like `Lavf`, `HandBrake`, `mkvmerge`, `FFmpeg` and zero camera tags.
   - Route `is_downloaded_video = 1` cleanly into a `Downloaded_Videos/` bucket (with optional `YYYY/` subfolder) and set `device_name = 'Downloaded_Media'` / `device_platform = 'Other'` so movies/downloaded clips stop polluting `Camera_Roll/Unknown`.

---

## 2. Safe Parent-Folder + Sibling/Subfolder Consensus Inference (`device_detector.py`, `database.py`, `devices_view.py`)

Implement a **strictly fallback-only** (ONLY runs when Layers 1–3 return `Unknown` AND item is NOT social media, screenshot, or downloaded video) contextual device inference engine operating purely on SQLite paths & already-identified sibling records:

1. **Step A — Ancestor Folder Device Extraction:**
   - Walk ancestor folder names up to the source root (including the source folder name itself, e.g., `2025 IPHONE 15 MAY-NOV`, `EOS_DIGITAL`, `FUJIFILM`, `959_FUJI`, `Pixel 5`, `Canon M200`).
   - Extract ONLY allowlisted hardware device tokens (never raw garbage folder names) and normalize via the Layer 2 registry + `device_aliases`. Record `device_source = 'folder_ancestor'`.
2. **Step B — Same-Folder & Subtree Consensus (Folder Dominance Rule):**
   - If Step A still yields `Unknown`, inspect all OTHER files in SQLite sharing the **exact same parent folder** (and if fewer than 3 identified files exist in the exact folder, expand once to immediate child subfolders or sibling camera subfolders like `DCIM/100CANON`, `PRIVATE/AVCHD/BDMV/STREAM`, `CLIP`, `THMBNL`):
   - **Strict Anti-False-Positive Guards (ALL must pass):**
     1. Exclude mixed/generic directories from consensus propagation (`WhatsApp`, `Telegram`, `Downloads`, `Pictures`, `Desktop`, `Screenshots`, `Backup`, `Misc`, `Shared`, `All`, `Instagram`, `Snapchat`, `Facebook`).
     2. Require at least **`>= 3` authoritatively identified files** (from `metadata` or `alias`, NOT inferred) in that folder/subtree (or `>= 2` if total files in the folder `<= 5`).
     3. Require **Dominance `>= 80%`**: a single canonical hardware device must represent at least 80% of all authoritatively identified files in that folder/subtree.
     4. Optional **Same-Folder Timestamp Proximity Boost**: if an `Unknown` video/photo sits in the same folder within `+/- 15 minutes` of an authoritatively identified photo/video (and shares compatible naming/manufacturer prefix like `MVI_`/`IMG_` or `DSCF` or `C00`), inherit that device with `device_source = 'folder_time_proximity'`.
   - Record `device_source = 'folder_consensus'` (or `'folder_time_proximity'`) so the user can always verify how it was inferred.
3. **Wire into `Devices` Tab (`devices_view.py`):**
   - Clicking **Re-detect Devices (Local Rules, Instant)** runs the full upgraded pipeline (Deep Video Tags -> Downloaded Video Check -> Ancestor Folder -> Sibling/Subtree Consensus -> Saved Aliases) across the existing SQLite database in seconds, showing a clear summary toast/dialog: e.g., *"Resolved 1,840 previously Unknown files (1,210 via video tags, 490 via folder consensus, 140 classified as Downloaded Videos)."*
   - Add a **"Inspect Unknown Files"** action (or double-clicking any row in `Devices` opens **Library Catalog** pre-filtered to that exact device, e.g., `Unknown`, so the user can inspect remaining unknowns immediately).

---

## 3. Photoshop / Lightroom Preset & `.dng` Editing-Asset Junk Detection (`junk_filter.py`, `catalog_view.py`, `database.py`)

1. **Smart Preset & Design-Asset Detector (Zero False Positives on Real Camera RAWs):**
   - Add a dedicated detector in `junk_filter.py` flagging editing presets & non-personal design assets with `is_junk = 1` and `junk_reason = 'editing_preset_or_asset'`:
     - **Lightroom Mobile `.dng` Presets:** Flag a `.dng` file as a preset ONLY when:
       - Its filename or an ancestor folder matches explicit preset tokens (`preset`, `presets`, `lr preset`, `lightroom preset`, `mobile preset`, `filter pack`, `dng preset`, `tone pack`), **OR**
       - It lacks real camera optical metadata (`Make`, `Model`, `ExposureTime`, `FNumber`, `ISO`) AND carries Adobe/Lightroom/Photoshop software tags (`Adobe Photoshop`, `Adobe Lightroom`, `DNG Converter`) with small file size (`< 3 MiB`) or tiny/sample dimensions.
       - **Hard Camera RAW Guard:** NEVER flag a `.dng` that has genuine camera `Make` + `Model` + `ExposureTime` + `ISO` (unless its ancestor folder literally contains `Lightroom Presets` / `DNG Presets` AND the user has preset detection enabled).
     - **Photoshop & Editing Asset Packs:** Flag non-photo editing assets/packs: `.psd`, `.psb`, `.lrtemplate`, `.xmp` (standalone orphan preset files in preset folders), `.cube`, `.3dl`, `.abr`, `.atn`, `.pat`, `.asl`, plus images/PNGs inside explicit asset folders (`Photoshop Presets`, `Lightroom Presets`, `Overlays`, `Mockups`, `Textures`, `Brushes`, `LUTs`, `Design Assets`, `Icon Pack`, `UI Kit`, `Templates`).
   - Add a toggle in Settings/Scan: `Detect Lightroom/Photoshop presets & editing assets as junk` (default **ON**).
   - Ensure **Re-check Junk & Screenshot Rules (Instant)** in **Library Catalog** runs this detector across all existing SQLite rows immediately without re-scanning disk!
   - Add a quick filter option in **Library Catalog**'s junk dropdown: `Presets & Assets only` (alongside `Hide junk`, `Junk only`, `All including junk`) so the user can review every detected preset and click **Not Junk** on anything they want to keep.

---

## 4. Upgrade Destination Rearrange into Full "Sync Catalog Changes to Destination" (`rearranger.py`, `export_view.py`, `database.py`)

When the user updates classifications in **Library Catalog** or **Devices** (marking Lightroom `.dng` presets as Junk, fixing `Unknown` devices, switching layout/platform grouping, or un-junking a rescued photo), they should be able to **sync those changes to `H:\Media` cleanly in one workflow**:

1. **Extend `rearranger.py` (`build_sync_plan` & `execute_sync_plan`):**
   - Inspects verified `export_items` for the selected destination root alongside current SQLite state, categorizing exact pending changes into 3 clear buckets:
     1. **Move / Rename:** Exported files whose target folder or filename changed (e.g., `Unknown` -> `Canon EOS M200`, `Downloaded_Videos`, or `Group by Platform`). Uses existing atomic `os.replace()` + `.mvswap_*` + companion `.xmp` move + Win32 timestamp preservation.
     2. **Remove Newly-Marked Junk from Destination (Recycle Bin ONLY):** Exported files currently on disk in the destination whose catalog record is now marked `is_junk = 1` (such as newly detected Lightroom `.dng` presets or Photoshop assets).
        - **Safety Rule:** Move destination copy (and its companion `.xmp` sidecar if present) strictly to the **Windows Recycle Bin** via `core/trash.py` (NEVER `os.remove()` and NEVER touch source files!), update `export_items.status = 'removed_junk'`, and prune now-empty destination folders.
        - Controlled by an explicit checkbox in the sync confirmation dialog: `Move newly-marked junk files in destination to Recycle Bin (X files · Y MiB)` (checked by default when junk removals exist, clearly showing exact file list in the preview table!).
     3. **Newly Eligible Files to Copy (Summary Count):** If the user un-junked files (e.g., clicked `Not Junk` on rescued photos) that aren't exported yet, show a clear count (`Z unexported unique files ready to copy via "Copy Files to Destination"`).
2. **UI in `Preview & Export` (`export_view.py`):**
   - Rename `Rearrange Exported Files...` to **`Sync & Rearrange Destination...`** (with plain-English tooltip explaining it applies renamed devices, folder layout changes, and moves newly-marked junk out of the destination into Recycle Bin—without re-copying unchanged files).
   - Display exact action badges (`MOVE`, `RENAME`, `RECYCLE JUNK`, `UNCHANGED`) in the Flat File Table and Folder Tree Preview before asking for confirmation.

---

## 5. Per-Source Custom Destination + Per-Destination Deduplication (`database.py`, `scan_view.py`, `exporter.py`, `export_view.py`, `catalog_view.py`)

Implement clean, non-breaking support for separate destinations per source folder (e.g., keeping a sister's media in `H:\Sister_Media` while keeping the user's media in `H:\Media`, with everything still visible in the single unified **Library Catalog**):

1. **Additive Schema v8 (`database.py`):**
   - Add `custom_destination TEXT DEFAULT NULL` to `source_folders` (`NULL` = uses the global default destination in **Preview & Export**).
   - Add index on `export_items(dest_root, blake3_hash, verified_copy_hash_match)` (backfilling `dest_root` from existing `export_runs.dest_root` / `dest_path` non-destructively so all existing `H:\Media` exports stay recognized!).
2. **`Scan & Sources` UI (`scan_view.py`):**
   - Add a **`Destination`** column to the source folders table showing `Default (Global)` or the custom folder path (e.g., `H:\Sister_Media`).
   - Add a **`Set Custom Destination...`** button (and `Reset to Default` option) allowing the user to assign or clear a custom destination for any selected source folder(s) via native folder picker.
3. **Per-Destination Deduplication (`exporter.py`, `hasher.py`, `export_view.py`):**
   - **Rule:** Global catalog still tracks exact `blake3_hash` matches across all sources, **but** when building an export plan or exporting to a destination root `D`:
     - Select only files belonging to sources mapped to destination `D`.
     - Deduplicate exact `blake3_hash` **within destination `D`** (and against historical `export_items` already verified inside destination `D`!).
     - Therefore, if a shared family photo exists in BOTH your source (`H:\Media`) and your sister's source (`H:\Sister_Media`), **each destination receives its own unique copy** while duplicates *within* `H:\Sister_Media` are still cleanly eliminated!
   - In **Preview & Export**, add a clean **`Export target:`** dropdown at the top:
     - `Default Destination (H:\Media) — X source(s)`
     - One entry per configured custom destination (e.g., `Custom: H:\Sister_Media — 1 source(s)`)
     - Switching the `Export target` updates the destination path box, dry-run preview, copy export, and **Sync & Rearrange Destination** strictly for that target!
   - In **Library Catalog**, add a compact `Destination` filter dropdown (`All Destinations` | `Default` | `<custom destinations>`) so you can browse everything together OR filter to just one person's library.

---

## 6. UI Layout & Status Polish (Spotted in Screenshots)

1. **`Preview & Export` (`export_view.py`):**
   - Fix the squished `Filename format:` text box (currently clipped to `orig}`) by putting `Folder layout:` and `Device grouping:` on Row 1 and `Filename format:` (with a sensible minimum width >= 260px) on Row 2 (alongside the new `Export target:` row cleanly spaced above).
2. **`Devices` Tab (`devices_view.py`):**
   - Fix clipped `Detection Source` column header width (`resizeSections` / generous minimum section widths).
   - Fix status label staying stuck on `"Starting Resolve Devices with AI..."` after the job completes—always update it to `"Resolve Devices with AI complete (X resolved)"` / `"No unknown devices to resolve"` / `"Cancelled"` on worker completion.

---

## 7. Automated Tests & Rebuilt Windows Executable

Add/expand pytest tests verifying EVERY new feature:
1. `test_video_and_folder_consensus.py`:
   - Test deep QuickTime/ffprobe video tag detection (`com.apple.quicktime.model`, `com.android.model`, `VendorID`, `PXL_*`, `DJI_*`, `GOPR*`) resolving previously `Unknown` videos.
   - Test Downloaded Video detection (`.mkv`, `1080p.WEB-DL`, long `Lavf` video -> `Downloaded_Videos/`).
   - Test Folder Consensus: 4 `Canon EOS M200` JPGs + 1 `Unknown` `MVI_0001.MP4` in the same folder -> MP4 inherits `Canon EOS M200` (`folder_consensus`); mixed folder with 2 iPhone + 2 Pixel + 1 Unknown -> stays `Unknown` (NO false positive!); `WhatsApp` folder -> NEVER runs consensus propagation.
2. `test_preset_junk_and_dest_sync.py`:
   - Test Lightroom `.dng` preset (in `Lightroom Presets/` or Adobe software with no camera EXIF) flagged as `editing_preset_or_asset`, while a genuine camera `.dng` with `Make`/`Model`/`ExposureTime`/`ISO` stays `is_junk = 0`.
   - Test **Sync & Rearrange Destination**: verifies both atomic move/rename of updated devices AND moving newly-marked junk (`.dng` preset + `.xmp` sidecar) out of the destination to mocked Recycle Bin while leaving source files 100% untouched.
3. `test_per_source_destination_dedup.py`:
   - Configure Source A (`Default -> Dest_Main`) and Source B (`Custom -> Dest_Sister`) containing 1 **shared identical family photo** + 2 internal duplicates in Source B + 1 unique photo in Source A.
   - Assert unified Library Catalog sees all files (and filters cleanly by destination), AND exporting to `Dest_Main` vs `Dest_Sister` gives **BOTH** destinations a copy of the shared family photo while deduplicating internal duplicates within each destination independently!
4. `test_ui_interactions.py`:
   - Verify non-destructive `v7 -> v8` migration on a populated v7 DB.
   - Verify `Filename format` input has `minimumWidth() >= 220`, `Devices` status text updates cleanly after AI resolve, and double-clicking a device opens filtered **Library Catalog**.

Run `python -m pytest -v`, `python -m ruff check src tests`, rebuild via `build.bat`, run `dist\MediaVault\MediaVault.exe --self-test` (confirm `schema_version: 8`, `status: "ok"`), and update `docs/PLAN.md` and `docs/DECISIONS.md`.
