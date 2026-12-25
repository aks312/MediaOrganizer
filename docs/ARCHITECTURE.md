# MediaVault Architecture

## 1. High-Level Overview

MediaVault is a local-first Windows desktop application designed around a strict separation between a **domain-agnostic core engine** (`src/core/`) and **domain plugins** (`src/plugins/<domain>/`). The PySide6 desktop GUI (`src/ui/`) orchestrates user workflows by dispatching work to background worker threads and observing typed signals and SQLite state.

```text
+----------------------------------------------------------------------+
|                         PySide6 Desktop GUI                          |
|  Dashboard | Scan | Catalog | Duplicates | AI Enrich | Export | Logs |
|             (ViewModels / Qt Table Models / Widgets)                 |
+----------------------------------+-----------------------------------+
                                   | Qt Signals & Slots (no I/O on UI thread)
+----------------------------------v-----------------------------------+
|                   Background Worker Orchestrator                     |
|   QThreadPool / QRunnable + PauseController + CancellationToken      |
+----------------------------------+-----------------------------------+
                                   |
        +--------------------------+--------------------------+
        |                                                     |
+-------v--------------------------+   +----------------------v--------+
|    Domain-Agnostic Core Engine   |   |    Domain Plugin: Media       |
|  src/core/                       |   |  src/plugins/media/           |
|  - plugin_base.py (ABCs & DTOs)  |<--|  - formats.py                 |
|  - scanner.py                    |   |  - junk_filter.py             |
|  - hasher.py (size->part->BLAKE3)|   |  - metadata.py (ExifTool/ffp) |
|  - database.py (SQLite WAL)      |   |  - date_resolver.py           |
|  - exporter.py (copy/verify/XMP) |   |  - device_detector.py         |
|  - timestamps.py (Win32 API)     |   |  - screenshot_detector.py     |
|  - config.py (settings/keyring)  |   |  - phash.py (dHash/pHash)     |
|  - paths.py & logging_config.py  |   |  - strategies.py              |
+----------------------------------+   |  - ai_enricher.py (Gemini)    |
                                       +-------------------------------+
        |                                          |
        v                                          v
+---------------------+              +-----------------------------+
| SQLite3 (WAL mode)  |              | Local Binaries & Optional   |
| + OS Keyring        |              | bin/exiftool.exe            |
|                     |              | bin/ffprobe.exe (+ ffmpeg)  |
|                     |              | Optional: Gemini API (HTTPS)|
+---------------------+              +-----------------------------+
```

## 2. Core vs. Plugin Modular Boundaries

To enable adding a future **Document / General File Organizer** plugin (PDFs, DOCX, ZIPs, spreadsheets, etc.) or extracting `src/core/` into a reusable package:

1. **Strict Dependency Rule:**
   - `src/core/` MUST NOT import from `src/plugins/` or `src/ui/`.
   - `src/plugins/media/` may import from `src/core/` (ABCs, DTOs, path helpers, logging), never from `src/ui/`.
   - `src/ui/` coordinates `src/core/` and registered `DomainPlugin` instances via `src/core/plugin_base.py`.
2. **Core Contracts (`src/core/plugin_base.py`):**
   - `FileClassifier`: Classifies paths as supported domain items, junk/ignored files (with reason code), or unsupported files, and resolves secondary categorization (e.g., photo, video, raw, screenshot).
   - `MetadataExtractor`: Extracts structured metadata dictionaries + normalized timestamps/attributes from a file without mutating the source, and optionally writes sidecar/destination metadata after export.
   - `NamingStrategy`: Builds deterministic, sanitized destination filenames from a `FileRecord` + metadata + classification + context (e.g., Live Photo pair ID).
   - `FolderStrategy`: Computes relative destination folder paths based on configurable organization presets.
   - `DomainPlugin`: Top-level bundle exposing plugin ID, display name, version, classifier, extractor, available folder/naming strategies, and optional enrichment hook.

## 3. End-to-End Data Flow

```text
[1. Source Folders (STRICT READ-ONLY)]
              |
              v
     +------------------+
     |   Scan & Filter  |  Recursive walk, ignore rules, junk detection,
     |   (checkpointed) |  resumable DB upserts
     +--------+---------+
              |
              v
     +------------------+
     |  Index & Dedup   |  Stage 1: group by exact file_size
     |  (2-stage BLAKE3)|  Stage 2: partial hash (64 KiB head + tail)
     +--------+---------+  Stage 3: full streaming BLAKE3 hash
              |            + optional perceptual hash clustering (pHash/dHash)
              v
     +------------------+
     | Metadata & Class.|  Persistent ExifTool (-stay_open) + ffprobe JSON
     |  (read-only)     |  Date resolver, device detector, screenshot scorer,
     +--------+---------+  Live Photo pairing
              |
              v
     +------------------+
     | Optional AI      |  Gemini Vision/Video-keyframe analysis ONLY for
     | Enrich (DB-only) |  unique BLAKE3 hashes; resized JPEG; JSON output
     +--------+---------+
              |
              v
     +------------------+
     | Preview & Plan   |  Apply FolderStrategy + NamingStrategy, resolve
     | (Dry-Run First)  |  collisions, validate MAX_PATH, review keepers
     +--------+---------+
              |
              v
     +------------------+
     | Safe Export      |  Copy to .mvtmp -> verify BLAKE3 -> atomic rename
     | (Destination     |  -> apply Win32 SetFileTime (C/M/A)
     |  Only)           |  -> optional XMP sidecar / tag write in destination
     +------------------+  -> persist audit record in SQLite
```

