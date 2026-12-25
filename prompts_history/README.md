# Prompt History Convention

All user specifications and significant prompt iterations for **MediaVault** are stored verbatim in this folder for traceability and future audits.

## Naming Convention

`NNN_short_descriptive_slug.md`

- `NNN`: Zero-padded 3-digit sequence number (`001`, `002`, `003`, ...).
- `short_descriptive_slug`: Lowercase snake_case summary of the iteration.

## Index

| # | File | Date | Summary |
| --- | --- | --- | --- |
| 001 | [001_initial_specification.md](001_initial_specification.md) | 2026-12-24 | Initial MediaVault architecture, Phase 0 governance, tech stack, and modular plugin specification |
| 002 | [002_audit_hardening_and_testing.md](002_audit_hardening_and_testing.md) | 2026-12-25 | Deep code audit, edge-case hardening, expanded pytest suite, and real PyInstaller `--self-test` build |
| 003 | [003_ui_fixes_tree_preview_geolocation_reset.md](003_ui_fixes_tree_preview_geolocation_reset.md) | 2026-12-25 | Real-data bug fixes, lazy destination folder tree preview, ExifTool offline geolocation (schema v3), reset modes, and 180 GB scale hardening |
| 004 | [004_stability_metadata_ai_tree_fix.md](004_stability_metadata_ai_tree_fix.md) | 2026-12-25 | Crash logging, worker GC/cancel fixes, flat folder tree fix, metadata-only batched Gemini AI, XMP export preservation, UI polish, and Android codenames |
| 005 | [005_ai_actions_ux_polish_and_windows_tags.md](005_ai_actions_ux_polish_and_windows_tags.md) | 2026-12-25 | Smart AI skip & media-type counts, Review & Apply AI suggestions, Windows Explorer native tags, disabled button styling, and plain-English UX polish |

## Recording Rule

When logging a new prompt iteration:
1. Copy the user's prompt verbatim under a `## Verbatim Prompt` section.
2. Do not rewrite, summarize away, or mutate prior history files.
3. Add a brief header (Date, Sequence, Related Milestones) and update the index table above.
