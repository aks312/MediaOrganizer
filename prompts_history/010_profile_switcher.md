# Iteration 010: Safe In-App Profile Switcher (Isolated Libraries in One App)

First, save this prompt verbatim as `prompts_history/010_profile_switcher.md` and update `prompts_history/README.md`.

CRITICAL NON-BREAKING RULES:
- ZERO SQLite schema changes. Keep the existing database schema version untouched.
- NEVER move, rename, copy, or modify the user's existing `%LOCALAPPDATA%\MediaVault\mediavault.db` or `settings.json`.
- The built-in `Default` profile MUST always point directly to `%LOCALAPPDATA%\MediaVault` so existing data, sources, AI cache, and `export_items` load identically on first launch.

---

## 1. Profile Registry & Path Resolution (`src/core/profiles.py`, `src/core/config.py`, `src/core/paths.py`, `src/main.py`)

1. **Create `src/core/profiles.py` (`ProfileManager`):**
   - Stores a lightweight registry at `%LOCALAPPDATA%\MediaVault\profiles.json` (or under `--base-dir` in tests):
     ```json
     {
       "active_profile_id": "default",
       "profiles": [
         {
           "id": "default",
           "name": "Default (My Media)",
           "data_dir": null,
           "is_default": true,
           "created_at": "..."
         }
       ]
     }
     ```
   - `data_dir: null` on `default` ALWAYS resolves to the root app data directory (`%LOCALAPPDATA%\MediaVault`).
   - Any newly created profile (e.g., `"Sister"`) gets a safe unique slug ID (`sister`), a dedicated isolated directory (`%LOCALAPPDATA%\MediaVault\profiles\sister\` by default, OR an optional user-chosen custom directory like `H:\Sister_Vault_Data`), and its own completely separate `mediavault.db`, `settings.json`, and `logs/`.
   - **Shared across all profiles:** Windows Credential Manager (`keyring`) Gemini API key and bundled `bin/` binaries (`exiftool.exe`, `ffprobe.exe`, `ffmpeg.exe`).
   - **Auto-Bootstrap:** If `profiles.json` does not exist on startup, create it silently with `default` active and zero interruption to the existing database.
   - **Safe Operations:**
     - `create_profile(name, custom_dir=None)`: validates non-empty unique name, creates isolated directory, registers profile.
     - `rename_profile(profile_id, new_name)`: updates display name (never renames/moves DB folder on disk so paths never break).
     - `delete_profile(profile_id, delete_catalog_files=True)`: **STRICTLY BLOCKED** for `default` and for the currently active profile. Never touches any user media folders—only removes the profile entry and (if confirmed) moves its isolated `mediavault.db`/`settings.json` directory to the Windows Recycle Bin (or deletes only `mediavault.db`/`settings.json`/`logs/` inside that profile directory).
2. **CLI Support (`src/main.py`):**
   - Support optional `--profile <id_or_name>` and `--data-dir <path>` flags so users can also create direct desktop shortcuts (e.g., `MediaVault.exe --profile sister`) without breaking default launch.
   - Update `--self-test` JSON output to include `"active_profile"`, `"profiles_count"`, and `"data_dir"`.

---

## 2. Clean, Crash-Proof Profile Switching Lifecycle (`src/main.py`, `src/ui/main_window.py`)

Prevent any Qt thread crashes, SQLite locks, or stale view caches when switching profiles:

1. **Central `AppSessionController` (in `src/main.py`):**
   - Manages creating and swapping `MainWindow` instances cleanly on the main Qt event loop.
   - When the user requests switching from Profile A to Profile B:
     1. **Active Job Guard:** If ANY background job is running (Scan, Dedup, pHash, AI Enrich, Build Plan, Export, Sync/Rearrange), **block the switch** and show a friendly info message: *"A task is currently running. Please wait for it to finish or cancel it before switching profiles."*
     2. Update `active_profile_id` in `profiles.json`.
     3. Temporarily set `app.setQuitOnLastWindowClosed(False)`.
     4. Perform full clean teardown of the current `MainWindow` (reuse the hardened `closeEvent` cleanup: bump refresh IDs, cancel & drain `_pool`, `_query_pool`, `_thumb_pool` via `waitForDone`, close persistent `ExifTool` process, clear thumbnail LRU cache, close SQLite connections, `deleteLater()`).
     5. Instantiate a brand-new `MainWindow` wired to Profile B's isolated `Config`, `Database`, and `Logger`, apply Profile B's saved theme, and call `show()`.
     6. Restore `app.setQuitOnLastWindowClosed(True)`.
   - Zero manual per-view cache resets needed—every tab starts 100% fresh with zero possibility of leaking rows or settings from Profile A into Profile B.

---

## 3. Sidebar Profile Switcher & Manage Profiles Dialog (`src/ui/main_window.py`, `src/ui/widgets/profile_dialog.py`, `src/ui/views/settings_view.py`)

1. **Compact Profile Switcher in Left Sidebar (`main_window.py`):**
   - Place a clean, compact **Profile** control block directly beneath the **MediaVault** logo/title in the sidebar (above `Dashboard`):
     - Label: `Active Library`
     - Dropdown (`QComboBox`) listing all profiles (`Default (My Media)`, `Sister`, etc.) + a subtle `Manage...` button (or gear icon button) right beside it.
     - Plain-English hover tooltips explaining that each profile has its own completely separate database, sources, settings, and export history.
   - **Impossible-to-Miss Window Title & Badge:**
     - Window title always displays the active profile: `MediaVault [Default (My Media)] — Local Media Organizer & Deduplicator` or `MediaVault [Sister] — Local Media Organizer & Deduplicator`.
     - For non-default profiles, give the sidebar profile pill a subtle distinct accent border/tint so you can tell at a glance which library is open.
2. **Manage Profiles Dialog (`src/ui/widgets/profile_dialog.py`):**
   - Clean themed dialog (inherits active Dark/Light QSS) showing all profiles (`Name | Active | Database Location | DB Size`) with actions:
     - **+ New Profile:** Prompt for Name (e.g., `Sister`) + optional custom storage folder (default: automatic inside `%LOCALAPPDATA%\MediaVault\profiles\<slug>`). Option checkbox: `Switch to this profile right away` (checked by default).
     - **Rename:** Rename any profile cleanly.
     - **Delete Profile:** Disabled on `Default` and on the active profile (with tooltip explaining why). Requires explicit confirmation clearly stating: *"Deletes only this profile's catalog database and settings — your photos and videos on disk are NEVER touched."*
3. **Settings View Confirmation (`settings_view.py`):**
   - Show `Active Profile: <name>` right above `Active SQLite DB: <exact path>` plus a `Manage Profiles...` button.

---

## 4. Automated Tests & Rebuilt Windows Executable

Add `tests/test_profile_switcher.py` thoroughly verifying:
1. **Zero-Impact Bootstrap:** Pre-populate a fake default `%LOCALAPPDATA%\MediaVault\mediavault.db` with sample rows -> initialize `ProfileManager` -> verify `Default` points to that exact DB with all rows intact and untouched.
2. **Complete Data Isolation:** Create profile `"Sister"` (both default path and custom path) -> verify its DB has `0` rows, independent `settings.json`, and adding/scanning files in `"Sister"` leaves `"Default"`'s DB and settings 100% untouched.
3. **Clean UI Switch Cycle:** In offscreen PySide6, boot `AppSessionController` on `Default`, switch to `Sister`, verify `windowTitle()` updates to `[Sister]` and DB path switches cleanly, then switch back to `Default` and verify original rows reappear with zero thread leaks or crashes.
4. **Safety Locks:**
   - Verify switching is blocked while a mock background job is active.
   - Verify deleting `Default` or the currently active profile is rejected.
   - Verify deleting an inactive profile removes only its catalog directory and never touches source/export media folders.
5. **CLI & Self-Test:** Verify `--profile` and `--self-test` JSON diagnostics (`active_profile`, `profiles_count`, `data_dir`).

Run `python -m pytest -v`, `python -m ruff check src tests`, rebuild via `build.bat`, run `dist\MediaVault\MediaVault.exe --self-test` (confirm exit `0`, `"status": "ok"`, existing schema version unchanged), and update `docs/PLAN.md` and `docs/DECISIONS.md`.