## 4. Threading & Async Worker Model

- **Main (GUI) Thread:** Exclusively renders Qt widgets, handles user events, reads lightweight cached model rows, and updates progress bars/logs via queued signals.
- **Worker Pool (`QThreadPool`):**
  - Long-running pipeline operations (`ScanWorker`, `HashWorker`, `MetadataWorker`, `PhashWorker`, `AiEnrichWorker`, `ExportWorker`) subclass `QRunnable` and emit signals through a dedicated `WorkerSignals(QObject)` helper.
  - CPU/I/O-bound inner loops (hashing, pHash, thumbnail loading) use bounded worker counts (configurable in Settings; defaults derived from CPU/disk profile) to avoid thrashing spinning disks or exhausting RAM.
- **Cooperative Pause & Cancel:**
  - `PauseController` wraps a `threading.Event` (cleared = paused, set = running). Workers check `wait_if_paused()` and `cancel_event.is_set()` between files and between stream chunks.
- **Database Concurrency:**
  - SQLite runs in `WAL` mode with `busy_timeout = 10000 ms`, `synchronous = NORMAL`, and `foreign_keys = ON`.
  - Each thread opens its own short-lived/thread-local `sqlite3.Connection` via `DatabaseManager.connection()`; writes are serialized through a lightweight process-level write lock to eliminate `SQLITE_BUSY` errors under concurrent UI reads + worker commits.
- **Subprocess Lifecycle:**
  - `ExifToolClient` keeps a single persistent `exiftool.exe -stay_open True -@ -` process protected by a `threading.Lock`, with automatic restart on crash and clean `-stay_open False` shutdown on app exit or context exit.

## 5. SQLite Schema Diagram (ERD)

```mermaid
erDiagram
    schema_migrations {
        int version PK
        text applied_at
        text description
    }

    source_folders {
        int id PK
        text path UK
        text label
        int enabled
        int recursive
        text added_at
        text last_scanned_at
    }

    scan_sessions {
        int id PK
        text plugin_id
        text status
        text started_at
        text finished_at
        int total_files
        int scanned_files
        int junk_files
        int error_count
        text last_checkpoint_path
        text notes
    }

    files {
        int id PK
        int source_folder_id FK
        text abs_path UK
        text rel_path
        text file_name
        text extension
        text file_type
        text category
        int file_size
        real mtime_ns
        real ctime_ns
        real atime_ns
        text scan_status
        int is_junk
        text junk_reason
        text partial_hash
        text blake3_hash
        int hash_stage
        text pair_group_id
        int first_seen_session_id FK
        int last_seen_session_id FK
        text updated_at
    }

    media_metadata {
        int file_id PK, FK
        text capture_date
        text date_source
        text date_confidence
        text camera_make
        text camera_model
        text normalized_device
        text device_source
        int width
        int height
        real duration_sec
        text video_codec
        text audio_codec
        real frame_rate
        real gps_lat
        real gps_lon
        text orientation
        int is_screenshot
        real screenshot_score
        text screenshot_signals_json
        text phash
        text dhash
        text raw_exif_json
        text raw_ffprobe_json
        text extractor_used
        text extracted_at
    }

    dedup_groups {
        int id PK
        text group_type
        text group_key UK
        int keeper_file_id FK
        int member_count
        int total_bytes
        int reclaimable_bytes
        text created_at
    }

    dedup_members {
        int group_id PK, FK
        int file_id PK, FK
        int is_keeper
        int distance
    }

    ai_enrichment {
        text blake3_hash PK
        text model_name
        text caption
        text tags_json
        text category
        text event_label
        text scene_type
        text quality_notes
        text raw_response_json
        int input_tokens
        int output_tokens
        text enriched_at
    }

    export_runs {
        int id PK
        text strategy_name
        text naming_template
        text destination_root
        int is_dry_run
        int write_xmp
        int preserve_timestamps
        text status
        int planned_count
        int copied_count
        int skipped_count
        int conflict_count
        int error_count
        text started_at
        text finished_at
    }

    export_items {
        int id PK
        int export_run_id FK
        int file_id FK
        text source_path
        text destination_path
        text collision_action
        text status
        text source_hash
        text dest_hash
        int xmp_written
        int timestamps_applied
        text error_message
        text processed_at
    }

    app_settings {
        text key PK
        text value_json
        text updated_at
    }

    source_folders ||--o{ files : contains
    scan_sessions ||--o{ files : discovers
    files ||--o| media_metadata : describes
    files ||--o{ dedup_members : belongs_to
    dedup_groups ||--o{ dedup_members : groups
    files ||--o{ export_items : exported_as
    export_runs ||--o{ export_items : records
```

## 6. Key Design Safeguards

- **Content-addressed AI cache:** `ai_enrichment` is keyed by `blake3_hash`, not `file_id`, guaranteeing identical files across multiple source folders only pay API tokens once.
- **Destination-only mutation:** Metadata writes (`XMP` sidecars or embedded tags) and `SetFileTime` operate strictly on exported destination files.
- **Extended path readiness:** Path normalization converts long Windows paths (`>= 248` chars) to `\\?\` or `\\?\UNC\` format before Win32/filesystem operations while preserving readable display paths in the DB and UI.
