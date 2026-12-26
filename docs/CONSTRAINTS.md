# MediaVault Non-Negotiable Constraints

These constraints are safety invariants. No feature, optimization, or refactor may violate them.

## 1. Source Folders Are Strictly READ-ONLY

- MediaVault MUST **never** move, rename, delete, truncate, modify bytes, alter timestamps, change attributes, or write sidecar files (`.xmp`, `.tmp`, thumbnails, `.db`, logs) inside any configured source folder.
- All database files, logs, caches, and temporary staging files live strictly inside the MediaVault app data / workspace directory or the explicitly chosen **destination** folder (staging only within destination as `.mvtmp` during export).
- Metadata enrichment (`ExifTool` tags or `.xmp` sidecars) and Win32 timestamp preservation MUST apply strictly to copied files inside the **destination** folder.
- AI enrichment results are stored **strictly in SQLite** unless the user explicitly enables destination-only XMP export.

## 2. Zero Silent Data Loss

- Exact duplicate detection (`blake3`) may skip copying redundant copies during export, **never** delete originals automatically from source folders.
- **Explicit Post-Export Duplicate Cleanup Exception (Iteration 006):** Scanning and exporting remain 100% read-only. Only when the user **explicitly initiates** Post-Export Duplicate Cleanup inside the **Duplicates** tab may redundant copies be moved to the **Windows Recycle Bin** — never permanent `os.remove()` — and strictly after **all 5 hard safety locks pass per file**:
  1. Explicit user confirmation checkbox (`I understand these verified duplicate copies will be moved to the Windows Recycle Bin`).
  2. Exact BLAKE3 duplicate **non-keeper** only (`group_type = 'exact'`, `is_keeper = 0`) — never keepers, unique copies, or near-duplicates.
  3. Live SQLite proof of `verified_copy_hash_match = 1` in `export_items`.
  4. Live disk verification on the exported destination copy immediately prior to recycling (exists on disk + matching size + optional BLAKE3 / post-XMP / partial hash check). Unplugged or missing destination drives immediately block recycling.
  5. **Windows Recycle Bin only** via `send2trash` (refuses silent permanent deletion if a volume has no Recycle Bin).
- Export MUST default to **Dry-Run / Preview** before real copying.
- Destination collisions MUST NEVER overwrite an existing file silently:
  - If destination exists with identical BLAKE3 hash -> mark as `skipped_identical`.
  - If destination exists with different hash -> append deterministic suffix (`_1`, `_2`, ... or `_dup<short_hash>`) and record the action in `export_items`.
- Every copied file MUST be written to a temporary file (`<target>.mvtmp`), verified via full streaming BLAKE3 hash against the source hash, and only then atomically renamed into place. On any error or cancellation, incomplete `.mvtmp` files are cleaned up and the item is marked `failed` / `cancelled`.
- Every run records a complete audit trail in `export_runs` and `export_items`.

## 3. Windows `MAX_PATH` Handling

- Windows legacy paths fail at 260 characters (`MAX_PATH`) without extended-length path handling.
- `src/core/paths.py` provides:
  - `to_extended_path(path)` which normalizes absolute paths into `\\?\C:\...` or `\\?\UNC\server\share\...` for safe filesystem I/O when length approaches/exceeds limits.
  - `to_display_path(path)` to strip `\\?\` prefixes for database presentation, logging, and GUI display.
- `NamingStrategy` / `FolderStrategy` enforce a configurable destination path budget (default warning at **240 chars**, safe truncation guard at **255 chars**) so exported collections remain readable by legacy Windows apps (Explorer, older editors) even though MediaVault itself can read/write longer paths.

## 4. Windows Win32 Timestamp Preservation

- Python's `shutil.copy2` and `os.utime` preserve Modified/Accessed times on Windows, **not** Creation time (`FILETIME.dwCreationTime`).
- `src/core/timestamps.py` MUST use the Win32 API (`kernel32.CreateFileW` + `SetFileTime`) via `ctypes` to preserve all three timestamps on destination files:
  - Creation time
  - Last Access time
  - Last Write (Modified) time
- Conversion uses exact UTC 100-nanosecond intervals since `1601-01-01T00:00:00Z`.
- When copying media with a high-confidence resolved capture date and user option enabled, destination timestamps may optionally be set to the resolved capture date; otherwise source Creation/Modified/Accessed timestamps are mirrored verbatim.
- Errors setting timestamps on a destination file (e.g., FAT32 granularity or read-only attribute) are logged and flagged in `export_items.timestamps_applied = 0` without corrupting or discarding the verified copy.

## 5. API Key & Credential Security

- Gemini API keys MUST NEVER be hardcoded, committed to source control, written into `docs/`, or printed in logs/UI error banners.
- Primary storage uses **Windows Credential Manager** via the `keyring` library (`service="MediaVault"`, `username="gemini_api_key"`).
- Users may also supply `GEMINI_API_KEY` via environment variable for headless/developer use (read-only, never persisted to disk automatically).
- If Windows Credential Manager is unavailable in a restricted environment, the UI warns the user clearly before offering session-only (in-memory) storage rather than silently storing plaintext on disk.
- Network calls occur **only** when the user explicitly triggers **AI Enrich** with a valid API key.
- **STRICT METADATA-ONLY AI PRIVACY RULE (Iteration 004):** MediaVault MUST **never** upload, encode, resize, or read photo or video file bytes when calling Gemini AI. `ai_enricher.py` sends **ONLY** text metadata already persisted in SQLite in compact batches (25–50 items/call). No photos or videos ever leave the user's PC.
- Scanning, deduplicating, offline geolocation, metadata extraction, and exporting are 100% offline.

## 6. Subprocess & Input Safety

- Never execute `exiftool`, `ffprobe`, or `ffmpeg` through `shell=True`.
- Pass argument vectors as Python lists and sanitize filenames strictly before creating destination paths (stripping Windows reserved characters `<>:"/\|?*`, trailing dots/spaces, and reserved device names `CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`).
