# Iteration 010: Isolated Instances via `--data-dir`, `--name` & Auto Portable Mode

First, save this prompt verbatim as `prompts_history/010_isolated_instances_portable_mode.md` and update `prompts_history/README.md`.

CRITICAL RULE: Zero SQLite schema changes. Keep default behavior 100% identical when launched normally (still uses `%LOCALAPPDATA%\MediaVault`).

---

## 1. Isolated Data Directory & Instance Labeling (`config.py`, `paths.py`, `logging_config.py`, `main.py`, `main_window.py`)

1. **CLI Flags (`src/main.py`):**
   - `--data-dir <path>`: Overrides the base data directory for `mediavault.db`, `settings.json`, and `logs/` (auto-creates the directory if missing).
   - `--name <label>`: Optional instance label (e.g., `--name "Sister"`).
2. **Automatic Portable Mode (`config.py` / `paths.py`):**
   - If `--data-dir` is NOT passed, check whether a file named `portable.flag` exists in the same directory as `MediaVault.exe` (or project root in dev mode).
   - If `portable.flag` exists, automatically resolve the data directory to `<app_dir>/data/` (creating it if needed) instead of `%LOCALAPPDATA%\MediaVault`.
   - If `portable.flag` contains a non-empty first line of text (e.g., `Sister Media`), automatically use that line as the default `--name` instance label.
3. **Visual Instance Separation (`main_window.py`, `settings_view.py`):**
   - When an instance name is set (via `--name` or `portable.flag`), display it clearly in:
     - The window title: `MediaVault [Sister Media] — Local Media Organizer & Deduplicator`
     - A subtle pill/badge under the sidebar title (`Profile: Sister Media` or `Portable Mode`)
     - `Settings -> Active SQLite DB` (already shows exact DB path — verify it updates to the overridden path!).
   - Keep Windows Credential Manager (`keyring`) shared cleanly so the saved Gemini API key works automatically in isolated instances without re-entering it.
4. **Update `--self-test` Output (`main.py`):**
   - Include `"data_dir"`, `"portable_mode"`, and `"instance_name"` in the `--self-test` JSON output.
5. **Helper Template (`README.md`):**
   - Document clearly in `README.md` how to launch a completely separate library in 10 seconds using either `portable.flag` or a `.bat` shortcut:
     `MediaVault.exe --data-dir "H:\Sister_Media_Catalog" --name "Sister"`

---

## 2. Automated Tests & Rebuild

Add `tests/test_isolated_instances.py` verifying:
- Default launch resolves to `%LOCALAPPDATA%\MediaVault`.
- `--data-dir` isolates `mediavault.db`, `settings.json`, and `logs/` completely from default `%LOCALAPPDATA%\MediaVault`.
- `portable.flag` (both empty and with a label line) auto-switches to `<app_dir>/data/` and sets the instance label.
- `MainWindow` displays `[InstanceName]` in `windowTitle()` when set.

Run `python -m pytest -v`, `python -m ruff check src tests`, rebuild via `build.bat`, verify both `MediaVault.exe --self-test` and `MediaVault.exe --data-dir "<temp>" --name "Test" --self-test` exit `0` with isolated paths, and update `docs/PLAN.md`.
