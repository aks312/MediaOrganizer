# Prompt 001 — Initial Specification

- **Sequence:** `001`
- **Date:** 2026-12-24
- **Related Milestones:** Phases 0–6

## Verbatim Prompt

```markdown
# Project Specification: MediaVault — Modular Local Windows Media Organizer & Deduplicator

You are building **MediaVault**, a production-ready, local Windows desktop application with a clean, modern GUI for scanning, deduplicating, cataloging, enriching, and organizing large photo and video collections across multiple source folders.

---

## PHASE 0: Governance, Planning & Prompt History (MUST DO FIRST)

Before writing any application source code, create the project root structure and generate the following governance documents inside a `/docs` folder and `/prompts_history` folder:

1. `docs/PLAN.md` — Phased implementation roadmap with milestones, acceptance criteria, and verification steps.
2. `docs/ARCHITECTURE.md` — System design, Core vs. Plugin modular boundaries, data flow (Scan -> Index/Dedup -> Optional AI Enrich -> Preview -> Export), threading/async worker model, and SQLite schema diagram.
3. `docs/RULES.md` — Coding standards (type hints, docstrings, linting, logging, error handling, strict UI-thread separation).
4. `docs/CONSTRAINTS.md` — Non-negotiable safety rules (source folders are strictly READ-ONLY, no silent data loss, Windows MAX_PATH handling, Win32 timestamp preservation, API key security).
5. `docs/DECISIONS.md` — Architecture Decision Records (ADRs) explaining tech stack, folder structure choice, deduplication algorithm, XMP metadata strategy, and AI token optimization.
6. `prompts_history/001_initial_specification.md` — Save this exact prompt verbatim for future reference, and establish a convention for logging future prompt iterations.
7. `README.md` — End-user and developer guide, build instructions, and troubleshooting.

Keep these markdown docs updated as milestones are completed.

---

## 1. Tech Stack & Windows Packaging Strategy

* **Language:** Python 3.12+ (compatible with 3.13)
* **Desktop GUI:** PySide6 (Qt6) with a clean, modern light/dark-aware UI (sidebar navigation, progress bars, cancel/pause buttons, live log viewer, interactive review tables). All heavy I/O, hashing, metadata, AI calls, and file copying MUST run on background worker threads (`QThreadPool` / `QRunnable` or dedicated workers) so the GUI never freezes.
* **Database:** Local SQLite3 in `WAL` mode (via `sqlite3` or `SQLAlchemy` Core) stored in the workspace/app data directory.
* **Metadata Engine:** `ExifTool` (via persistent `-stay_open` batch wrapper for high throughput) + `ffprobe` (for deep video stream metadata) + `Pillow` / `pillow-heif` (for image inspection, thumbnails, and perceptual hashing).
* **Hashing:** `blake3` (primary cryptographic hash for speed) + `imagehash` (optional perceptual hashing `dHash`/`pHash` for near-duplicate detection).
* **AI SDK (Optional Feature):** Official `google-genai` Python SDK (configurable Gemini model, defaulting to `gemini-2.5-flash`).
* **Packaging & Deployment:** Bundle portable `exiftool.exe` and `ffprobe.exe` into `/bin` and package the app via PyInstaller (`--onedir`) plus an Inno Setup script (`installer.iss`) and portable ZIP build script (`build.bat`) so a normal Windows user can install and run it with zero Python setup.

---

## 2. Modular Architecture (Future-Proof for Document/General File Organizer)

Design the codebase with strict separation between a **Generic Core Engine** and **Domain Plugins** so we can later add a Document/General File Organizer (PDFs, DOCX, ZIPs, etc.) either as a second plugin or by extracting `core/` into a shared library:

```text
mediavault/
├── docs/                        # PLAN.md, ARCHITECTURE.md, RULES.md, CONSTRAINTS.md, DECISIONS.md
├── prompts_history/             # Versioned prompt history
├── bin/                         # Bundled exiftool.exe & ffprobe.exe (auto-detected)
├── src/
│   ├── core/                    # Domain-agnostic engine (reusable for future doc organizer)
│   │   ├── scanner.py           # Recursive walker, ignore rules, resumable checkpoints
│   │   ├── hasher.py            # 2-stage dedup: size -> partial hash -> full BLAKE3
│   │   ├── database.py          # SQLite connection, migrations, generic repository
│   │   ├── exporter.py          # Safe copy, collision resolver, hash verification, dry-run
│   │   ├── timestamps.py        # Windows Win32 SetFileTime (Creation + Modified + Accessed)
│   │   ├── config.py            # Settings & secure API key storage (Windows keyring/local config)
│   │   └── plugin_base.py       # Abstract Base Classes: FileClassifier, MetadataExtractor, NamingStrategy, FolderStrategy
│   ├── plugins/
│   │   └── media/               # Photo & Video domain plugin
│   │       ├── formats.py       # Comprehensive photo, RAW, video, Live Photo format registry
│   │       ├── metadata.py      # Persistent ExifTool + ffprobe extractor & XMP writer
│   │       ├── junk_filter.py   # Temp, thumbnail, cache, hidden/system file detector
│   │       ├── device_detector.py # Metadata + folder-path heuristics + model normalizer
│   │       ├── screenshot_detector.py # Multi-signal weighted screenshot classifier
│   │       ├── date_resolver.py # Precedence-based true capture date resolver
│   │       ├── phash.py         # Perceptual hashing & near-duplicate clustering
│   │       ├── strategies.py    # Folder organization strategies & filename builder
│   │       └── ai_enricher.py   # Optional Gemini Vision/Video-keyframe analyzer (DB-only)
│   ├── ui/                      # PySide6 Views, ViewModels, Dialogs, Widgets
│   └── main.py                  # App entry point
├── tests/                       # Comprehensive pytest unit & integration suite
├── build.bat                    # Automated PyInstaller build script
└── installer.iss                # Inno Setup Windows installer script
```
```
