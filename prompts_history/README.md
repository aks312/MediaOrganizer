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

## Recording Rule

When logging a new prompt iteration:
1. Copy the user's prompt verbatim under a `## Verbatim Prompt` section.
2. Do not rewrite, summarize away, or mutate prior history files.
3. Add a brief header (Date, Sequence, Related Milestones) and update the index table above.
