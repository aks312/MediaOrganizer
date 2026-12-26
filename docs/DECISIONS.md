# Architecture Decision Records (ADRs)

## ADR-001: Desktop Tech Stack (Python 3.12+/3.13 + PySide6 + SQLite WAL)

- **Status:** Accepted
- **Context:** MediaVault needs a clean, modern Windows desktop GUI with native responsiveness, rich tables/image previews, strong ecosystem support for EXIF/video/perceptual hashing/AI, and zero-Python end-user installation.
- **Decision:** Use **Python 3.12+ (compatible with 3.13)**, **PySide6 (Qt6)** for GUI and background workers (`QThreadPool`), **SQLite3** in `WAL` mode for local cataloging, and **PyInstaller (`--onedir`) + Inno Setup 6** for Windows distribution.
- **Consequences:**
  - Fast development and rich Python imaging/metadata libraries (`Pillow`, `pillow-heif`, `ImageHash`, `blake3`, `google-genai`).
  - `PySide6` delivers native look, high-DPI scaling, QSS light/dark themes, and virtualized `QAbstractTableModel` views capable of browsing tens of thousands of media records.
  - `--onedir` PyInstaller builds start much faster and avoid antivirus false positives common with `--onefile` self-extractors.

## ADR-002: Project Root Structure & Core/Plugin Modularity

- **Status:** Accepted
- **Context:** The initial specification shows a `mediavault/` tree with strict separation between `src/core/` and `src/plugins/media/`. The workspace root is `MediaOrganizer/`.
- **Decision:** Place the project layout directly inside the workspace root (`docs/`, `prompts_history/`, `bin/`, `src/core/`, `src/plugins/media/`, `src/ui/`, `tests/`, `build.bat`, `installer.iss`) rather than adding a redundant nested `mediavault/` subfolder, while keeping the package/product name **MediaVault**.
- **Consequences:**
  - Clean repository root compatible with standard Python tooling (`pyproject.toml`, `pytest`, `ruff`).
  - `src/core/` has zero dependencies on `src/plugins/` or `src/ui/`, allowing a future Document/General File Organizer plugin (`src/plugins/documents/`) to plug into the exact same scanner, hasher, DB, exporter, timestamp, and UI infrastructure.

## ADR-003: Two-Stage Cryptographic + Optional Perceptual Deduplication

- **Status:** Accepted
- **Context:** Hashing hundreds of gigabytes of photos/videos naively wastes disk I/O on uniquely sized files, while cryptographic hashes alone miss resized, re-saved, or screenshot duplicates.
- **Decision:**
  - **Exact duplicates:** 3-filter / 2-hash-stage pipeline:
    1. Group by exact `file_size` (0 bytes hashed for unique sizes).
    2. Compute **partial BLAKE3 hash** (first 64 KiB + last 64 KiB + file size domain separator) for same-size candidates. (Files <= 128 KiB skip directly to full hash.)
    3. Compute **full streaming BLAKE3 hash** (1 MiB chunks) only for partial-hash collisions.
  - **Near-duplicates (optional):** Compute 64-bit `dHash` and `pHash` via `ImageHash` (with `pillow-heif` for HEIC/HEIF and optional `ffmpeg` keyframe extraction for videos), clustering within a configurable Hamming distance threshold (default `<= 6`) using Union-Find.
- **Consequences:**
  - Orders-of-magnitude faster exact dedup on large archives.
  - `blake3` provides cryptographic collision resistance at multi-GB/s throughput.
  - Exact duplicates and visual near-duplicates are tracked distinctly (`dedup_groups.group_type = 'exact' | 'near'`).

## ADR-004: Persistent ExifTool + ffprobe + Graceful Fallback

- **Status:** Accepted
- **Context:** Spawning `exiftool.exe` once per file takes ~100–300 ms per launch on Windows (hours for 100k photos). In addition, developers or fresh installs may not yet have `exiftool.exe` staged in `/bin`.
- **Decision:**
  - Wrap `exiftool.exe` using persistent `-stay_open True -@ -` mode with `-json -n -G1 -struct -charset filename=UTF8` and a `threading.Lock`, auto-detecting `bin/exiftool.exe` (both dev and PyInstaller frozen `_MEIPASS`/app dir) before falling back to `PATH`.
  - Pair with `ffprobe.exe` (`-v quiet -print_format json -show_format -show_streams`) for accurate video stream metadata (codec, duration, frame rate, creation time, GPS/rotation tags).
  - If `exiftool.exe` is unavailable, fall back gracefully to `Pillow` + `pillow-heif` + `piexif` for images while surfacing a clear warning badge on Dashboard and Settings indicating reduced RAW/maker-note fidelity.
- **Consequences:**
  - High throughput (~10–50x faster than per-file spawning) when ExifTool is present.
  - Application remains functional and testable out of the box even before portable `exiftool.exe` is bundled.

## ADR-005: XMP Sidecar & Destination-Only Metadata Strategy

