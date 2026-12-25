# MediaVault Coding Standards & Engineering Rules

## 1. Python Version & Style

- Target **Python 3.12+** (verified on Python 3.13 on Windows).
- Use `from __future__ import annotations` where helpful for clean forward references.
- Follow **PEP 8** with a maximum line length of **100 characters**.
- Format and lint with `ruff` (configuration lives in `pyproject.toml`).

## 2. Type Hints & Data Structures

- Every public function, method, class attribute, and return type MUST include accurate type annotations.
- Prefer `dataclasses(slots=True, frozen=True)` for immutable DTOs and value objects passed between Core, Plugins, and UI.
- Prefer `pathlib.Path` over raw `str` paths internally; convert to extended-length Windows strings only at OS I/O boundaries via `src/core/paths.py`.
- Avoid `Any` unless interfacing with untyped external JSON payloads (narrow immediately after validation).

## 3. Docstrings & Documentation

- Use concise **Google-style docstrings** on all modules, classes, and public functions/methods.
- Explain *why* for non-obvious invariants (e.g., Win32 `FILETIME` epoch conversion, partial hash offset choices, screenshot signal weights).
- Keep `docs/PLAN.md`, `docs/DECISIONS.md`, and `README.md` synchronized as milestones complete.

## 4. Strict Layer Separation

- `src/core/` MUST remain domain-agnostic: zero imports from `src/plugins/` or `src/ui/`.
- `src/plugins/<domain>/` depends only on `src/core/` and domain-specific libraries.
- `src/ui/` contains presentation, Qt models, and worker orchestration — never embed core business logic inside Qt widgets or button click handlers.

## 5. Strict UI-Thread Separation

- NEVER perform recursive directory walks, file hashing, image decoding, ExifTool/ffprobe subprocess calls, Gemini HTTP requests, or file copying on the Qt main thread.
- All background tasks run via `QThreadPool` / `QRunnable` workers and communicate back exclusively via Qt signals (queued connections).
- Every long-running worker MUST accept a cancellation event and pause controller and exit promptly when canceled.

## 6. Logging Standards

- Use Python's standard `logging` module (`logger = logging.getLogger(__name__)`). Never use `print()` in application code.
- Log structured, actionable messages (include file path, operation stage, and exception detail on failures).
- **Never log secrets** (API keys, auth headers, keyring values). Mask sensitive values if ever referenced.
- Mirror `INFO+` logs to a rotating file in the app data `logs/` folder and to the GUI live log viewer via a thread-safe Qt handler.

## 7. Error Handling

- Never swallow exceptions silently with bare `except:` or `except Exception: pass`.
- Per-file failures during scanning, hashing, metadata extraction, AI enrichment, or export MUST be caught, logged, recorded in SQLite (with reason/error message), and allow the batch to continue safely.
- Critical infrastructure errors (unwritable destination root, database corruption, missing disk space) fail loudly and cleanly stop the current job without partial state corruption.
- External subprocesses (`exiftool`, `ffprobe`, `ffmpeg`) MUST enforce timeouts and avoid shell injection (`shell=False`, list arguments only).

## 8. Database Rules

- All SQL queries MUST use parameterized placeholders (`?`) — never interpolate file paths or user input into SQL strings.
- Schema changes MUST be added as numbered migrations in `src/core/database.py`.
- Keep transactions short and batch-oriented (e.g., commit every N files during scan/hash) so pause/resume checkpoints are durable and WAL files remain bounded.

## 9. Testing Discipline

- Every core module and plugin module requires unit tests under `tests/`.
- Tests MUST use isolated `tmp_path` directories and never modify real user files.
- Integration tests must assert source-directory immutability (exact file tree, sizes, hashes, and mtimes unchanged).
- GUI modules require an offscreen PySide6 smoke test (`QT_QPA_PLATFORM=offscreen`).
