"""SQLite WAL-mode connection manager, schema migrations, and generic repository."""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .logging_config import get_logger
from .plugin_base import EnrichmentResult, FileRecord, MetadataRecord

logger = get_logger(__name__)


def utc_now_iso() -> str:
    """Return current UTC time formatted as ISO-8601 string."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


_MIGRATION_V1 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    recursive INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL,
    last_scanned_at TEXT
);

CREATE TABLE IF NOT EXISTS scan_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plugin_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    total_files INTEGER NOT NULL DEFAULT 0,
    scanned_files INTEGER NOT NULL DEFAULT 0,
    junk_files INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    last_checkpoint_path TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_folder_id INTEGER NOT NULL REFERENCES source_folders(id) ON DELETE CASCADE,
    abs_path TEXT NOT NULL UNIQUE,
    rel_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    extension TEXT NOT NULL,
    file_type TEXT NOT NULL,
    category TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER NOT NULL,
    atime_ns INTEGER NOT NULL,
    scan_status TEXT NOT NULL DEFAULT 'discovered',
    is_junk INTEGER NOT NULL DEFAULT 0,
    junk_reason TEXT NOT NULL DEFAULT '',
    partial_hash TEXT,
    blake3_hash TEXT,
    hash_stage INTEGER NOT NULL DEFAULT 0,
    pair_group_id TEXT,
    first_seen_session_id INTEGER REFERENCES scan_sessions(id) ON DELETE SET NULL,
    last_seen_session_id INTEGER REFERENCES scan_sessions(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_size ON files(file_size);
CREATE INDEX IF NOT EXISTS idx_files_partial_hash ON files(partial_hash);
CREATE INDEX IF NOT EXISTS idx_files_blake3_hash ON files(blake3_hash);
CREATE INDEX IF NOT EXISTS idx_files_category ON files(category, is_junk);
CREATE INDEX IF NOT EXISTS idx_files_source ON files(source_folder_id);
CREATE INDEX IF NOT EXISTS idx_files_pair ON files(pair_group_id);

CREATE TABLE IF NOT EXISTS media_metadata (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    capture_date TEXT,
    date_source TEXT NOT NULL DEFAULT 'none',
    date_confidence TEXT NOT NULL DEFAULT 'none',
    camera_make TEXT,
    camera_model TEXT,
    normalized_device TEXT,
    device_source TEXT NOT NULL DEFAULT 'none',
    width INTEGER,
    height INTEGER,
    duration_sec REAL,
    video_codec TEXT,
    audio_codec TEXT,
    frame_rate REAL,
    gps_lat REAL,
    gps_lon REAL,
    orientation TEXT,
    is_screenshot INTEGER NOT NULL DEFAULT 0,
    screenshot_score REAL NOT NULL DEFAULT 0.0,
    screenshot_signals_json TEXT NOT NULL DEFAULT '{}',
    phash TEXT,
    dhash TEXT,
    raw_exif_json TEXT NOT NULL DEFAULT '{}',
    raw_ffprobe_json TEXT NOT NULL DEFAULT '{}',
    extractor_used TEXT NOT NULL DEFAULT 'none',
    extracted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_meta_date ON media_metadata(capture_date);
CREATE INDEX IF NOT EXISTS idx_meta_device ON media_metadata(normalized_device);
CREATE INDEX IF NOT EXISTS idx_meta_screenshot ON media_metadata(is_screenshot);
CREATE INDEX IF NOT EXISTS idx_meta_phash ON media_metadata(phash);

CREATE TABLE IF NOT EXISTS dedup_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_type TEXT NOT NULL,
    group_key TEXT NOT NULL UNIQUE,
    keeper_file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    member_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    reclaimable_bytes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dedup_members (
    group_id INTEGER NOT NULL REFERENCES dedup_groups(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    is_keeper INTEGER NOT NULL DEFAULT 0,
    distance INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, file_id)
);

CREATE INDEX IF NOT EXISTS idx_dedup_members_file ON dedup_members(file_id);

CREATE TABLE IF NOT EXISTS ai_enrichment (
    blake3_hash TEXT PRIMARY KEY,
    model_name TEXT NOT NULL,
    caption TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    category TEXT NOT NULL DEFAULT '',
    event_label TEXT NOT NULL DEFAULT '',
    scene_type TEXT NOT NULL DEFAULT '',
    quality_notes TEXT NOT NULL DEFAULT '',
    raw_response_json TEXT NOT NULL DEFAULT '{}',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    enriched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS export_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    naming_template TEXT NOT NULL,
    destination_root TEXT NOT NULL,
    is_dry_run INTEGER NOT NULL DEFAULT 1,
    write_xmp INTEGER NOT NULL DEFAULT 0,
    preserve_timestamps INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    planned_count INTEGER NOT NULL DEFAULT 0,
    copied_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    conflict_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS export_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    export_run_id INTEGER NOT NULL REFERENCES export_runs(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    source_path TEXT NOT NULL,
    destination_path TEXT NOT NULL,
    collision_action TEXT NOT NULL,
    status TEXT NOT NULL,
    source_hash TEXT,
    dest_hash TEXT,
    xmp_written INTEGER NOT NULL DEFAULT 0,
    timestamps_applied INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    processed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_export_items_run ON export_items(export_run_id);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_MIGRATION_V2 = """
ALTER TABLE files ADD COLUMN export_bucket TEXT NOT NULL DEFAULT '';
ALTER TABLE files ADD COLUMN planned_export_path TEXT NOT NULL DEFAULT '';
ALTER TABLE export_items ADD COLUMN verified_copy_hash_match INTEGER NOT NULL DEFAULT 0;
ALTER TABLE export_items ADD COLUMN post_xmp_hash TEXT;
ALTER TABLE export_items ADD COLUMN sidecar_path TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS scan_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES scan_sessions(id) ON DELETE CASCADE,
    abs_path TEXT NOT NULL,
    error_type TEXT NOT NULL,
    error_message TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_item_errors (
    blake3_hash TEXT PRIMARY KEY,
    abs_path TEXT NOT NULL,
    model_name TEXT NOT NULL,
    error_message TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""

_MIGRATION_V3 = """
ALTER TABLE media_metadata ADD COLUMN location_place TEXT;
ALTER TABLE media_metadata ADD COLUMN location_city TEXT;
ALTER TABLE media_metadata ADD COLUMN location_district TEXT;
ALTER TABLE media_metadata ADD COLUMN location_state TEXT;
ALTER TABLE media_metadata ADD COLUMN location_country TEXT;
ALTER TABLE media_metadata ADD COLUMN location_country_code TEXT;
ALTER TABLE media_metadata ADD COLUMN location_source TEXT;
CREATE INDEX IF NOT EXISTS idx_meta_location ON media_metadata(location_country, location_state, location_city);
"""

_MIGRATION_V4 = """
ALTER TABLE ai_enrichment ADD COLUMN normalized_device_ai TEXT NOT NULL DEFAULT '';
ALTER TABLE ai_enrichment ADD COLUMN is_screenshot_ai INTEGER;
ALTER TABLE ai_enrichment ADD COLUMN is_junk_ai INTEGER;

CREATE TABLE IF NOT EXISTS ai_tags (
    blake3_hash TEXT NOT NULL REFERENCES ai_enrichment(blake3_hash) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (blake3_hash, tag)
);
CREATE INDEX IF NOT EXISTS idx_ai_tags_tag ON ai_tags(tag);
"""

_MIGRATION_V5 = """
ALTER TABLE ai_enrichment ADD COLUMN suggestions_applied INTEGER NOT NULL DEFAULT 0;
"""

_MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "Initial MediaVault schema (WAL, core catalog, dedup, AI, export)", _MIGRATION_V1),
    (2, "Hardening v2: planned export columns, post-XMP hash audit, scan & AI error tables", _MIGRATION_V2),
    (3, "Geolocation v3: offline ExifTool/IPTC location columns and location index", _MIGRATION_V3),
    (4, "Metadata-only AI v4: normalized ai_tags table and AI refinement columns", _MIGRATION_V4),
    (5, "AI workflow v5: suggestions_applied flag for Review & Apply suggestions", _MIGRATION_V5),
]