- **Status:** Accepted
- **Context:** Source folders must remain strictly read-only, and rewriting large RAW/video binaries carries corruption risk and slows exports.
- **Decision:**
  - Store all resolved metadata, screenshot classifications, device normalization, perceptual hashes, and AI enrichment inside SQLite first.
  - During export, optionally write **destination-only XMP sidecar files** (`<filename>.xmp` containing Dublin Core title/description/subjects, `exif:DateTimeOriginal`, `xmp:Rating`/keywords, and MediaVault provenance fields).
  - Sidecars are generated in pure Python XML (safe escaping, zero external tool risk), and optional ExifTool XMP-embedding into destination copies can be invoked when ExifTool is available and explicitly requested.
- **Consequences:**
  - Zero risk of corrupting originals or RAW camera files.
  - Full compatibility with Lightroom, Darktable, digiKam, and Windows Photo tools via industry-standard XMP sidecars.

## ADR-006: AI Token Optimization & Cost Controls (Gemini)

- **Status:** Accepted
- **Context:** Sending full-resolution 12–50 MP images or entire video files to cloud Vision LLMs is slow, expensive, and unnecessary for tagging/categorization.
- **Decision:**
  - Use the official `google-genai` SDK defaulting to `gemini-2.5-flash` (user-configurable).
  - Key `ai_enrichment` by `blake3_hash` so duplicate files across folders are analyzed **at most once**.
  - Downscale images in memory to max `768px` longest edge JPEG (`quality=80`) — crisp enough for scene/event/object recognition at minimal token cost.
  - For videos, extract up to 1–3 representative keyframes (via `ffmpeg` when available) rather than uploading full video binaries.
  - Request compact structured JSON (`caption`, `tags`, `category`, `event_label`, `scene_type`, `quality_notes`) using schema/JSON mode, track token counts in SQLite, and display pre-run file/token estimates in the UI before executing.
  - Strictly DB-only: AI enrichment never edits source files or blocks offline workflows.
- **Consequences:**
  - Predictable, low token usage and instant re-use of enrichment results across repeated runs.
  - Complete offline privacy unless the user explicitly enables and runs AI enrichment.

## ADR-007: Weighted Multi-Signal Screenshot Detection

- **Status:** Accepted
- **Context:** Single heuristics (e.g., filename contains `"Screenshot"`) miss renamed screenshots or misclassify DSLR graphics.
- **Decision:** Combine independent weighted signals in `screenshot_detector.py` (configurable threshold, default `0.60`):
  - Folder/path keyword match (`Screenshots`, `Screen Captures`, `Snips`, etc.)
  - Filename pattern match (`Screenshot_...`, `IMG_xxxx.PNG` iOS pattern, `Screen Shot ...`, `Capture...`)
  - Lossless/PNG/WebP format with absent camera EXIF (`Make`/`Model`/`ExposureTime`/`FNumber`)
  - Software/EXIF hints (`Android`, `iOS`, `Windows`, `Snipping Tool`, `ShareX`, `Greenshot`)
  - Exact common phone/tablet/desktop display pixel dimensions & aspect ratios
  - Persist both numeric `screenshot_score` and the JSON signal breakdown so users can audit and override classifications in the UI.
- **Consequences:**
  - Transparent, explainable, and easily tunable detection across Android, iOS, Windows, and macOS archives.

## ADR-008: Windows Credential Storage (`keyring`)

- **Status:** Accepted
- **Context:** Storing Gemini API keys in SQLite or JSON exposes secrets to backups, sync tools, and accidental sharing.
- **Decision:** Store API keys in Windows Credential Manager via `keyring` (`service="MediaVault"`). Fall back to reading `GEMINI_API_KEY` from the process environment or session-only memory if Credential Manager is unavailable.
- **Consequences:**
  - Secrets remain encrypted by OS DPAPI at rest and never appear in the portable catalog database or logs.

## ADR-009: Hardening Pass — Strict 5-Step Export, ExifTool Read Timeouts, Pagination & Bundling (Iteration 002)

