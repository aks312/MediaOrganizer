# MediaVault

**MediaVault** is a local-first Windows desktop application (Python 3.12+/3.13 + PySide6) for scanning, deduplicating, cataloging, optionally enriching with Gemini AI, and safely organizing large photo and video collections across multiple source folders.

> **Core Safety Guarantee:** Source folders are strictly **READ-ONLY**. MediaVault never deletes, moves, renames, or modifies files inside your source folders.

## Key Features

- **Modular Core + Plugin Architecture:** Domain-agnostic engine (`src/core/`) cleanly separated from the Photo & Video domain plugin (`src/plugins/media/`) for future document/file organizer plugins.
- **Resumable Multi-Source Scanning:** Recursive scanner with ignore rules, junk filtering, Windows `\\?\` extended-length path support, pause/resume/cancel, and SQLite checkpoints.
- **Fast Two-Stage Deduplication:** Groups by exact `file_size`, filters via partial BLAKE3 hash (head + tail 64 KiB), and computes full streaming BLAKE3 hashes only on collisions.
- **Optional Perceptual Near-Duplicates:** `dHash` / `pHash` clustering (`ImageHash` + `pillow-heif` + optional `ffmpeg` keyframes) for resized or re-encoded copies.
- **Deep Metadata Extraction:** Persistent `ExifTool` (`-stay_open` batch mode) + `ffprobe` video stream analyzer, with graceful fallback to `Pillow`/`pillow-heif`/`piexif` when `exiftool.exe` is not yet installed.
- **Smart Media Classification:**
  - Precedence-based capture date resolver with confidence grading
  - Camera/phone device detector & normalizer
  - Weighted multi-signal screenshot classifier with transparent signal breakdown
  - Live Photo pair detection (`HEIC` + `MOV`)
- **Optional Gemini AI Enrichment (DB-only):** Uses `google-genai` (default `gemini-2.5-flash`) with resized thumbnails, content-hash deduplicated caching, and secure API key storage via Windows Credential Manager (`keyring`).
- **Safe Verified Export:** Dry-run preview first, atomic `.mvtmp` copy + BLAKE3 verification, deterministic collision handling, destination-only XMP sidecars, and Windows Win32 `SetFileTime` preservation (Creation + Modified + Accessed timestamps).
- **Modern PySide6 GUI:** Light/Dark themes, sidebar navigation, responsive background workers, interactive catalog & duplicate review tables, and live log viewer.

## Governance Documentation

- [PLAN.md](docs/PLAN.md) — Phased roadmap, milestones, acceptance criteria
- [ARCHITECTURE.md](docs/ARCHITECTURE.md) — System design, data flow, threading model, SQLite ERD
- [RULES.md](docs/RULES.md) — Coding standards, linting, logging, UI-thread separation
- [CONSTRAINTS.md](docs/CONSTRAINTS.md) — Non-negotiable safety invariants
- [DECISIONS.md](docs/DECISIONS.md) — Architecture Decision Records (ADRs)
- [Prompt History](prompts_history/README.md) — Verbatim prompt archive

## Quick Start (Development)

### Prerequisites

- Windows 10/11 (64-bit)
- Python **3.12+** (tested on **3.13**)
- Optional (recommended for full fidelity):
  - `exiftool.exe` placed in `bin/exiftool.exe` (or on `PATH`)
  - `ffprobe.exe` (and `ffmpeg.exe` for video keyframes) placed in `bin/` (or on `PATH`)

### Install Dependencies

```powershell
python -m pip install -r requirements.txt
python -m pip install -r requirements-dev.txt
```

### Run MediaVault

```powershell
python -m src.main
```

### Run Tests & Linting

```powershell
python -m pytest -v
ruff check src tests
```

## Bundling Portable Binaries (`/bin`)

MediaVault auto-detects external binaries in this order:
1. User-configured override path in **Settings**
2. `<app_dir>/bin/` (works in both dev mode and PyInstaller `--onedir` builds)
3. System `PATH`

See `bin/README.md` for download and staging instructions.

## Windows Packaging (Zero-Python Distribution)

1. Place portable `exiftool.exe` (plus `exiftool_files/` if using the official Windows build), `ffprobe.exe`, and optionally `ffmpeg.exe` into `bin/`.
2. Run:
   ```bat
   build.bat
   ```
   This creates:
   - `dist/MediaVault/` (PyInstaller `--onedir` bundle)
   - `release/MediaVault-portable-win64.zip`
3. Install **Inno Setup 6** and compile `installer.iss` to produce the Windows setup executable in `release/`.

## Multiple / Isolated Libraries (Portable Mode & `--data-dir`)

By default, MediaVault stores `mediavault.db`, `settings.json`, and `logs/` under `%LOCALAPPDATA%\MediaVault\`. Your saved Gemini API key stays securely shared in Windows Credential Manager (`keyring`) across all profiles.

To run a completely separate library (for example, a family member's archive) in 10 seconds, use **either** option:

### Option A — Shortcut / `.bat` Launcher (`--data-dir` + `--name`)

Create a `.bat` file (e.g., `MediaVault-Sister.bat`):

```bat
@echo off
start "" "C:\Path\To\MediaVault\MediaVault.exe" --data-dir "H:\Sister_Media_Catalog" --name "Sister"
```

### Option B — Automatic Portable Mode (`portable.flag`)

Copy the `MediaVault\` folder anywhere (e.g., an external SSD) and create an empty text file named `portable.flag` right next to `MediaVault.exe`. MediaVault will automatically store `mediavault.db`, `settings.json`, and `logs/` inside `<app_dir>\data\`.

Optionally put a single label line inside `portable.flag` (e.g., `Sister Media`) to show `MediaVault [Sister Media]` in the window title and `Profile: Sister Media` in the sidebar.

## Troubleshooting

- **ExifTool shows "Not Found" on Dashboard:** Download the official Windows ExifTool package, rename `exiftool(-k).exe` to `exiftool.exe` (keeping `exiftool_files/` alongside it), and place them in `bin/` or configure the path in **Settings**. MediaVault still runs using `Pillow`/`piexif` fallback for common image formats.
- **ffprobe shows "Not Found":** Place `ffprobe.exe` (and optionally `ffmpeg.exe`) in `bin/` or add FFmpeg to your system `PATH`.
- **AI Enrich button disabled:** Store a Gemini API key in **Settings** (saved via Windows Credential Manager) or set the `GEMINI_API_KEY` environment variable.
- **Windows long path warnings:** MediaVault automatically uses `\\?\` extended paths for I/O while keeping exported folder names within configurable legacy-friendly length limits.
- **Database location:** By default, MediaVault stores `mediavault.db` and `logs/` under `%LOCALAPPDATA%\MediaVault\` (configurable in **Settings**).

## License

Private / local project. Verify third-party licenses (`ExifTool`, `FFmpeg`, `PySide6`) when redistributing packaged binaries.
