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