- **Status:** Accepted
- **Context:** Iteration 002 audit identified concrete edge cases in pipe-blocking `ExifTool` reads, post-XMP hash verification, cloud placeholder downloads, filename token deduplication, primary-copy scoring, UI memory scaling, and PyInstaller binary duplication.
- **Decision:**
  - **5-Step Export Order & Post-XMP Audit:** Enforce `copy .mvtmp -> verify BLAKE3 -> atomic rename -> XMP PreservedFileName (embedded or sidecar) -> Win32 SetFileTime on dest + sidecar`. Schema v2 adds `verified_copy_hash_match`, `post_xmp_hash`, and `sidecar_path` so embedded XMP writes never cause false hash mismatches. Add pre-flight destination free-space verification and stale `.mvtmp` cleanup.
  - **Standard Naming Rule & `_01` Collisions:** Default to `[screen_]{Device}_{YYYY-MM-DD_HHMMSS}_{OriginalStem}.{ext}` with `screen_` strictly first for screenshots, deduplicated device/date tokens, `Unsorted_NoDate` fallback for invalid/missing dates, max filename length fallback, and zero-padded `_01`/`_02` collision suffixes.
  - **Non-Blocking Persistent ExifTool Timeout:** Replace blocking `stdout.readline()` with a background reader thread + `queue.Queue.get(timeout=...)`, draining stale output only when reusing a live process, and killing/restarting cleanly on timeout or crash.
  - **Cloud Placeholders & Error Tables:** Detect Windows OneDrive/offline placeholder attributes (`FILE_ATTRIBUTE_OFFLINE`, `RECALL_ON_OPEN`, `RECALL_ON_DATA_ACCESS`) and skip with warning by default. Log unreadable/locked/broken-symlink errors to `scan_errors` and isolated Gemini failures to `ai_item_errors`.
  - **Deterministic Primary Selection:** Score exact duplicates by (1) EXIF richness, (2) non-social-app folder path, (3) recognizable camera/device folder, (4) earliest filesystem timestamp, and (5) shortest clean path.
  - **Companion Pairing:** Link both Live Photos (`live:...` still + video) and RAW+JPG pairs (`rawjpg:...`) using deterministic BLAKE3 pair IDs.
  - **Paginated UI & LRU Cache:** Paginate `CatalogView` (default 250 rows/page, excluding heavy raw JSON blobs), load full detail JSON on demand, cap decoded thumbnails via `ThumbnailLruCache(max_items=128)`, propagate manual overrides straight to `export_bucket`/`planned_export_path`, and harden `MainWindow.closeEvent` (`_closing` guard + pool clear + 5s wait).
  - **PyInstaller Single Binary Staging:** Exclude `bin/` from `mediavault.spec` `datas` so large executables (`ffmpeg.exe`, `ffprobe.exe`, `exiftool.exe` + `exiftool_files/`) are copied once to `dist\MediaVault\bin\` by `build.bat` instead of duplicated inside `_internal\bin\`.
  - **Headless `--self-test`:** Provide `MediaVault.exe --self-test` returning exit code `0` and JSON diagnostics for frozen runtime verification.
- **Consequences:**
  - Eliminates silent hangs on corrupt files, prevents cloud hydration storms, bounds GUI memory on large archives, keeps frozen builds ~200 MB smaller, and enables automated verification of the compiled Windows executable.

## ADR-010: Offline Geolocation (ExifTool `-api geolocation`), Lazy Folder Tree Preview & Reset Modes (Iteration 003)

- **Status:** Accepted
- **Context:** Real-world testing on large libraries exposed: Windows Snipping Tool filenames dropping `HHMMSS`, duplicate rows cluttering the Library Catalog, slowness/lack of destination preview visibility, missing offline GPS city/state/country names, need for clean data resets, and 130–180 GB scale requirements (chunked metadata batches, resumable exports, ETA).
- **Decision:**
  - **Built-in Offline Geolocation (Schema v3):** Invoke ExifTool 13.71 with `-api geolocation` inside persistent chunked batches (80 paths/command, automatic single-file fallback if a corrupt file poisons a batch) to resolve `GeolocationCity`/`Subregion`/`Region`/`Country`/`CountryCode` offline with zero internet calls and zero extra Python packages. Prioritize explicit IPTC/XMP `Sub-location` → `GeolocationCity` for `location_place`, persist under `media_metadata` with index `(location_country, location_state, location_city)`, and fall back to IPTC/XMP when ExifTool is absent.
  - **Hybrid Bucket Default & Embedded XMP Policy:** Default folder strategy is `hybrid_bucket` (`Camera_Roll/YYYY/MM - MonthName`, `RAW/YYYY/MM - MonthName`, `Screenshots/YYYY/MM - MonthName`, `Social_Apps/YYYY/MM - MonthName`, `Unsorted_NoDate`). Default XMP mode embeds `PreservedFileName` / tags via ExifTool into safe destination formats and emits `.xmp` sidecars automatically only for unsupported/unsafe containers (`.avi`, `.mkv`, `.webm`, etc.), RAW files when `sidecar_for_raw=True`, or when ExifTool fails/is unavailable.
  - **Unique-Only Catalog Default:** Default `query_catalog`/`count_catalog` to `only_unique=True` with a computed `copy_count` column and `Show duplicate copies` toggle; Dashboard displays both unique exportable media/bytes and total scanned occurrences/reclaimable duplicates.
  - **Lazy Destination Folder Tree Preview:** Build a lightweight `_FolderNodeData` roll-up index (`file_count`, `total_bytes`) and populate child `QTreeWidgetItem` rows lazily on `itemExpanded` so 50,000+ planned items preview instantaneously without exhausting RAM or freezing the UI thread.
  - **Three Scoped Reset Modes:** Expose `clear_export_plans()`, `clear_catalog(keep_ai_cache=...)`, and `factory_reset()` (preserving OS keyring API key by default), guarded against running workers and executing `VACUUM` + full view state reset.
  - **Resumable Export & Throughput ETA:** Skip destination files recorded as verified (`verified_copy_hash_match=1`) in prior runs when size/hash match on disk, and emit byte-level throughput (`MiB/s`) and `ETA` in progress snapshots.
  - **Build Read-Only Attribute Handling:** `build.bat` strips `-R` attributes and clears `build\mediavault` and `dist\MediaVault` before PyInstaller runs because `bin\exiftool_files\` carries Windows read-only directory attributes that cause `shutil.rmtree` `WinError 5` on rebuilds.
- **Consequences:**
  - Zero-network, zero-bloat offline location search (`Pune`, `Paris`, `France`, etc.), instant preview on 180 GB libraries, fewer clutter `.xmp` sidecars, safe resume after interrupted multi-hour exports, and deterministic repeatable Windows builds.

## ADR-011: Worker GC Safety, Instant Subprocess Cancel, Flat-Tree Slash Fix & Metadata-Only Batched AI (Iteration 004)

- **Status:** Accepted
- **Context:** Live testing on 7,221 files (~90 GiB) surfaced four critical production defects: (1) occasional crash / stuck 100% / spinning marquee due to `QRunnable` `autoDelete=True` GC races and missing marquee range reset, (2) slow/hung cancellation waiting on blocking ExifTool/ffprobe subprocesses, (3) all 9,489 files appearing flat directly under `H:/test` because `H:\test\...startswith("H:/test")` failed across mixed Windows slash styles, and (4) privacy/cost concern around uploading images/video keyframes to Gemini instead of metadata only.
- **Decision:**
  - **Crash Logging & GC-Safe Workers:** Enable `faulthandler.enable()` to `logs/crash.log` alongside `sys.excepthook` and `threading.excepthook` (secret-masked). Set `setAutoDelete(False)` on every `TaskWorker`/`ThumbnailWorker`, retain strong references in main-thread sets until `finished` fires, wrap `run()` in `try/except/finally`, and explicitly reset `progress_bar.setRange(0, 100)` on completion, cancellation, or error.
  - **Instant Subprocess Cancellation (`CancellationToken`):** Drop-in replacement for `threading.Event` supporting kill hooks (`terminate_active_subprocesses()`). `ExifToolClient` polls `stdout_queue` in 0.1s slices and kills running processes immediately; `FfprobeClient` tracks its active `Popen` handle so Cancel terminates it in milliseconds. `build_export_plan()` checks cancel every file and emits determinate `current/total` progress.
  - **Path-Normalized Relative Tree Builder:** `build_export_tree_index()` normalizes both `destination_root` and `destination_path` with `os.path.normpath` and computes relative segments via `Path.relative_to()` (with `os.path.normcase` prefix fallback), fixing mixed `H:/test` vs `H:\test` collapse permanently. Default checkboxes set `use_capture_date_for_timestamps=False` and `split_videos=False`.
  - **Strictly Metadata-Only Batched AI (Schema v4):** Remove all image/video reading, resizing, and keyframe extraction from `ai_enricher.py`. Send compact JSON text metadata batches (25–50 items/call) to Gemini and store results in `ai_enrichment` + normalized `ai_tags` (`normalized_device_ai`, `is_screenshot_ai`, `is_junk_ai`).
  - **Destination-Only AI XMP Export:** Add `write_ai_xmp=True` default writing `XMP-xmpMM:PreservedFileName`, `XMP-dc:Description`, `XMP-dc:Subject`, `XMP-iptcExt:Event`, and `XMP-photoshop:City/State/Country` strictly to destination copies without altering `EXIF:DateTimeOriginal`/`CreateDate`/`MediaCreateDate`, and always restoring Win32 `CreationTime`/`LastWriteTime`/`LastAccessTime` afterward.
  - **UI Polish & Device Codenames:** Use single `&` in plain `QLabel` headers (keeping `&&` only on mnemonic widgets), replace crowded checkbox rows with 2-row `QGridLayout`s, and map Android/Samsung/Pixel/Vivo codenames (`dm1q` → `Samsung_Galaxy_S23`, etc.).
- **Consequences:**
  - Zero image/video bytes leave the PC during AI enrichment (~5x lower token cost, 25–50x fewer HTTP calls), instant cancel responsiveness on huge archives, guaranteed idle reset of progress bars/buttons, accurate nested Folder Tree preview across Windows slash formats, and preserved EXIF + Win32 dates on exported copies.

## ADR-012: Smart AI Skip & Suggestions, Windows Explorer Native Details Tags & Friendly UX (Iteration 005)

- **Status:** Accepted
- **Context:** After a clean 35 GB real-world export, Iteration 005 focused purely on additive UX/metadata polish without altering core scanning, hashing, tree planning, or Win32 timestamp preservation.
- **Decision:**
  - **Strict Skip-Already-Enriched & Media-Type Counts (Schema v5):** Add `suggestions_applied` on `ai_enrichment`, compute `get_ai_stats()` strictly from successful `ai_enrichment` rows (broken down by Photos / Videos / RAW / Screenshots, excluding `ai_item_errors`), re-check cached hashes right before every Gemini batch call, add `Include previously failed items` (default checked), and fix `Sample File` join fallback (`blake3_hash` or `file:<id>` preferring non-junk copy).
  - **Review & Apply AI Suggestions:** Provide a non-destructive modal dialog grouping unapplied `screenshot`, `junk`, and `device` suggestions plus review-only `ai_similar` burst/stem groups (stored in `dedup_groups` with `group_type='ai_similar'`, never returned by `get_exact_duplicate_skip_ids()`). Applying updates SQLite, marks `suggestions_applied=1`, and recalculates `planned_export_path`.
  - **Windows File Explorer Native Properties → Details Tags:** Mirror AI/location/original-filename metadata alongside universal XMP on **destination copies only** (`EXIF:XPTitle`, `XMP-dc:Title`, `EXIF:XPComment`, `EXIF:ImageDescription`, `EXIF:XPKeywords`, `IPTC:Keywords` for JPEG/TIFF; best-effort `QuickTime:Title/Comment/Description`, `Keys:Keywords`, `UserData:Keywords` for MP4/MOV). `EXIF:DateTimeOriginal`/`CreateDate`/`MediaCreateDate` are never modified, and Win32 C/M/A timestamps are always restored afterward.
  - **Disabled Danger Styling, Plain-English Copy & Tooltips:** Style disabled `Cancel`/`dangerBtn`, `primaryBtn`, and normal buttons with muted desaturated colors so inactive controls never look clickable/bright red. Simplify visible UI labels into everyday wording while keeping technical notes in hover tooltips across all 8 views, and widen AI `Model`/`Scope` dropdowns to prevent clipping.
- **Consequences:**
  - Zero redundant Gemini calls across runs, actionable one-click post-AI catalog cleanup, native Windows Explorer searchability for exported JPEG/MP4 archives, and an immediately approachable desktop UI with zero regression to the verified 35 GB export pipeline.

## ADR-013: 42k+ SQLite Scale Hardening, Junk Guards, Targeted Re-Check, Brand Icon & Multi-Locked Recycle Bin Cleanup (Iteration 006)

- **Status:** Accepted
- **Context:** Real-world scaling to 42,000+ files (389.4 GiB, 11,172 exact duplicate groups) triggered `sqlite3.OperationalError: too many SQL variables` (exceeding SQLite's 32,766 variable limit), an AI suggestions count mismatch / synchronous full-plan stall, occasional truncated batch JSON errors, slow unpaginated duplicate lists, false-positive junk flags on real photos/screenshots, and user demand for targeted re-checking, a custom Windows brand icon, and a safe post-export way to reclaim redundant duplicate disk space.
- **Decision:**
  - **Chunked SQLite Queries & Additive Schema v5 Hardening:** Route every dynamic `IN (...)` query through `_chunked_in_query(..., chunk_size=500)`. Configure fast safe PRAGMAs (`cache_size=-64000`, `temp_store=MEMORY`, `mmap_size=268435456`, `synchronous=NORMAL`). Keep `schema_version == 5` and add an idempotent `_ensure_v5_columns_and_indexes()` helper adding `files.deleted_after_export`, `files.deleted_at`, `files.deleted_verified_dest`, `ai_enrichment.suggestions_applied`, 8 composite indexes matching real schema columns, and a one-time `ANALYZE` — preserving existing v4 and Iteration-005 v5 databases verbatim with zero re-scan required. Optimize `build_export_plan()` to fetch metadata only for unique canonical keepers when `skip_exact_duplicates=True`, and add O(k) `SafeExporter.recalc_planned_paths_for_ids()`.
  - **Paginated `DuplicatesView` & Dark/Light Dialogs:** Paginate duplicate groups (`200/page` + Prev/Next + search + export-status filter) with batched non-N+1 member hydration, and explicitly theme `QDialog`/`QMessageBox` in QSS to eliminate dark-mode white flicker.
  - **Unified AI Suggestions & Batch Auto-Split:** Drive both the button badge and `AiSuggestionsDialog` from `get_pending_ai_suggestions(db)` (including `events` alongside `screenshots`, `junk`, `devices`, and review-only `similar_groups`, never calling synchronous `build_export_plan()` on the UI thread). Lower default `ai_batch_size` to `25` (range `5–40`) and recursively split malformed/truncated JSON batches in half before recording item errors.
  - **Hardened Junk Rules & Targeted Re-Check:** Enforce Hard Guard 1 (screenshots are NEVER junk except 0-byte) and Hard Guard 2 (real camera photos with EXIF or `>=320x320` & `>=50 KiB` are protected from loose folder matches; loose `cache`/`temp`/`tmp` names check only immediate parent folder so `%LOCALAPPDATA%\Temp\` ancestors never trigger false positives). Add instant DB-only `recheck_classification_rules_db_only()`, Catalog junk dropdown (`Hide junk (default)` | `Junk only` | `All including junk`), `Junk Reason` column/inspector line, `ExtendedSelection` bulk toolbar, and shared `RecheckCategoryDialog` (5 slices; local metadata vs metadata-only AI with explicit `Force re-analyze` toggle).
  - **Brand Logo & Multi-Locked Recycle Bin Cleanup (`src/core/trash.py`):** Bundle programmatically generated `assets/mediavault.ico` (16–256 px) & `assets/mediavault.png` (256 px) across `QApplication`/`MainWindow` (with Windows `SetCurrentProcessExplicitAppUserModelID("MediaVault.App.1")`), sidebar badge, `mediavault.spec`, `installer.iss`, and `--self-test`. Implement opt-in Post-Export Duplicate Cleanup strictly via `send2trash` (never `os.remove()`) enforcing all 5 locks per file, including live disk verification handling both unmodified bytes and `post_xmp_hash`-verified embedded-XMP exports.
- **Consequences:**
  - Scales smoothly past 35,000–100,000+ rows with zero SQL variable crashes, preserves existing 42k-file user databases without re-scanning, prevents false-positive junk exclusions and silent batch drops, gives instant targeted edits/re-checks, ships with cohesive Windows taskbar/Explorer branding, and provides verifiable Recycle Bin duplicate cleanup without compromising read-only scan/export invariants.

## ADR-014: SQLite v6 Hot/Cold Split + FTS5, Lock-Free WAL Reads, Zero-Freeze Async UI & 5 Quick-Lookup Folder Presets (Iteration 007)

- **Status:** Accepted
- **Context:** On 42,000+ row libraries, inline raw ExifTool/ffprobe JSON bloated `media_metadata` page cache, `LIKE '%...%'` searches scanned full tables on every keystroke, synchronous tab refreshes occasionally caused Windows `"(Not Responding)"` freezes, high-frequency worker progress signals flooded the Qt event queue, and users requested 5 additional quick-lookup destination presets without removing any existing presets.
- **Decision:**
  - **Schema v6 Hot/Cold Split & `zlib` Compression:** Create `media_raw_metadata(file_id PRIMARY KEY, raw_json_zlib BLOB NOT NULL)`. Idempotent migration v6 compresses existing inline `raw_exif_json`/`raw_ffprobe_json` (and legacy `all_metadata_json` when present) at zlib level 6 into `media_raw_metadata`, clears inline JSON on hot `media_metadata` rows, adds covering stats indexes, runs `PRAGMA wal_checkpoint(TRUNCATE); VACUUM; ANALYZE;` once outside the transaction, and decompresses lazily only in `get_file_detail(file_id)` (plus targeted cold joins for export/AI/rule re-check).
  - **SQLite `FTS5` Full-Text Search Index:** Create `media_search_fts` (`unicode61`, `prefix='2 3'`) indexing `file_id UNINDEXED`, `file_name`, `source_path`, `device_name`, `location_text`, `ai_caption`, `ai_event`, and `ai_tags`, kept synchronized on scans, metadata writes, manual/bulk/rule overrides, and AI enrichment (with `rebuild_fts_index()` helper). Library Catalog search sanitizes input into safe quoted prefix `MATCH` expressions, falling back to `LIKE` only for 1-character or symbol-only queries.
  - **Lock-Free WAL Readers & 250-Row Write Batches:** Split thread-local connections into dedicated `read_conn` (`PRAGMA query_only=ON`, `PRAGMA busy_timeout=5000`, never acquiring `self._write_lock`) and `write_conn` (serialized `BEGIN IMMEDIATE`). Raise `MediaScanner` and `run_metadata_extraction` default `batch_size` to `250`. Replace Python-loop `get_ai_stats()` with single-pass SQL conditional aggregates (`get_ai_enrichment_counts()`), add `get_pending_ai_suggestions_count()`, and report `"fts5_ok": true` + `schema_version: 6` in `--self-test`.
  - **Zero-Freeze Async UI & Throttled Progress:** Add `ThrottledProgressEmitter(min_interval_ms=100)` inside `TaskWorker` (always emitting final 100%/terminal snapshots immediately). Add reusable GC-safe `AsyncQueryLoader` with monotonic `request_id` stale-response discarding on a dedicated `MainWindow._query_pool` (4 threads) powering **Dashboard**, **Library Catalog**, **Duplicates**, **AI Enrich**, and **Logs & History** with non-blocking `"Refreshing..."` status labels. Add 200 ms `QTimer` search debouncing in Catalog and Duplicates, and paginate **AI Enrich** at 250 rows/page.
  - **5 Appended Quick-Lookup Folder Presets (7 → 12 Total):** Retain all 7 existing strategies untouched and append `location_year`, `year_event_or_city`, `year_month_day_place`, `year_quarter`, and `bucket_device_year` with dynamic per-strategy hover tooltips in **Preview & Export**.
- **Consequences:**
  - Dramatic hot-table shrinkage and sub-10ms FTS5 searches across 10,000–42,000+ rows, true non-blocking concurrent reads during writes, zero main-thread tab/search freezes, crisp 10 Hz progress updates, and 12 flexible destination presets without breaking existing workflows or requiring any rescan.

## ADR-015: 5-Layer Device Engine & Devices Tab, Platform Grouping, In-Place Destination Rearrange & Permanent Dedup Memory (Iteration 008)

- **Status:** Accepted
- **Context:** After completing a ~206 GiB verified export into `H:\Media`, real-world device strings showed variant codes (`ASUS_Z01RD` / `ASUS_Z01R_1`), dirty folder prefixes (`264 ILCE-3000`), and camera/editing apps (`1998 Cam`, `Snapseed`, `WhatsApp`) leaking into device labels. Users also needed a way to rename/merge devices, optionally insert a platform subfolder (`Android`/`iOS`/`Camera`/`PC`), reorganize the already-exported 206 GiB destination in place without re-copying, and safely archive/delete old source folders while permanently retaining BLAKE3 dedup memory.
- **Decision:**
  - **Additive Schema v7:** Add `files.device_platform`, `files.capture_app`, `files.source_missing`, `source_folders.is_archived`, `source_folders.archived_at`, `device_aliases`, and `rearrange_logs` plus non-destructive platform backfill — never wiping catalog metadata, AI records, or `export_items`.
  - **5-Layer Deterministic Device Engine + `Devices` Tab:** Upgrade `device_detector.py` with (1) authoritative EXIF/QuickTime/XMP/MakerNote parsing + dirty numeric prefix stripping & brand dedup, (2) Android/iOS/Camera/Action_Cam/Drone/PC hardware registry, (3) camera/editor app blocklist storing app names separately in `capture_app`, (4) strict allowlisted folder-token heuristics, and (5) persistent `device_aliases` + optional 1-call metadata-only AI resolver (`resolve_devices_with_ai()`, zero images). Add async **Devices** sidebar tab between **Library Catalog** and **Duplicates** with instant DB-only re-detection (preserving `alias`/`manual_override` rows), rename/merge dialog, and banner pointing to destination rearrange when exported files match.
  - **Platform Grouping & `bucket_device_year_month` (13 Strategies Total):** Keep all 12 prior presets intact, append `bucket_device_year_month`, and add `Device grouping` dropdown (`Direct to Device` default vs `Group by Platform`) inserting `Android`/`iOS`/`Camera`/`PC`/`Action_Cam`/`Drone` between the bucket and `{Device}` folder.
  - **Safe In-Place Destination Rearrange (`src/core/rearranger.py`):** Preview dry-run moves inside the Folder Tree Preview & Flat File Table, then perform same-drive atomic `os.replace()` moves/renames with temporary `.mvswap_*` hops for case-only Windows renames and swaps, `_01`/`_02` collision safety, companion `.xmp` sidecar moves, Win32 Creation/Modified/Accessed timestamp capture & restore, batched SQLite `export_items` + `rearrange_logs` updates, and safe empty subdirectory cleanup inside the destination root.
  - **Permanent Dedup Memory Across Archived/Deleted Sources:** Default **Remove Selected** in **Scan & Sources** to **Archive & Keep Dedup Memory** (plus unexported-only purge option that never cascades away `export_items`). Offline/deleted active sources log a non-fatal warning and set `source_missing=1` without purging hashes; `SafeExporter.build_export_plan()` checks `get_historical_exported_hashes()` and skips already-exported files from newly added sources as `Already Exported (Duplicate of Historical Archive)`.
- **Consequences:**
  - Clean hardware names and platforms across 42,000+ rows with zero app false positives, seconds-long reorganization of 200+ GiB exports without re-copying from source drives, and permanent exact deduplication even after old source folders are deleted from disk.

## ADR-016: Deep Video & Folder-Consensus Device Engine, Preset/Asset Junk Guard, Destination Sync & Per-Source Destinations (Iteration 009)

- **Status:** Accepted
- **Context:** After Iteration 008's ~206 GiB verified export into `H:\Media`, large video archives still left 62–93 GiB in `Unknown` (container/QuickTime/ffprobe tags, camera filename signatures, downloaded movies), Lightroom/Photoshop `.dng` presets and editing asset packs mixed into `RAW/` and `Camera_Roll/`, users needed a unified way to sync newly-marked junk and updated classifications back to `H:\Media` safely, and families needed per-source custom export destinations with independent deduplication.
- **Decision:**
  - **Additive Schema v8:** Add `files.is_downloaded_video`, `files.is_social_media`, `source_folders.custom_destination`, `export_items.dest_root` (backfilled non-destructively from `export_runs.destination_root`), and 3 indexes (`idx_files_downloaded`, `idx_files_social`, `idx_export_items_dest_hash`) without wiping or requiring rescan/re-copy of existing 42k+ rows.
  - **Deep Video Parsing, Downloaded-Video Classification & Fallback Folder Consensus:** Extend `device_detector.py` to inspect QuickTime/XMP/`ffprobe` format+stream tags (`VendorID`, `HandlerDescription`, `CompressorName`, `CameraModelName`, `AndroidManufacturer`/`AndroidModel`, `com.apple.quicktime.*`, `com.android.*`, `com.samsung.android.*`, `com.xiaomi.*`, `encoder`), camera video filename signatures (`MVI_*`, `PXL_*`, `GX01*`/`GH01*`/`GOPR*`, `DJI_*`, `VID-*-WA*` → social, `Screen_Recording*`/`screen-*.mp4`/`SVID_*`/`RPReplay_*` → screen recording), and `is_downloaded_video` detection (`.mkv`/`.flv`/`.wmv`, release tokens, or `>=25 min` `Lavf`/`HandBrake`/`mkvmerge`/`FFmpeg` with no camera tags) routing cleanly to `Downloaded_Videos/YYYY/`. Add fallback-only Step A ancestor walk (`folder_ancestor`) and Step B same-folder/1-level camera-subtree consensus (`>=3` authoritative `metadata`/`alias` files or `>=2` when total `<=5`, `>=80%` dominance, excluding generic dirs like `WhatsApp`/`Downloads`/`Pictures`/`Backup`) plus unambiguous `+/-15 min` compatible-prefix time proximity (`folder_time_proximity`).
  - **Preset/Editing-Asset Junk Guard (`junk_filter.py`):** Add `detect_editing_preset_or_asset()` (controlled by `config.detect_editing_presets`, default `True`) flagging `.psd`/`.psb`/`.lrtemplate`/`.cube`/`.3dl`/`.abr`/`.atn`/`.pat`/`.asl`, standalone preset `.xmp`, images in explicit asset folders, and `.dng` presets (preset tokens OR missing optical EXIF + Adobe software + `< 3 MiB`/tiny dims) while protecting real camera `.dng` files carrying `Make`+`Model`+`ExposureTime`+`ISO` (unless placed literally inside `Lightroom Presets`/`DNG Presets`). Expose `Presets & Assets only` in Catalog junk filter dropdown.
  - **Unified Sync & Rearrange Destination (`src/core/rearranger.py`):** Extend `DestinationRearranger` with `build_sync_plan()` / `execute_sync_plan()` handling (1) atomic `MOVE`/`RENAME` with `.mvswap_*` hops & Win32 timestamps, (2) `RECYCLE JUNK` strictly through `core/trash.py` (`send2trash`, never `os.remove()`, moving companion `.xmp` sidecars too, setting `export_items.status='removed_junk'`, default-checked opt-in checkbox), and (3) reporting newly eligible unexported files.
  - **Per-Source Custom Destinations & Independent Dedup:** Route `source_folders.custom_destination` via `Export target:` in `Preview & Export`, scoping duplicate skip detection strictly to that target's source slice + verified exports under that `dest_root` so shared family photos copy to BOTH destinations while internal duplicates inside each are eliminated independently. Add `Destination` filter dropdown in `Library Catalog`.
  - **UI Polish:** Fix squished `Filename format:` row (`minWidth=260` on its own row), widen `Detection Source` column in `Devices`, wire double-click row & `Inspect Unknown Files` into filtered `Library Catalog`, and fix `MainWindow._on_job_finished` + `DevicesView._on_ai_suggestions` so no-progress jobs never leave `"Starting ..."` stuck on the status bar.
- **Consequences:**
  - Dramatic reduction of `Unknown` video devices via existing SQLite metadata without re-reading disk, zero false-positive preset flagging of real camera RAWs, safe Recycle-Bin-only destination sync, true multi-destination family library support, and clean unclipped controls across all 9 tabs.

## ADR-017: Safe In-App Profile Switcher & Isolated Libraries (Iteration 010)

- **Status:** Accepted
- **Context:** Family users needed multiple completely isolated MediaVault libraries (separate SQLite DBs, source lists, settings, and export histories) inside a single desktop app without risking corruption of the existing `%LOCALAPPDATA%\MediaVault\mediavault.db`, cross-profile cache leaks, or Qt thread crashes during swaps.
- **Decision:**
  - **Profile Registry (`src/core/profiles.py`):** Store `profiles.json` at `%LOCALAPPDATA%\MediaVault\profiles.json` with auto-bootstrap. Built-in `default` always has `data_dir: null` resolving directly to `%LOCALAPPDATA%\MediaVault` (never moved, copied, or mutated). Additional profiles get isolated `%LOCALAPPDATA%\MediaVault\profiles\<slug>\` folders (or user-chosen custom folders). Windows Credential Manager (`keyring`) and bundled `bin/` binaries stay shared.
  - **Safety Locks:** `delete_profile()` strictly blocks `default` and the currently active profile, moves profile folders inside `profiles/` to the Windows Recycle Bin, and for custom folders outside `profiles/` removes ONLY allowlisted catalog artifacts (`mediavault.db*`, `settings.json`, `logs/`).
  - **Crash-Proof `AppSessionController` (`src/main.py`):** Guards profile switching whenever `_job_running` is True, toggles `quitOnLastWindowClosed(False)`, calls idempotent `MainWindow.teardown()` (cancelling/draining all 3 thread pools, closing persistent ExifTool and SQLite connections, detaching log handlers), calls `deleteLater()`, instantiates a brand-new `MainWindow` wired strictly to the target profile's `Config`/`Database`/`Logger`, and restores `quitOnLastWindowClosed(True)`. Zero per-view cache reset logic required.
  - **CLI & Self-Test:** Add `--profile <id_or_name>` alongside `--data-dir`/`--name`/`portable.flag`, and expose `"active_profile"`, `"profiles_count"`, and `"data_dir"` in `--self-test` JSON (read-only via `create_if_missing=False`).
- **Consequences:**
  - Seamless multi-library switching in one app with zero schema changes, zero impact to existing user data, shared Gemini API key, and guaranteed crash-free Qt teardown/rebuild on every switch.