class DatabaseManager:
    """Thread-safe SQLite manager using WAL mode, migrations, and repository methods."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._local = threading.local()
        self._all_connections: list[sqlite3.Connection] = []
        self._conn_registry_lock = threading.Lock()
        self._migrate()

    def _get_connection(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        self._local.conn = conn
        with self._conn_registry_lock:
            self._all_connections.append(conn)
        return conn

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a thread-local SQLite connection for read queries."""
        yield self._get_connection()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute a serialized write transaction safe across concurrent worker threads."""
        with self._write_lock:
            conn = self._get_connection()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def close_all(self) -> None:
        """Close all opened thread-local SQLite connections."""
        with self._conn_registry_lock:
            for conn in self._all_connections:
                try:
                    conn.close()
                except sqlite3.Error as exc:
                    logger.debug("Error closing SQLite connection: %s", exc)
            self._all_connections.clear()
        if hasattr(self._local, "conn"):
            delattr(self._local, "conn")

    def _migrate(self) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL,
                    description TEXT NOT NULL
                )
                """
            )
            applied = {
                row["version"]
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for version, desc, sql in _MIGRATIONS:
                if version in applied:
                    continue
                for statement in _split_sql(sql):
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, ?, ?)",
                    (version, utc_now_iso(), desc),
                )
                logger.info("Applied DB migration v%d: %s", version, desc)

    # ------------------------------------------------------------------
    # Source Folders
    # ------------------------------------------------------------------
    def add_source_folder(self, path: str, label: str = "", recursive: bool = True) -> int:
        """Register (or re-enable) a read-only source folder and return its row ID."""
        now = utc_now_iso()
        norm_label = label or Path(path).name or path
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO source_folders(path, label, enabled, recursive, added_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(path) DO UPDATE SET enabled=1, recursive=excluded.recursive
                """,
                (path, norm_label, int(recursive), now),
            )
            row = conn.execute("SELECT id FROM source_folders WHERE path = ?", (path,)).fetchone()
            return int(row["id"])

    def list_source_folders(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        """List configured source folders."""
        sql = "SELECT * FROM source_folders"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with self.read_connection() as conn:
            return [dict(r) for r in conn.execute(sql).fetchall()]

    def set_source_folder_enabled(self, folder_id: int, enabled: bool) -> None:
        """Enable or disable a source folder without deleting its catalog history."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE source_folders SET enabled = ? WHERE id = ?",
                (int(enabled), folder_id),
            )

    def remove_source_folder(self, folder_id: int) -> None:
        """Remove a source folder record and its cataloged rows (never touches disk)."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM source_folders WHERE id = ?", (folder_id,))

    def mark_source_scanned(self, folder_id: int) -> None:
        """Update ``last_scanned_at`` for a source folder."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE source_folders SET last_scanned_at = ? WHERE id = ?",
                (utc_now_iso(), folder_id),
            )

    # ------------------------------------------------------------------
    # Scan Sessions
    # ------------------------------------------------------------------
    def create_scan_session(self, plugin_id: str, notes: str = "") -> int:
        """Create a running scan session and return its ID."""
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO scan_sessions(plugin_id, status, started_at, notes)
                VALUES (?, 'running', ?, ?)
                """,
                (plugin_id, utc_now_iso(), notes),
            )
            return int(cur.lastrowid)

    def update_scan_session(
        self,
        session_id: int,
        *,
        status: str | None = None,
        total_files: int | None = None,
        scanned_files: int | None = None,
        junk_files: int | None = None,
        error_count: int | None = None,
        last_checkpoint_path: str | None = None,
        notes: str | None = None,
        finished: bool = False,
    ) -> None:
        """Update scan session progress checkpoint or completion status."""
        fields: list[str] = []
        params: list[Any] = []
        mapping = {
            "status": status,
            "total_files": total_files,
            "scanned_files": scanned_files,
            "junk_files": junk_files,
            "error_count": error_count,
            "last_checkpoint_path": last_checkpoint_path,
            "notes": notes,
        }
        for col, val in mapping.items():
            if val is not None:
                fields.append(f"{col} = ?")
                params.append(val)
        if finished:
            fields.append("finished_at = ?")
            params.append(utc_now_iso())
        if not fields:
            return
        params.append(session_id)
        with self.transaction() as conn:
            conn.execute(f"UPDATE scan_sessions SET {', '.join(fields)} WHERE id = ?", params)

    def list_scan_sessions(self, limit: int = 25) -> list[dict[str, Any]]:
        """Return recent scan sessions."""
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM scan_sessions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Files Catalog
    # ------------------------------------------------------------------
    def get_existing_file_signatures(self, source_folder_id: int) -> dict[str, tuple[int, int, int]]:
        """Return map ``abs_path -> (id, file_size, mtime_ns)`` for fast resumable scans."""
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT id, abs_path, file_size, mtime_ns FROM files WHERE source_folder_id = ?",
                (source_folder_id,),
            ).fetchall()
            return {
                row["abs_path"]: (int(row["id"]), int(row["file_size"]), int(row["mtime_ns"]))
                for row in rows
            }

    def upsert_files_batch(self, records: list[FileRecord], session_id: int) -> int:
        """Bulk upsert scanned ``FileRecord`` rows in a single transaction."""
        if not records:
            return 0
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO files(
                    source_folder_id, abs_path, rel_path, file_name, extension,
                    file_type, category, file_size, mtime_ns, ctime_ns, atime_ns,
                    scan_status, is_junk, junk_reason, pair_group_id,
                    first_seen_session_id, last_seen_session_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'scanned', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(abs_path) DO UPDATE SET
                    rel_path = excluded.rel_path,
                    file_name = excluded.file_name,
                    extension = excluded.extension,
                    file_type = excluded.file_type,
                    category = excluded.category,
                    file_size = excluded.file_size,
                    mtime_ns = excluded.mtime_ns,
                    ctime_ns = excluded.ctime_ns,
                    atime_ns = excluded.atime_ns,
                    scan_status = 'scanned',
                    is_junk = excluded.is_junk,
                    junk_reason = excluded.junk_reason,
                    pair_group_id = COALESCE(excluded.pair_group_id, files.pair_group_id),
                    last_seen_session_id = excluded.last_seen_session_id,
                    updated_at = excluded.updated_at,
                    partial_hash = CASE
                        WHEN files.file_size != excluded.file_size OR files.mtime_ns != excluded.mtime_ns
                        THEN NULL ELSE files.partial_hash END,
                    blake3_hash = CASE
                        WHEN files.file_size != excluded.file_size OR files.mtime_ns != excluded.mtime_ns
                        THEN NULL ELSE files.blake3_hash END,
                    hash_stage = CASE
                        WHEN files.file_size != excluded.file_size OR files.mtime_ns != excluded.mtime_ns
                        THEN 0 ELSE files.hash_stage END
                """,
                [
                    (
                        r.source_folder_id,
                        r.abs_path,
                        r.rel_path,
                        r.file_name,
                        r.extension,
                        r.file_type,
                        r.category,
                        r.file_size,
                        r.mtime_ns,
                        r.ctime_ns,
                        r.atime_ns,
                        int(r.is_junk),
                        r.junk_reason,
                        r.pair_group_id,
                        session_id,
                        session_id,
                        now,
                    )
                    for r in records
                ],
            )
        return len(records)

    def mark_files_seen_batch(self, file_ids: list[int], session_id: int) -> None:
        """Update ``last_seen_session_id`` for unchanged checkpointed files."""
        if not file_ids:
            return
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE files SET last_seen_session_id = ? WHERE id = ?",
                [(session_id, fid) for fid in file_ids],
            )

    def update_pair_groups(self, updates: list[tuple[str, int]]) -> None:
        """Assign Live Photo ``pair_group_id`` values to file IDs."""
        if not updates:
            return
        with self.transaction() as conn:
            conn.executemany("UPDATE files SET pair_group_id = ? WHERE id = ?", updates)

    def update_partial_hashes(self, updates: list[tuple[str, int]]) -> None:
        """Persist stage-1 partial BLAKE3 hashes."""
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE files SET partial_hash = ?, hash_stage = MAX(hash_stage, 1), updated_at = ? WHERE id = ?",
                [(h, now, fid) for h, fid in updates],
            )

    def update_full_hashes(self, updates: list[tuple[str, int]]) -> None:
        """Persist stage-2 full BLAKE3 hashes."""
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE files SET blake3_hash = ?, hash_stage = 2, updated_at = ? WHERE id = ?",
                [(h, now, fid) for h, fid in updates],
            )

    def mark_hash_stage_unique(self, file_ids: list[int]) -> None:
        """Mark unique-size files as checked at stage 0 (no read needed)."""
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE files SET hash_stage = MAX(hash_stage, 1), updated_at = ? WHERE id = ?",
                [(now, fid) for fid in file_ids],
            )

    def fetch_non_junk_files(self, *, only_missing_metadata: bool = False) -> list[FileRecord]:
        """Return non-junk files as typed ``FileRecord`` instances."""
        sql = """
            SELECT f.* FROM files f
            LEFT JOIN media_metadata m ON m.file_id = f.id
            WHERE f.is_junk = 0
        """
        if only_missing_metadata:
            sql += " AND m.file_id IS NULL"
        sql += " ORDER BY f.id ASC"
        with self.read_connection() as conn:
            return [row_to_file_record(r) for r in conn.execute(sql).fetchall()]

    def fetch_files_by_ids(self, file_ids: list[int]) -> list[FileRecord]:
        """Fetch specific file records by ID."""
        if not file_ids:
            return []
        placeholders = ",".join("?" for _ in file_ids)
        with self.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM files WHERE id IN ({placeholders})", file_ids
            ).fetchall()
            return [row_to_file_record(r) for r in rows]

    def query_catalog(
        self,
        *,
        search: str = "",
        category: str = "",
        include_junk: bool = False,
        only_screenshots: bool = False,
        only_duplicates: bool = False,
        only_unique: bool = True,
        device: str = "",
        limit: int = 5000,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Query lightweight joined catalog rows (excludes heavy raw JSON blobs).

        Defaults to ``only_unique=True`` so duplicate occurrences collapse onto their
        primary/keeper row with a ``copy_count`` badge.
        """
        where_sql, params = self._build_catalog_where(
            search=search,
            category=category,
            include_junk=include_junk,
            only_screenshots=only_screenshots,
            only_duplicates=only_duplicates,
            only_unique=only_unique,
            device=device,
        )
        sql = f"""
            SELECT
                f.id, f.source_folder_id, f.abs_path, f.rel_path, f.file_name, f.extension,
                f.file_type, f.category, f.file_size, f.mtime_ns, f.ctime_ns, f.atime_ns,
                f.is_junk, f.junk_reason, f.blake3_hash, f.pair_group_id,
                f.export_bucket, f.planned_export_path,
                COALESCE(
                    (SELECT COUNT(*) FROM files f2
                     WHERE f2.is_junk = 0 AND f2.blake3_hash IS NOT NULL AND f2.blake3_hash = f.blake3_hash),
                    1
                ) AS copy_count,
                m.capture_date, m.date_source, m.date_confidence,
                m.camera_make, m.camera_model, m.normalized_device,
                m.width, m.height, m.duration_sec, m.video_codec, m.audio_codec,
                m.frame_rate, m.gps_lat, m.gps_lon,
                m.location_place, m.location_city, m.location_district,
                m.location_state, m.location_country, m.location_country_code, m.location_source,
                m.is_screenshot, m.screenshot_score,
                m.phash, m.dhash, m.extractor_used,
                ai.caption AS ai_caption, ai.tags_json AS ai_tags_json,
                ai.category AS ai_category, ai.event_label AS ai_event_label,
                ai.scene_type AS ai_scene_type
            FROM files f
            LEFT JOIN media_metadata m ON m.file_id = f.id
            LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
            WHERE {where_sql}
            ORDER BY COALESCE(m.capture_date, '') DESC, f.file_name ASC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        with self.read_connection() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def count_catalog(
        self,
        *,
        search: str = "",
        category: str = "",
        include_junk: bool = False,
        only_screenshots: bool = False,
        only_duplicates: bool = False,
        only_unique: bool = True,
        device: str = "",
    ) -> int:
        """Return total matching row count for paginated catalog browsing."""
        where_sql, params = self._build_catalog_where(
            search=search,
            category=category,
            include_junk=include_junk,
            only_screenshots=only_screenshots,
            only_duplicates=only_duplicates,
            only_unique=only_unique,
            device=device,
        )
        sql = f"""
            SELECT COUNT(*) AS cnt
            FROM files f
            LEFT JOIN media_metadata m ON m.file_id = f.id
            LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
            WHERE {where_sql}
        """
        with self.read_connection() as conn:
            row = conn.execute(sql, params).fetchone()
            return int(row["cnt"] or 0)

    def get_file_detail(self, file_id: int) -> dict[str, Any] | None:
        """Fetch full detail record (including raw metadata JSON & copy count) on demand."""
        with self.read_connection() as conn:
            row = conn.execute(
                """
                SELECT
                    f.*,
                    COALESCE(
                        (SELECT COUNT(*) FROM files f2
                         WHERE f2.is_junk = 0 AND f2.blake3_hash IS NOT NULL AND f2.blake3_hash = f.blake3_hash),
                        1
                    ) AS copy_count,
                    m.capture_date, m.date_source, m.date_confidence,
                    m.camera_make, m.camera_model, m.normalized_device, m.device_source,
                    m.width, m.height, m.duration_sec, m.video_codec, m.audio_codec,
                    m.frame_rate, m.gps_lat, m.gps_lon,
                    m.location_place, m.location_city, m.location_district,
                    m.location_state, m.location_country, m.location_country_code, m.location_source,
                    m.orientation, m.is_screenshot, m.screenshot_score, m.screenshot_signals_json,
                    m.phash, m.dhash, m.raw_exif_json, m.raw_ffprobe_json, m.extractor_used,
                    ai.caption AS ai_caption, ai.tags_json AS ai_tags_json,
                    ai.category AS ai_category, ai.event_label AS ai_event_label,
                    ai.scene_type AS ai_scene_type, ai.quality_notes AS ai_quality_notes
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
                WHERE f.id = ?
                """,
                (file_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    @staticmethod
    def _build_catalog_where(
        *,
        search: str,
        category: str,
        include_junk: bool,
        only_screenshots: bool,
        only_duplicates: bool,
        only_unique: bool,
        device: str,
    ) -> tuple[str, list[Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if not include_junk:
            clauses.append("f.is_junk = 0")
        if category and category.lower() != "all":
            clauses.append("f.category = ?")
            params.append(category.lower())
        if only_screenshots:
            clauses.append("COALESCE(m.is_screenshot, 0) = 1")
        if only_duplicates:
            clauses.append("EXISTS (SELECT 1 FROM dedup_members dm WHERE dm.file_id = f.id)")
        elif only_unique:
            clauses.append(
                """
                NOT EXISTS (
                    SELECT 1 FROM dedup_members dm
                    JOIN dedup_groups dg ON dg.id = dm.group_id
                    WHERE dm.file_id = f.id AND dg.group_type = 'exact' AND dm.is_keeper = 0
                )
                """
            )
        if device and device.lower() != "all":
            clauses.append("COALESCE(m.normalized_device, 'Unknown') = ?")
            params.append(device)
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append(
                "(f.file_name LIKE ? OR f.abs_path LIKE ? OR COALESCE(m.normalized_device,'') LIKE ? "
                "OR COALESCE(m.location_place,'') LIKE ? OR COALESCE(m.location_city,'') LIKE ? "
                "OR COALESCE(m.location_state,'') LIKE ? OR COALESCE(m.location_country,'') LIKE ? "
                "OR COALESCE(ai.caption,'') LIKE ? OR COALESCE(ai.tags_json,'') LIKE ?)"
            )
            params.extend([like] * 9)
        return " AND ".join(clauses), params

    def apply_manual_override(
        self,
        file_id: int,
        *,
        is_screenshot: bool | None = None,
        normalized_device: str | None = None,
        is_junk: bool | None = None,
        capture_date: str | None = None,
    ) -> None:
        """Persist manual user overrides for classification, device, junk status, or capture date."""
        now = utc_now_iso()
        with self.transaction() as conn:
            if is_junk is not None:
                reason = "manual_override" if is_junk else ""
                conn.execute(
                    "UPDATE files SET is_junk = ?, junk_reason = ?, updated_at = ? WHERE id = ?",
                    (int(is_junk), reason, now, file_id),
                )
            # Ensure metadata row exists before updating override fields.
            conn.execute(
                "INSERT OR IGNORE INTO media_metadata(file_id, extracted_at) VALUES (?, ?)",
                (file_id, now),
            )
            if is_screenshot is not None:
                score = 1.0 if is_screenshot else 0.0
                conn.execute(
                    """
                    UPDATE media_metadata
                    SET is_screenshot = ?, screenshot_score = ?,
                        screenshot_signals_json = '{"manual_override": true}'
                    WHERE file_id = ?
                    """,
                    (int(is_screenshot), score, file_id),
                )
            if normalized_device is not None:
                conn.execute(
                    """
                    UPDATE media_metadata
                    SET normalized_device = ?, device_source = 'manual_override'
                    WHERE file_id = ?
                    """,
                    (normalized_device.strip() or "Unknown", file_id),
                )
            if capture_date is not None:
                cleaned = capture_date.strip() or None
                conn.execute(
                    """
                    UPDATE media_metadata
                    SET capture_date = ?, date_source = 'manual_override',
                        date_confidence = ?
                    WHERE file_id = ?
                    """,
                    (cleaned, "high" if cleaned else "none", file_id),
                )

    def update_planned_paths(self, updates: list[tuple[str, str, int]]) -> None:
        """Update ``(export_bucket, planned_export_path, file_id)`` in bulk."""
        if not updates:
            return
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE files SET export_bucket = ?, planned_export_path = ? WHERE id = ?",
                updates,
            )

    def record_scan_error(
        self, session_id: int, abs_path: str, error_type: str, error_message: str
    ) -> None:
        """Log a per-file scan failure or skipped cloud placeholder."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO scan_errors(session_id, abs_path, error_type, error_message, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, abs_path, error_type, error_message, utc_now_iso()),
            )

    def list_scan_errors(self, limit: int = 200) -> list[dict[str, Any]]:
        """List recent scan errors and skipped cloud placeholders."""
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM scan_errors ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def record_ai_error(
        self, blake3_hash: str, abs_path: str, model_name: str, error_message: str
    ) -> None:
        """Record a per-item AI enrichment failure without polluting cached successes."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO ai_item_errors(blake3_hash, abs_path, model_name, error_message, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(blake3_hash) DO UPDATE SET
                    abs_path = excluded.abs_path,
                    model_name = excluded.model_name,
                    error_message = excluded.error_message,
                    recorded_at = excluded.recorded_at
                """,
                (blake3_hash, abs_path, model_name, error_message, utc_now_iso()),
            )

    def list_ai_errors(self, limit: int = 200) -> list[dict[str, Any]]:
        """List isolated AI enrichment errors."""
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM ai_item_errors ORDER BY recorded_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def list_distinct_devices(self) -> list[str]:
        """Return distinct normalized device names present in the catalog."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT COALESCE(normalized_device, 'Unknown') AS dev
                FROM media_metadata
                ORDER BY dev ASC
                """
            ).fetchall()
            return [str(r["dev"]) for r in rows]

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------
    def upsert_metadata_batch(self, items: list[tuple[int, MetadataRecord]]) -> None:
        """Persist extracted metadata records in bulk."""
        if not items:
            return
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO media_metadata(
                    file_id, capture_date, date_source, date_confidence,
                    camera_make, camera_model, normalized_device, device_source,
                    width, height, duration_sec, video_codec, audio_codec, frame_rate,
                    gps_lat, gps_lon,
                    location_place, location_city, location_district,
                    location_state, location_country, location_country_code, location_source,
                    orientation, is_screenshot, screenshot_score,
                    screenshot_signals_json, raw_exif_json, raw_ffprobe_json,
                    extractor_used, extracted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_id) DO UPDATE SET
                    capture_date = excluded.capture_date,
                    date_source = excluded.date_source,
                    date_confidence = excluded.date_confidence,
                    camera_make = excluded.camera_make,
                    camera_model = excluded.camera_model,
                    normalized_device = excluded.normalized_device,
                    device_source = excluded.device_source,
                    width = excluded.width,
                    height = excluded.height,
                    duration_sec = excluded.duration_sec,
                    video_codec = excluded.video_codec,
                    audio_codec = excluded.audio_codec,
                    frame_rate = excluded.frame_rate,
                    gps_lat = excluded.gps_lat,
                    gps_lon = excluded.gps_lon,
                    location_place = excluded.location_place,
                    location_city = excluded.location_city,
                    location_district = excluded.location_district,
                    location_state = excluded.location_state,
                    location_country = excluded.location_country,
                    location_country_code = excluded.location_country_code,
                    location_source = excluded.location_source,
                    orientation = excluded.orientation,
                    is_screenshot = excluded.is_screenshot,
                    screenshot_score = excluded.screenshot_score,
                    screenshot_signals_json = excluded.screenshot_signals_json,
                    raw_exif_json = excluded.raw_exif_json,
                    raw_ffprobe_json = excluded.raw_ffprobe_json,
                    extractor_used = excluded.extractor_used,
                    extracted_at = excluded.extracted_at
                """,
                [
                    (
                        fid,
                        m.capture_date,
                        m.date_source,
                        m.date_confidence,
                        m.camera_make,
                        m.camera_model,
                        m.normalized_device,
                        m.device_source,
                        m.width,
                        m.height,
                        m.duration_sec,
                        m.video_codec,
                        m.audio_codec,
                        m.frame_rate,
                        m.gps_lat,
                        m.gps_lon,
                        m.location_place,
                        m.location_city,
                        m.location_district,
                        m.location_state,
                        m.location_country,
                        m.location_country_code,
                        m.location_source,
                        m.orientation,
                        int(m.is_screenshot),
                        float(m.screenshot_score),
                        json.dumps(m.screenshot_signals, ensure_ascii=False),
                        json.dumps(m.raw_exif, ensure_ascii=False, default=str),
                        json.dumps(m.raw_ffprobe, ensure_ascii=False, default=str),
                        m.extractor_used,
                        now,
                    )
                    for fid, m in items
                ],
            )

    def update_phashes_batch(self, items: list[tuple[str | None, str | None, int]]) -> None:
        """Store perceptual ``(phash, dhash, file_id)`` values."""
        if not items:
            return
        now = utc_now_iso()
        with self.transaction() as conn:
            for phash_val, dhash_val, fid in items:
                conn.execute(
                    """
                    INSERT INTO media_metadata(file_id, phash, dhash, extracted_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(file_id) DO UPDATE SET
                        phash = excluded.phash,
                        dhash = excluded.dhash
                    """,
                    (fid, phash_val, dhash_val, now),
                )

    def get_metadata_map(self, file_ids: list[int] | None = None) -> dict[int, MetadataRecord]:
        """Return map ``file_id -> MetadataRecord``."""
        with self.read_connection() as conn:
            if file_ids is None:
                rows = conn.execute("SELECT * FROM media_metadata").fetchall()
            elif not file_ids:
                return {}
            else:
                placeholders = ",".join("?" for _ in file_ids)
                rows = conn.execute(
                    f"SELECT * FROM media_metadata WHERE file_id IN ({placeholders})", file_ids
                ).fetchall()
            return {int(r["file_id"]): row_to_metadata_record(r) for r in rows}

    # ------------------------------------------------------------------
    # Deduplication Groups
    # ------------------------------------------------------------------
    def replace_dedup_groups(
        self,
        group_type: str,
        groups: list[tuple[str, int, list[tuple[int, int]]]],
        file_sizes: dict[int, int],
    ) -> int:
        """Replace all dedup groups of ``group_type`` (``'exact'`` or ``'near'``).

        Args:
            group_type: ``"exact"`` or ``"near"``.
            groups: List of ``(group_key, keeper_file_id, [(file_id, distance), ...])``.
            file_sizes: Map of ``file_id -> file_size``.

        Returns:
            Number of groups stored.
        """
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute("DELETE FROM dedup_groups WHERE group_type = ?", (group_type,))
            for group_key, keeper_id, members in groups:
                if len(members) < 2:
                    continue
                total_bytes = sum(file_sizes.get(fid, 0) for fid, _ in members)
                keeper_bytes = file_sizes.get(keeper_id, 0)
                reclaimable = max(0, total_bytes - keeper_bytes)
                cur = conn.execute(
                    """
                    INSERT INTO dedup_groups(
                        group_type, group_key, keeper_file_id, member_count,
                        total_bytes, reclaimable_bytes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (group_type, group_key, keeper_id, len(members), total_bytes, reclaimable, now),
                )
                gid = int(cur.lastrowid)
                conn.executemany(
                    """
                    INSERT INTO dedup_members(group_id, file_id, is_keeper, distance)
                    VALUES (?, ?, ?, ?)
                    """,
                    [(gid, fid, int(fid == keeper_id), dist) for fid, dist in members],
                )
        return len(groups)

    def set_dedup_keeper(self, group_id: int, new_keeper_file_id: int) -> None:
        """Override which file is marked as keeper for a duplicate group."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE dedup_members SET is_keeper = CASE WHEN file_id = ? THEN 1 ELSE 0 END WHERE group_id = ?",
                (new_keeper_file_id, group_id),
            )
            size_row = conn.execute(
                "SELECT file_size FROM files WHERE id = ?", (new_keeper_file_id,)
            ).fetchone()
            tot_row = conn.execute(
                "SELECT total_bytes FROM dedup_groups WHERE id = ?", (group_id,)
            ).fetchone()
            reclaimable = 0
            if size_row and tot_row:
                reclaimable = max(0, int(tot_row["total_bytes"]) - int(size_row["file_size"]))
            conn.execute(
                "UPDATE dedup_groups SET keeper_file_id = ?, reclaimable_bytes = ? WHERE id = ?",
                (new_keeper_file_id, reclaimable, group_id),
            )

    def list_dedup_groups(self, group_type: str | None = None) -> list[dict[str, Any]]:
        """List dedup groups with their member file details."""
        sql = "SELECT * FROM dedup_groups"
        params: list[Any] = []
        if group_type:
            sql += " WHERE group_type = ?"
            params.append(group_type)
        sql += " ORDER BY reclaimable_bytes DESC, member_count DESC"
        with self.read_connection() as conn:
            groups = [dict(r) for r in conn.execute(sql, params).fetchall()]
            for group in groups:
                members = conn.execute(
                    """
                    SELECT dm.is_keeper, dm.distance,
                           f.id AS file_id, f.abs_path, f.file_name, f.file_size,
                           f.category, f.blake3_hash, f.mtime_ns,
                           m.width, m.height, m.capture_date, m.normalized_device
                    FROM dedup_members dm
                    JOIN files f ON f.id = dm.file_id
                    LEFT JOIN media_metadata m ON m.file_id = f.id
                    WHERE dm.group_id = ?
                    ORDER BY dm.is_keeper DESC, f.abs_path ASC
                    """,
                    (group["id"],),
                ).fetchall()
                group["members"] = [dict(m) for m in members]
            return groups

    def get_exact_duplicate_skip_ids(self) -> set[int]:
        """Return file IDs that are non-keeper exact duplicates."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT dm.file_id
                FROM dedup_members dm
                JOIN dedup_groups dg ON dg.id = dm.group_id
                WHERE dg.group_type = 'exact' AND dm.is_keeper = 0
                """
            ).fetchall()
            return {int(r["file_id"]) for r in rows}

    # ------------------------------------------------------------------
    # AI Enrichment (content-addressed by BLAKE3 hash)
    # ------------------------------------------------------------------
    def get_enrichment_map(self) -> dict[str, EnrichmentResult]:
        """Return map ``blake3_hash -> EnrichmentResult``."""
        with self.read_connection() as conn:
            rows = conn.execute("SELECT * FROM ai_enrichment").fetchall()
            return {
                str(r["blake3_hash"]): EnrichmentResult(
                    blake3_hash=str(r["blake3_hash"]),
                    model_name=str(r["model_name"]),
                    caption=str(r["caption"]),
                    tags=tuple(json.loads(r["tags_json"] or "[]")),
                    category=str(r["category"]),
                    event_label=str(r["event_label"]),
                    scene_type=str(r["scene_type"]),
                    quality_notes=str(r["quality_notes"]),
                    normalized_device_ai=str(r["normalized_device_ai"] or "")
                    if "normalized_device_ai" in r.keys()  # noqa: SIM118
                    else "",
                    is_screenshot_ai=bool(r["is_screenshot_ai"])
                    if "is_screenshot_ai" in r.keys() and r["is_screenshot_ai"] is not None  # noqa: SIM118
                    else None,
                    is_junk_ai=bool(r["is_junk_ai"])
                    if "is_junk_ai" in r.keys() and r["is_junk_ai"] is not None  # noqa: SIM118
                    else None,
                    raw_response=json.loads(r["raw_response_json"] or "{}"),
                    input_tokens=int(r["input_tokens"]),
                    output_tokens=int(r["output_tokens"]),
                )
                for r in rows
            }

    def upsert_enrichment(self, result: EnrichmentResult) -> None:
        """Persist a single content-addressed AI enrichment record plus normalized ``ai_tags``."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO ai_enrichment(
                    blake3_hash, model_name, caption, tags_json, category,
                    event_label, scene_type, quality_notes,
                    normalized_device_ai, is_screenshot_ai, is_junk_ai,
                    raw_response_json, input_tokens, output_tokens, enriched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(blake3_hash) DO UPDATE SET
                    model_name = excluded.model_name,
                    caption = excluded.caption,
                    tags_json = excluded.tags_json,
                    category = excluded.category,
                    event_label = excluded.event_label,
                    scene_type = excluded.scene_type,
                    quality_notes = excluded.quality_notes,
                    normalized_device_ai = excluded.normalized_device_ai,
                    is_screenshot_ai = excluded.is_screenshot_ai,
                    is_junk_ai = excluded.is_junk_ai,
                    raw_response_json = excluded.raw_response_json,
                    input_tokens = excluded.input_tokens,
                    output_tokens = excluded.output_tokens,
                    enriched_at = excluded.enriched_at
                """,
                (
                    result.blake3_hash,
                    result.model_name,
                    result.caption,
                    json.dumps(list(result.tags), ensure_ascii=False),
                    result.category,
                    result.event_label,
                    result.scene_type,
                    result.quality_notes,
                    result.normalized_device_ai,
                    None if result.is_screenshot_ai is None else int(result.is_screenshot_ai),
                    None if result.is_junk_ai is None else int(result.is_junk_ai),
                    json.dumps(result.raw_response, ensure_ascii=False, default=str),
                    result.input_tokens,
                    result.output_tokens,
                    utc_now_iso(),
                ),
            )
            conn.execute("DELETE FROM ai_tags WHERE blake3_hash = ?", (result.blake3_hash,))
            clean_tags = sorted({t.strip().lower() for t in result.tags if t.strip()})
            if clean_tags:
                conn.executemany(
                    "INSERT OR IGNORE INTO ai_tags(blake3_hash, tag) VALUES (?, ?)",
                    [(result.blake3_hash, tag) for tag in clean_tags],
                )

    def get_ai_tags(self, blake3_hash: str) -> list[str]:
        """Return normalized keywords stored in ``ai_tags`` for a content hash."""
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT tag FROM ai_tags WHERE blake3_hash = ? ORDER BY tag ASC",
                (blake3_hash,),
            ).fetchall()
            return [str(r["tag"]) for r in rows]

    def list_ai_enrichments(self, limit: int = 500) -> list[dict[str, Any]]:
        """List stored AI enrichment entries joined with their primary source filename & path."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT ai.*,
                       COALESCE(
                           (SELECT f.file_name FROM files f
                            WHERE f.blake3_hash = ai.blake3_hash
                            ORDER BY f.is_junk ASC, f.id ASC LIMIT 1),
                           (SELECT f.file_name FROM files f
                            WHERE ai.blake3_hash = ('file:' || f.id)
                            LIMIT 1),
                           ''
                       ) AS sample_file,
                       COALESCE(
                           (SELECT f.abs_path FROM files f
                            WHERE f.blake3_hash = ai.blake3_hash
                            ORDER BY f.is_junk ASC, f.id ASC LIMIT 1),
                           (SELECT f.abs_path FROM files f
                            WHERE ai.blake3_hash = ('file:' || f.id)
                            LIMIT 1),
                           ''
                       ) AS sample_path
                FROM ai_enrichment ai
                ORDER BY ai.enriched_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_ai_failed_hashes(self) -> set[str]:
        """Return hashes currently recorded in ``ai_item_errors`` without a successful row."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT e.blake3_hash FROM ai_item_errors e
                WHERE NOT EXISTS (
                    SELECT 1 FROM ai_enrichment a WHERE a.blake3_hash = e.blake3_hash
                )
                """
            ).fetchall()
            return {str(r["blake3_hash"]) for r in rows}

    def get_ai_stats(self) -> dict[str, int]:
        """Return strictly successfully-enriched media-type counts (never counting errors)."""
        with self.read_connection() as conn:
            # Canonical unique non-junk media items (keepers only for exact dup groups).
            unique_rows = conn.execute(
                """
                SELECT f.id, f.category, f.blake3_hash,
                       COALESCE(m.is_screenshot, 0) AS is_screenshot,
                       CASE WHEN ai.blake3_hash IS NOT NULL THEN 1 ELSE 0 END AS is_enriched
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
                WHERE f.is_junk = 0
                  AND f.category IN ('photo', 'video', 'raw')
                  AND NOT EXISTS (
                      SELECT 1 FROM dedup_members dm
                      JOIN dedup_groups dg ON dg.id = dm.group_id
                      WHERE dm.file_id = f.id AND dg.group_type = 'exact' AND dm.is_keeper = 0
                  )
                """
            ).fetchall()

            total_enriched = 0
            photos_enr = 0
            videos_enr = 0
            raw_enr = 0
            shots_enr = 0
            remaining = 0
            seen_hashes: set[str] = set()

            for r in unique_rows:
                h = r["blake3_hash"]
                if h:
                    if str(h) in seen_hashes:
                        continue
                    seen_hashes.add(str(h))
                if int(r["is_enriched"]):
                    total_enriched += 1
                    if int(r["is_screenshot"]):
                        shots_enr += 1
                    elif r["category"] == "photo":
                        photos_enr += 1
                    elif r["category"] == "video":
                        videos_enr += 1
                    elif r["category"] == "raw":
                        raw_enr += 1
                else:
                    remaining += 1

            failed_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM ai_item_errors e
                WHERE NOT EXISTS (
                    SELECT 1 FROM ai_enrichment a WHERE a.blake3_hash = e.blake3_hash
                )
                """
            ).fetchone()
            return {
                "total_enriched": total_enriched,
                "photos_enriched": photos_enr,
                "videos_enriched": videos_enr,
                "raw_enriched": raw_enr,
                "screenshots_enriched": shots_enr,
                "remaining": remaining,
                "failed_count": int(failed_row["cnt"] or 0),
            }

    def mark_ai_suggestions_applied(self, blake3_hashes: list[str]) -> None:
        """Flag AI suggestion rows as reviewed/applied so they are not repeatedly prompted."""
        if not blake3_hashes:
            return
        with self.transaction() as conn:
            conn.executemany(
                "UPDATE ai_enrichment SET suggestions_applied = 1 WHERE blake3_hash = ?",
                [(h,) for h in blake3_hashes],
            )

    # ------------------------------------------------------------------
    # Export Runs & Audit Items
    # ------------------------------------------------------------------
    def create_export_run(
        self,
        *,
        strategy_name: str,
        naming_template: str,
        destination_root: str,
        is_dry_run: bool,
        write_xmp: bool,
        preserve_timestamps: bool,
        planned_count: int,
    ) -> int:
        """Create a new export audit run record and return its ID."""
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO export_runs(
                    strategy_name, naming_template, destination_root, is_dry_run,
                    write_xmp, preserve_timestamps, status, planned_count, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    strategy_name,
                    naming_template,
                    destination_root,
                    int(is_dry_run),
                    int(write_xmp),
                    int(preserve_timestamps),
                    planned_count,
                    utc_now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def record_export_item(
        self,
        *,
        export_run_id: int,
        file_id: int,
        source_path: str,
        destination_path: str,
        collision_action: str,
        status: str,
        source_hash: str | None = None,
        dest_hash: str | None = None,
        verified_copy_hash_match: bool = False,
        post_xmp_hash: str | None = None,
        sidecar_path: str = "",
        xmp_written: bool = False,
        timestamps_applied: bool = False,
        error_message: str = "",
    ) -> None:
        """Record an individual file outcome for an export run."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO export_items(
                    export_run_id, file_id, source_path, destination_path,
                    collision_action, status, source_hash, dest_hash,
                    verified_copy_hash_match, post_xmp_hash, sidecar_path,
                    xmp_written, timestamps_applied, error_message, processed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    export_run_id,
                    file_id,
                    source_path,
                    destination_path,
                    collision_action,
                    status,
                    source_hash,
                    dest_hash,
                    int(verified_copy_hash_match),
                    post_xmp_hash,
                    sidecar_path,
                    int(xmp_written),
                    int(timestamps_applied),
                    error_message,
                    utc_now_iso(),
                ),
            )

    def list_export_items(self, run_id: int) -> list[dict[str, Any]]:
        """Return detailed audit rows for a specific export run."""
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM export_items WHERE export_run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def finish_export_run(
        self,
        run_id: int,
        *,
        status: str,
        copied_count: int,
        skipped_count: int,
        conflict_count: int,
        error_count: int,
    ) -> None:
        """Finalize an export run summary."""
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE export_runs SET
                    status = ?, copied_count = ?, skipped_count = ?,
                    conflict_count = ?, error_count = ?, finished_at = ?
                WHERE id = ?
                """,
                (status, copied_count, skipped_count, conflict_count, error_count, utc_now_iso(), run_id),
            )

    def list_export_runs(self, limit: int = 25) -> list[dict[str, Any]]:
        """List recent export runs."""
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM export_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_verified_exported_map(self, destination_root: str) -> dict[str, tuple[str | None, int]]:
        """Return ``{norm_dest_path: (source_hash, dest_size)}`` for resumable exports."""
        import os

        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT ei.destination_path, ei.source_hash, f.file_size
                FROM export_items ei
                JOIN export_runs er ON er.id = ei.export_run_id
                LEFT JOIN files f ON f.id = ei.file_id
                WHERE er.is_dry_run = 0
                  AND ei.status = 'copied'
                  AND ei.verified_copy_hash_match = 1
                  AND er.destination_root = ?
                ORDER BY ei.id DESC
                """,
                (destination_root,),
            ).fetchall()
            result: dict[str, tuple[str | None, int]] = {}
            for r in rows:
                norm = os.path.normcase(str(r["destination_path"]))
                if norm not in result:
                    result[norm] = (r["source_hash"], int(r["file_size"] or 0))
            return result

    def clear_export_plans(self) -> None:
        """Clear export runs, audit items, and planned paths while preserving catalog & AI cache."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM export_items;")
            conn.execute("DELETE FROM export_runs;")
            conn.execute("UPDATE files SET export_bucket = '', planned_export_path = '';")

    def clear_catalog(self, *, keep_ai_cache: bool = True) -> None:
        """Wipe catalog, metadata, dedup groups, scan history, and export logs, then VACUUM."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM export_items;")
            conn.execute("DELETE FROM export_runs;")
            conn.execute("DELETE FROM dedup_members;")
            conn.execute("DELETE FROM dedup_groups;")
            conn.execute("DELETE FROM media_metadata;")
            conn.execute("DELETE FROM files;")
            conn.execute("DELETE FROM scan_errors;")
            conn.execute("DELETE FROM scan_sessions;")
            conn.execute("DELETE FROM ai_item_errors;")
            if not keep_ai_cache:
                conn.execute("DELETE FROM ai_tags;")
                conn.execute("DELETE FROM ai_enrichment;")
            conn.execute("UPDATE source_folders SET last_scanned_at = NULL;")
        self.vacuum_and_checkpoint()

    def factory_reset(self) -> None:
        """Clear all database tables (including source folders & settings) and VACUUM."""
        with self.transaction() as conn:
            for tbl in (
                "export_items",
                "export_runs",
                "dedup_members",
                "dedup_groups",
                "media_metadata",
                "files",
                "scan_errors",
                "scan_sessions",
                "ai_item_errors",
                "ai_tags",
                "ai_enrichment",
                "source_folders",
                "app_settings",
            ):
                conn.execute(f"DELETE FROM {tbl};")
        self.vacuum_and_checkpoint()

    # ------------------------------------------------------------------
    # Dashboard Stats & CSV Export
    # ------------------------------------------------------------------
    def get_dashboard_stats(self) -> dict[str, Any]:
        """Return aggregate KPI counts including unique exportable vs total scanned metrics."""
        with self.read_connection() as conn:
            totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_rows,
                    SUM(CASE WHEN is_junk = 0 THEN 1 ELSE 0 END) AS media_count,
                    SUM(CASE WHEN is_junk = 1 THEN 1 ELSE 0 END) AS junk_count,
                    SUM(CASE WHEN is_junk = 0 AND category = 'photo' THEN 1 ELSE 0 END) AS photo_count,
                    SUM(CASE WHEN is_junk = 0 AND category = 'video' THEN 1 ELSE 0 END) AS video_count,
                    SUM(CASE WHEN is_junk = 0 AND category = 'raw' THEN 1 ELSE 0 END) AS raw_count,
                    SUM(CASE WHEN is_junk = 0 THEN file_size ELSE 0 END) AS total_bytes
                FROM files
                """
            ).fetchone()
            meta = conn.execute(
                """
                SELECT
                    COUNT(*) AS meta_count,
                    SUM(CASE WHEN is_screenshot = 1 THEN 1 ELSE 0 END) AS screenshot_count,
                    SUM(CASE WHEN phash IS NOT NULL THEN 1 ELSE 0 END) AS phash_count,
                    SUM(CASE WHEN location_city IS NOT NULL AND location_city != '' THEN 1 ELSE 0 END) AS geolocated_count
                FROM media_metadata
                """
            ).fetchone()
            dedup = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN group_type = 'exact' THEN 1 ELSE 0 END) AS exact_groups,
                    SUM(CASE WHEN group_type = 'exact' THEN reclaimable_bytes ELSE 0 END) AS exact_reclaimable,
                    SUM(CASE WHEN group_type = 'near' THEN 1 ELSE 0 END) AS near_groups
                FROM dedup_groups
                """
            ).fetchone()
            dup_counts = conn.execute(
                """
                SELECT COUNT(*) AS dup_copy_count
                FROM dedup_members dm
                JOIN dedup_groups dg ON dg.id = dm.group_id
                WHERE dg.group_type = 'exact' AND dm.is_keeper = 0
                """
            ).fetchone()
            ai = conn.execute(
                "SELECT COUNT(*) AS ai_count, COALESCE(SUM(input_tokens + output_tokens), 0) AS ai_tokens FROM ai_enrichment"
            ).fetchone()
            sources = conn.execute("SELECT COUNT(*) AS cnt FROM source_folders WHERE enabled = 1").fetchone()

            media_count = int(totals["media_count"] or 0)
            total_bytes = int(totals["total_bytes"] or 0)
            reclaimable = int(dedup["exact_reclaimable"] or 0)
            dup_copies = int(dup_counts["dup_copy_count"] or 0)

            return {
                "sources_count": int(sources["cnt"] or 0),
                "total_files": int(totals["total_rows"] or 0),
                "media_count": media_count,
                "unique_media_count": max(0, media_count - dup_copies),
                "dup_copy_count": dup_copies,
                "junk_count": int(totals["junk_count"] or 0),
                "photo_count": int(totals["photo_count"] or 0),
                "video_count": int(totals["video_count"] or 0),
                "raw_count": int(totals["raw_count"] or 0),
                "total_bytes": total_bytes,
                "unique_bytes": max(0, total_bytes - reclaimable),
                "meta_count": int(meta["meta_count"] or 0),
                "screenshot_count": int(meta["screenshot_count"] or 0),
                "phash_count": int(meta["phash_count"] or 0),
                "geolocated_count": int(meta["geolocated_count"] or 0),
                "exact_groups": int(dedup["exact_groups"] or 0),
                "exact_reclaimable": reclaimable,
                "near_groups": int(dedup["near_groups"] or 0),
                "ai_count": int(ai["ai_count"] or 0),
                "ai_tokens": int(ai["ai_tokens"] or 0),
            }

    def export_catalog_csv(self, output_path: Path, *, only_unique: bool = False) -> int:
        """Export the catalog (including resolved location columns) to a UTF-8 CSV report."""
        rows = self.query_catalog(
            include_junk=not only_unique,
            only_unique=only_unique,
            limit=1_000_000,
            offset=0,
        )
        if not rows:
            output_path.write_text("", encoding="utf-8")
            return 0
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        return len(rows)

    def vacuum_and_checkpoint(self) -> None:
        """Flush WAL frames and reclaim unused DB space."""
        with self._write_lock:
            conn = self._get_connection()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("VACUUM;")


def _split_sql(script: str) -> list[str]:
    """Split a multi-statement SQL string safely (no semicolons inside literals here)."""
    return [stmt.strip() for stmt in script.split(";") if stmt.strip()]


def row_to_file_record(row: sqlite3.Row) -> FileRecord:
    """Convert a SQLite ``files`` row into an immutable ``FileRecord``."""
    return FileRecord(
        id=int(row["id"]),
        source_folder_id=int(row["source_folder_id"]),
        abs_path=str(row["abs_path"]),
        rel_path=str(row["rel_path"]),
        file_name=str(row["file_name"]),
        extension=str(row["extension"]),
        file_type=str(row["file_type"]),
        category=str(row["category"]),
        file_size=int(row["file_size"]),
        mtime_ns=int(row["mtime_ns"]),
        ctime_ns=int(row["ctime_ns"]),
        atime_ns=int(row["atime_ns"]),
        is_junk=bool(row["is_junk"]),
        junk_reason=str(row["junk_reason"] or ""),
        partial_hash=row["partial_hash"],
        blake3_hash=row["blake3_hash"],
        hash_stage=int(row["hash_stage"] or 0),
        pair_group_id=row["pair_group_id"],
    )


def row_to_metadata_record(row: sqlite3.Row) -> MetadataRecord:
    """Convert a SQLite ``media_metadata`` row into an immutable ``MetadataRecord``."""
    return MetadataRecord(
        capture_date=row["capture_date"],
        date_source=str(row["date_source"] or "none"),
        date_confidence=str(row["date_confidence"] or "none"),
        camera_make=row["camera_make"],
        camera_model=row["camera_model"],
        normalized_device=row["normalized_device"],
        device_source=str(row["device_source"] or "none"),
        width=int(row["width"]) if row["width"] is not None else None,
        height=int(row["height"]) if row["height"] is not None else None,
        duration_sec=float(row["duration_sec"]) if row["duration_sec"] is not None else None,
        video_codec=row["video_codec"],
        audio_codec=row["audio_codec"],
        frame_rate=float(row["frame_rate"]) if row["frame_rate"] is not None else None,
        gps_lat=float(row["gps_lat"]) if row["gps_lat"] is not None else None,
        gps_lon=float(row["gps_lon"]) if row["gps_lon"] is not None else None,
        location_place=row["location_place"] if "location_place" in row.keys() else None,  # noqa: SIM118
        location_city=row["location_city"] if "location_city" in row.keys() else None,  # noqa: SIM118
        location_district=row["location_district"] if "location_district" in row.keys() else None,  # noqa: SIM118
        location_state=row["location_state"] if "location_state" in row.keys() else None,  # noqa: SIM118
        location_country=row["location_country"] if "location_country" in row.keys() else None,  # noqa: SIM118
        location_country_code=row["location_country_code"] if "location_country_code" in row.keys() else None,  # noqa: SIM118
        location_source=row["location_source"] if "location_source" in row.keys() else None,  # noqa: SIM118
        orientation=row["orientation"],
        is_screenshot=bool(row["is_screenshot"]),
        screenshot_score=float(row["screenshot_score"] or 0.0),
        screenshot_signals=json.loads(row["screenshot_signals_json"] or "{}"),
        raw_exif=json.loads(row["raw_exif_json"] or "{}"),
        raw_ffprobe=json.loads(row["raw_ffprobe_json"] or "{}"),
        extractor_used=str(row["extractor_used"] or "none"),
    )
