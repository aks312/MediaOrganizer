# Prompt 005 — Smart AI Skip & Counts, Post-AI Classification Actions, Windows Explorer Tags & Friendly UX Polish

- **Sequence:** `005`
- **Date:** 2026-12-25
- **Related Milestones:** Schema v5, AI Breakdown Counters, Review & Apply AI Suggestions, Windows Explorer Native Details Tags, Disabled Button & Plain-English UX Polish

## Verbatim Prompt

```markdown
# Iteration 005: Smart AI Skip & Counts, Post-AI Classification Actions, Windows Explorer Tags & Friendly UX Polish

First, save this prompt verbatim as `prompts_history/005_ai_actions_ux_polish_and_windows_tags.md` and update `prompts_history/README.md`.

CRITICAL STABILITY RULE: A 35 GB real-world export just succeeded with zero issues. Do NOT refactor or break working core scanning, deduplication, folder tree planning, hash verification, or Win32 timestamp preservation logic. Keep all existing 90+ tests passing (updating UI label assertions only where text is intentionally simplified) and add new tests for every change below.

---

## 1. AI Enrichment: Strict Skip-Already-Enriched + Media-Type Breakdown Counters (`ai_enricher.py`, `database.py`, `ai_view.py`, `dashboard_view.py`)

1. **Never Re-Call Gemini for Already-Enriched Files:**
   - When the user clicks **Run AI Enrichment**, query ONLY unique canonical items (`blake3_hash`) that do NOT already have a valid successful row in `ai_enrichment` (i.e., exclude every hash that already succeeded, and explicitly exclude items with only error entries from being counted as "enriched").
   - Double-check at execution time inside `ai_enricher.py` so even across multiple sessions or overlapping scopes, an already-enriched `blake3_hash` is NEVER sent to the Gemini API again.
   - Add an optional checkbox/button: `Include previously failed items` (default **checked** so transient 503 failures automatically retry on the next run, while already-succeeded items are always skipped).
2. **Clear Enriched Counts by Media Type (Excluding Errors):**
   - Display a compact summary bar at the top of **AI Enrich** (and on the **Dashboard** AI card) showing strictly **successfully enriched** counts (NEVER counting error rows):
     - `Enriched: X total (A Photos · B Videos · C RAW · D Screenshots)`
     - `Remaining: Y unenriched`
     - `Failed / Retryable: Z errors`
   - Update these counts immediately on view load and as soon as an AI batch completes or is cancelled.
3. **Fix Blank `Sample File` Column (`ai_view.py`, `database.py`):**
   - Join `ai_enrichment` with the primary file record (`original_filename` / basename) so the `Sample File` column in **AI Enrich** always shows the actual filename (with full source path in the cell tooltip) instead of blank cells.

---

## 2. Post-AI Classification & Cleanup Helper ("Review & Apply AI Suggestions") (`ai_enricher.py`, `database.py`, `ai_view.py`, `duplicates_view.py`)

Add a **"Review & Apply AI Suggestions"** button in **AI Enrich** (enabled whenever enriched items have actionable suggestions that haven't been applied yet):

1. When clicked, compute a non-destructive summary of AI-suggested updates from `ai_enrichment` (strictly DB-only; originals remain read-only) grouped into selectable categories inside a clean review dialog:
   - **Screenshots:** Items where `is_screenshot_ai = 1` that are not yet marked `is_screenshot = 1`.
   - **Trash / Junk / Thumbnails:** Items where `is_junk_ai = 1` (e.g., cache thumbnails, stickers, corrupted/junk UI artifacts) that are not yet marked `is_junk = 1`.
   - **Improved Device Names:** Items where current `device_name` is `Unknown` / `UnknownDevice` or an unnormalized code and `normalized_device_ai` provides a cleaner device name.
   - **Possible Duplicate / Burst Groups (Review Flag Only):** Group items that share the same capture date/minute window + same device + nearly identical AI event/scene/caption (or same filename stem with different sizes) and flag them as **AI-Suggested Similar Groups** visible in the **Duplicates** tab for manual review (NEVER auto-skip or auto-delete these without user approval).
2. Show the user exact counts and a preview table (`File | Current Value | AI Suggestion | Reason`) with checkboxes per category and per row.
3. Clicking **Apply Selected Suggestions** updates SQLite, marks those suggestions as applied (so they aren't repeatedly prompted), immediately recalculates `export_bucket` and `planned_export_path`, and refreshes Dashboard, Catalog, Duplicates, and Preview & Export.

---

## 3. Make Exported Metadata Visible in Windows File Explorer Properties (`metadata.py`, `exporter.py`, `docs/DECISIONS.md`)

Keep all existing industry-standard XMP tags (`XMP-xmpMM:PreservedFileName`, `XMP-dc:Description`, `XMP-dc:Subject`, `XMP-iptcExt:Event`, `XMP-photoshop:City/State/Country`) AND mirror human-readable tags into Windows File Explorer's native **Properties -> Details** fields on **exported copies ONLY** (never touching source files):

1. **For JPEG / TIFF exports (via ExifTool):**
   - `EXIF:XPTitle` / `XMP-dc:Title` <- AI `detected_event` (or clean caption/location title)
   - `EXIF:XPComment` & `EXIF:ImageDescription` <- AI `summary_caption` + `" | Original: <original_filename>"` (or `"Original: <original_filename>"` when not AI-enriched)
   - `EXIF:XPKeywords` & `IPTC:Keywords` <- semicolon/list of AI tags + resolved `City`, `State`, `Country`, and `Device`
2. **For MP4 / MOV video exports (via ExifTool, best-effort without failing export):**
   - `QuickTime:Title` <- AI `detected_event` (when present)
   - `QuickTime:Comment` & `QuickTime:Description` <- AI `summary_caption` + `" | Original: <original_filename>"`
   - `Keys:Keywords` / `UserData:Keywords` (where supported)
3. **Strict Date Safety:**
   - NEVER modify `EXIF:DateTimeOriginal`, `EXIF:CreateDate`, or `QuickTime:MediaCreateDate`.
   - ALWAYS restore original Win32 `CreationTime`, `LastWriteTime`, and `LastAccessTime` AFTER ExifTool finishes writing XMP.
4. Add a small note/tooltip in **Preview & Export** explaining that JPEG/MP4 tags show directly in Windows Explorer -> Properties -> Details (Title, Tags, Comments), while RAW/PNG/HEIC tags are preserved in universal XMP/sidecars readable by Lightroom, DigiKam, Immich, and ExifTool.

---

## 4. Plain-English UX Wording, Hover Tooltips & Visual Polish (`theme.py`, `src/ui/views/*.py`, `src/ui/widgets/common.py`)

1. **Disabled Cancel & Pause Button Styling (`theme.py`):**
   - Fix disabled `Cancel` buttons so they do NOT appear bright red when inactive.
   - Style disabled danger/cancel buttons (`QPushButton#cancelButton:disabled` or `QPushButton[role="danger"]:disabled`) with a clearly muted, desaturated dark-gray/faded-rose background, dimmed text, and subtle border so users immediately tell at a glance when Cancel is inactive vs. active bright red during a running job. Apply the same clear disabled visual treatment to `Pause` and primary action buttons.
2. **Everyday User-Friendly Wording Across All 8 Views:**
   - Replace developer/technical jargon in visible UI labels with clear everyday wording, moving technical details into hover tooltips:
     - `"Skip exact BLAKE3 duplicates"` -> `"Skip exact duplicate files"`
     - `"Embed XMP via ExifTool (auto sidecar fallback)"` -> `"Save original name & tags inside exported files"`
     - `"Preserve Win32 C/M/A timestamps"` -> `"Keep original Created & Modified dates"`
     - `"Use capture date for timestamps"` -> `"Set file dates to photo taken date"`
     - `"Write AI metadata (summary, tags, event) to exported XMP"` -> `"Include AI summary, tags & event in exported files"`
     - `"Run Full Pipeline (Scan + Dedup + Metadata)"` -> `"Scan Folders & Find Duplicates"`
     - `"pHash max Hamming distance"` -> `"Visual similarity strictness"`
     - `"Resume / skip already verified destination files"` -> `"Resume export (skip files already copied)"`
     - `"Build Preview Plan (Dry-Run)"` -> `"Preview Organized Folders"`
     - `"Execute Verified Export"` -> `"Copy Files to Destination"`
3. **Rich Hover Tooltips Everywhere (`setToolTip`):**
   - Add concise, helpful plain-English hover tooltips (`setToolTip`) to EVERY button, checkbox, dropdown, KPI card, and setting across all 8 tabs (explaining what it does, whether originals are safe, and when to use it—plus optional technical notes like "Uses BLAKE3 hash" or "Writes Windows Explorer Title/Tags/Comments + XMP" at the end of the tooltip for power users).
4. **Fix Clipped Controls (`ai_view.py`, `export_view.py`, `scan_view.py`):**
   - Give `Model` and `Scope` dropdowns in **AI Enrich** sufficient minimum width / stretch so text like `gemini-2.5-flash` is never cut off on the left or right.
   - Ensure no checkbox labels in **Preview & Export** or **Scan & Sources** are clipped at 1280px+ window widths (wrap cleanly into rows or tighten wording).

---

## 5. Automated Tests & Rebuilt Windows Executable

Add/update pytest tests verifying every single requirement:
1. `test_ai_enricher.py`:
   - Confirm running AI enrichment twice calls the API ONLY for unenriched `blake3_hash` items (0 duplicate calls for already-enriched items).
   - Confirm media-type enriched breakdown counts (`photos`, `videos`, `raw`, `screenshots`) strictly exclude error rows and report `remaining` + `failed` accurately.
   - Confirm `Sample File` filename is populated in the AI results query/table (never blank).
   - Confirm **Apply AI Suggestions** updates `is_screenshot`, `is_junk`, `device_name`, flags AI-similar duplicate candidates without auto-deleting, and recalculates `planned_export_path`.
2. `test_export_tree_and_xmp.py`:
   - Export a synthetic JPEG with AI metadata + geolocation using real `bin/exiftool.exe`, read back `EXIF:XPTitle`, `EXIF:XPComment`, `EXIF:XPKeywords`, `IPTC:Keywords`, and `XMP-xmpMM:PreservedFileName`, AND assert `EXIF:DateTimeOriginal` and Win32 `CreationTime`/`LastWriteTime` remain strictly unchanged.
3. `test_ui_interactions.py`:
   - Verify every primary button/checkbox/dropdown has a non-empty `toolTip()`.
   - Verify disabled `Cancel` button QSS uses distinct muted disabled styling (not bright active red).
   - Verify `Sample File` column renders non-empty filenames in `AIEnrichView`.

Run `python -m pytest -v`, `python -m ruff check src tests`, rebuild via `build.bat`, run `dist\MediaVault\MediaVault.exe --self-test`, and update `docs/PLAN.md` and `docs/DECISIONS.md`.
```
