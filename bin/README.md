# Bundled Portable Binaries

Place portable Windows binaries here so MediaVault runs offline with zero system setup and PyInstaller bundles them cleanly into `dist/MediaVault/bin/`:

- `exiftool.exe` — Official Windows ExifTool executable.
  - Note: If using the official Oliver Betz / Phil Harvey Windows ZIP, rename `exiftool(-k).exe` to `exiftool.exe` and copy the companion `exiftool_files/` folder next to it inside `bin/`.
- `ffprobe.exe` — From FFmpeg Windows release builds (for deep video stream metadata).
- `ffmpeg.exe` — Optional, recommended for video keyframe extraction (used by video pHash and AI enrichment).

## Auto-Detection Order

1. Explicit override path configured in **Settings**
2. `<app_root>/bin/` (works in development and frozen PyInstaller `--onedir` builds)
3. System `PATH`
