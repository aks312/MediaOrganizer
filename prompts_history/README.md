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
| 006 | [006_scale_fixes_reclassify_logo_and_safe_dedup_delete.md](006_scale_fixes_reclassify_logo_and_safe_dedup_delete.md) | 2026-12-25 | 42k+ SQLite chunking & indexes, AI suggestions sync & JSON split, junk hardening & bulk/category re-check, brand icon, and multi-locked Recycle Bin cleanup |
| 007 | [007_async_ui_db_turbo_and_folder_presets.md](007_async_ui_db_turbo_and_folder_presets.md) | 2026-12-25 | SQLite v6 hot/cold raw metadata split + FTS5 + lock-free WAL reads, zero-freeze async UI with throttled progress & debounced search, paginated AI table, and 5 new quick-lookup folder presets |
| 008 | [008_devices_tab_platform_rearrange_and_persistent_dedup.md](008_devices_tab_platform_rearrange_and_persistent_dedup.md) | 2026-12-25 | 5-layer device recognition & Devices tab, device aliases, platform subfolder dropdown, bucket_device_year_month, safe in-place destination rearranger, and permanent dedup memory across removed/deleted sources (schema v7) |
| 009 | [009_video_consensus_presets_sync_and_per_source_dest.md](009_video_consensus_presets_sync_and_per_source_dest.md) | 2026-12-25 | Deep video & folder-consensus device engine, downloaded video detection, Lightroom/Photoshop preset junk cleanup, Sync & Rearrange Destination (Recycle Bin junk), and per-source custom destinations with per-destination dedup (schema v8) |
| 010 | [010_isolated_instances_portable_mode.md](010_isolated_instances_portable_mode.md) | 2026-12-26 | Isolated instances via `--data-dir` and `--name`, automatic `portable.flag` mode, sidebar profile badge & window title indicator, shared Credential Manager keyring, and `--self-test` instance fields |
| 010b | [010_profile_switcher.md](010_profile_switcher.md) | 2026-12-26 | Safe in-app Profile Switcher (`ProfileManager`, `AppSessionController`, sidebar library selector, Manage Profiles dialog, `--profile` flag, zero schema changes) |

## Recording Rule

When logging a new prompt iteration:
1. Copy the user's prompt verbatim under a `## Verbatim Prompt` section.
2. Do not rewrite, summarize away, or mutate prior history files.
3. Add a brief header (Date, Sequence, Related Milestones) and update the index table above.
