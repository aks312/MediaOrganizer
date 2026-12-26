"""SQLite WAL-mode connection manager, schema migrations, and generic repository."""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import threading
import time
import zlib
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

_MIGRATION_V6 = """
CREATE TABLE IF NOT EXISTS media_raw_metadata (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    raw_json_zlib BLOB NOT NULL
);
"""

_MIGRATION_V7 = """
CREATE TABLE IF NOT EXISTS device_aliases (
    raw_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    platform TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rearrange_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    export_item_id INTEGER,
    file_id INTEGER,
    old_dest_path TEXT NOT NULL,
    new_dest_path TEXT NOT NULL,
    old_sidecar_path TEXT NOT NULL DEFAULT '',
    new_sidecar_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    error_message TEXT NOT NULL DEFAULT '',
    moved_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rearrange_logs_run ON rearrange_logs(run_id);
"""

_MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "Initial MediaVault schema (WAL, core catalog, dedup, AI, export)", _MIGRATION_V1),
    (2, "Hardening v2: planned export columns, post-XMP hash audit, scan & AI error tables", _MIGRATION_V2),
    (3, "Geolocation v3: offline ExifTool/IPTC location columns and location index", _MIGRATION_V3),
    (4, "Metadata-only AI v4: normalized ai_tags table and AI refinement columns", _MIGRATION_V4),
    (5, "AI workflow v5: suggestions_applied flag for Review & Apply suggestions", _MIGRATION_V5),
    (6, "Turbo v6: hot/cold zlib raw metadata split, FTS5 search index, and covering indexes", _MIGRATION_V6),
    (7, "Devices & Rearrange v7: device_platform, capture_app, device_aliases, source archival, and rearrange_logs", _MIGRATION_V7),
    (8, "Video/Consensus, Presets & Per-Source Dest v8: is_downloaded_video, is_social_media, custom_destination, export_items.dest_root", ""),
]


def _infer_basic_platform(device_name: str | None) -> str:
    """Domain-light fallback platform classifier used solely during additive v7 migration."""
    low = (device_name or "").strip().lower()
    if not low or low in {"unknown", "unknowndevice", "unknown device"}:
        return "Other"
    if any(k in low for k in ("windowspc", "windows pc", "macos", "macbook", "snipping")):
        return "PC"
    if any(k in low for k in ("iphone", "ipad", "ipod", "apple ")):
        return "iOS"
    if any(k in low for k in ("gopro", "insta360", "osmo action")):
        return "Action_Cam"
    if any(k in low for k in ("dji", "mavic", "phantom")):
        return "Drone"
    if any(
        k in low
        for k in (
            "canon",
            "sony",
            "ilce-",
            "dsc-",
            "zv-",
            "nikon",
            "fujifilm",
            "fuji",
            "lumix",
            "panasonic",
            "olympus",
            "leica",
            "eos",
        )
    ):
        return "Camera"
    if any(
        k in low
        for k in (
            "samsung",
            "galaxy",
            "android",
            "pixel",
            "oneplus",
            "asus",
            "zenfone",
            "rog phone",
            "xiaomi",
            "redmi",
            "poco",
            "vivo",
            "oppo",
            "realme",
            "motorola",
            "nothing",
            "sm-",
            "dm1q",
            "dm2q",
            "dm3q",
            "e1q",
            "e2q",
            "e3q",
        )
    ):
        return "Android"
    return "Other"

_FTS_WORD_RE = re.compile(r"\w+", re.UNICODE)


def _compress_raw_json(raw_obj: Any) -> bytes:
    """Compress raw metadata payload with zlib level 6 for cold storage."""
    if isinstance(raw_obj, str):
        payload = raw_obj
    else:
        payload = json.dumps(raw_obj, ensure_ascii=False, default=str)
    return zlib.compress(payload.encode("utf-8"), level=6)


def _decompress_raw_json(blob: bytes | memoryview | None) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Unpack compressed cold metadata blob into ``(raw_exif, raw_ffprobe, raw_text)``."""
    if not blob:
        return {}, {}, "{}"
    try:
        raw_text = zlib.decompress(bytes(blob)).decode("utf-8")
    except Exception:
        return {}, {}, "{}"
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return {}, {}, raw_text
    if isinstance(parsed, dict) and ("exif" in parsed or "ffprobe" in parsed):
        exif = parsed.get("exif")
        ffp = parsed.get("ffprobe")
        return (
            exif if isinstance(exif, dict) else {},
            ffp if isinstance(ffp, dict) else {},
            raw_text,
        )
    if isinstance(parsed, dict):
        return parsed, {}, raw_text
    return {}, {}, raw_text


def _build_fts_query(raw_search: str) -> str | None:
    """Sanitize user text into a safe FTS5 prefix MATCH expression.

    Returns ``None`` for 1-character queries or inputs with no alphanumeric tokens
    so callers can fall back cleanly to ``LIKE``.
    """
    cleaned = raw_search.strip()
    if len(cleaned) < 2:
        return None
    tokens = [t for t in _FTS_WORD_RE.findall(cleaned) if t]
    if not tokens:
        return None
    # If every token is 1 char (e.g., "a b"), fall back to LIKE.
    if all(len(t) < 2 for t in tokens):
        return None
    return " ".join(f'"{t}"*' for t in tokens)


def _chunked_in_query(
    conn: sqlite3.Connection,
    sql_template: str,
    values: list[Any],
    *,
    prefix_params: list[Any] | None = None,
    suffix_params: list[Any] | None = None,
    chunk_size: int = 500,
) -> list[sqlite3.Row]:
    """Execute a SQL query containing ``{placeholders}`` safely in chunks (avoids 32,766 limit)."""
    if not values:
        return []
    rows: list[sqlite3.Row] = []
    pre = prefix_params or []
    suf = suffix_params or []
    step = max(1, min(900, int(chunk_size)))
    for start in range(0, len(values), step):
        chunk = values[start : start + step]
        placeholders = ",".join("?" for _ in chunk)
        sql = sql_template.format(placeholders=placeholders)
        rows.extend(conn.execute(sql, [*pre, *chunk, *suf]).fetchall())
    return rows


class DatabaseManager:
    """Thread-safe SQLite manager using WAL mode, migrations, and repository methods."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._local = threading.local()
        self._all_connections: list[sqlite3.Connection] = []
        self._conn_registry_lock = threading.Lock()
        self._fts5_enabled = False
        self.last_migration_elapsed_sec: float = 0.0
        self._migrate()

    def _get_write_connection(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "write_conn", None)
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
        conn.execute("PRAGMA cache_size=-64000;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA mmap_size=268435456;")
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        self._local.write_conn = conn
        with self._conn_registry_lock:
            self._all_connections.append(conn)
        return conn

    def _get_read_connection(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "read_conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA query_only=ON;")
        conn.execute("PRAGMA cache_size=-64000;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA mmap_size=268435456;")
        self._local.read_conn = conn
        with self._conn_registry_lock:
            self._all_connections.append(conn)
        return conn

    def _get_connection(self) -> sqlite3.Connection:
        """Backward-compatible alias returning the thread-local write connection."""
        return self._get_write_connection()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a lock-free thread-local WAL reader connection (``PRAGMA query_only=ON``).

        Never acquires ``self._write_lock`` so concurrent reads proceed smoothly while a
        write transaction is active.
        """
        yield self._get_read_connection()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute a serialized write transaction safe across concurrent worker threads."""
        with self._write_lock:
            conn = self._get_write_connection()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def close_all(self) -> None:
        """Close all opened thread-local SQLite read & write connections."""
        with self._conn_registry_lock:
            for conn in self._all_connections:
                try:
                    conn.close()
                except sqlite3.Error as exc:
                    logger.debug("Error closing SQLite connection: %s", exc)
            self._all_connections.clear()
        for attr in ("write_conn", "read_conn"):
            if hasattr(self._local, attr):
                delattr(self._local, attr)

    def has_fts5(self) -> bool:
        """Return True when the ``media_search_fts`` FTS5 index is active."""
        return self._fts5_enabled

    def _migrate(self) -> None:
        t0 = time.monotonic()
        ran_v6 = False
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
                if version == 6:
                    ran_v6 = True
                logger.info("Applied DB migration v%d: %s", version, desc)
            self._ensure_v5_columns_and_indexes(conn)
            v6_changed = self._ensure_v6_turbo(conn, force_populate=ran_v6)
            v7_changed = self._ensure_v7_devices_and_archive(conn)
            v8_changed = self._ensure_v8_video_presets_dest(conn)

        if ran_v6 or v6_changed or v7_changed or v8_changed:
            with self._write_lock:
                conn = self._get_write_connection()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                if ran_v6 or v6_changed:
                    conn.execute("VACUUM;")
                conn.execute("ANALYZE;")
            elapsed = time.monotonic() - t0
            self.last_migration_elapsed_sec = elapsed
            logger.info("Schema v8 migration/check finished in %.2fs", elapsed)

    def _ensure_v5_columns_and_indexes(self, conn: sqlite3.Connection) -> None:
        """Idempotently ensure Iteration 005/006 additive v5 columns & composite indexes exist.

        Safe on BOTH v4 DBs and existing Iteration-005 v5 DBs (never drops or wipes data).
        """
        changed = False

        file_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(files)").fetchall()}
        for col_name, col_def in (
            ("deleted_after_export", "INTEGER NOT NULL DEFAULT 0"),
            ("deleted_at", "TEXT"),
            ("deleted_verified_dest", "TEXT"),
        ):
            if col_name not in file_cols:
                conn.execute(f"ALTER TABLE files ADD COLUMN {col_name} {col_def}")
                logger.info("Added additive v5 column files.%s", col_name)
                changed = True

        ai_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(ai_enrichment)").fetchall()}
        if "suggestions_applied" not in ai_cols:
            conn.execute(
                "ALTER TABLE ai_enrichment ADD COLUMN suggestions_applied INTEGER NOT NULL DEFAULT 0"
            )
            logger.info("Added additive v5 column ai_enrichment.suggestions_applied")
            changed = True

        existing_indexes = {
            str(r[1])
            for r in conn.execute(
                "SELECT type, name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        desired_indexes = (
            ("idx_files_blake3_junk", "CREATE INDEX IF NOT EXISTS idx_files_blake3_junk ON files(blake3_hash, is_junk)"),
            ("idx_files_cat_junk", "CREATE INDEX IF NOT EXISTS idx_files_cat_junk ON files(category, is_junk)"),
            ("idx_files_deleted_after_export", "CREATE INDEX IF NOT EXISTS idx_files_deleted_after_export ON files(deleted_after_export)"),
            ("idx_meta_shot_date_dev", "CREATE INDEX IF NOT EXISTS idx_meta_shot_date_dev ON media_metadata(is_screenshot, capture_date, normalized_device)"),
            ("idx_meta_device", "CREATE INDEX IF NOT EXISTS idx_meta_device ON media_metadata(normalized_device)"),
            ("idx_dedup_groups_type_reclaim", "CREATE INDEX IF NOT EXISTS idx_dedup_groups_type_reclaim ON dedup_groups(group_type, reclaimable_bytes)"),
            ("idx_dedup_members_group_keeper", "CREATE INDEX IF NOT EXISTS idx_dedup_members_group_keeper ON dedup_members(group_id, is_keeper)"),
            ("idx_export_items_hash_verified", "CREATE INDEX IF NOT EXISTS idx_export_items_hash_verified ON export_items(source_hash, verified_copy_hash_match)"),
        )
        for idx_name, idx_sql in desired_indexes:
            if idx_name not in existing_indexes:
                conn.execute(idx_sql)
                changed = True

        if changed:
            conn.execute("ANALYZE;")
            logger.info("Updated SQLite planner statistics via ANALYZE after additive v5 hardening.")

    def _ensure_v6_turbo(self, conn: sqlite3.Connection, *, force_populate: bool = False) -> bool:
        """Idempotently migrate raw JSON into zlib cold table and build FTS5 index."""
        changed = False
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS media_raw_metadata (
                file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                raw_json_zlib BLOB NOT NULL
            )
            """
        )

        # Migrate inline raw JSON blobs from media_metadata into cold zlib table.
        meta_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_metadata)").fetchall()}
        has_legacy_all_col = "all_metadata_json" in meta_cols
        select_extra = ", all_metadata_json" if has_legacy_all_col else ""
        cond = (
            "(raw_exif_json IS NOT NULL AND raw_exif_json NOT IN ('', '{}')) "
            "OR (raw_ffprobe_json IS NOT NULL AND raw_ffprobe_json NOT IN ('', '{}'))"
        )
        if has_legacy_all_col:
            cond += " OR (all_metadata_json IS NOT NULL AND all_metadata_json NOT IN ('', '{}'))"

        rows = conn.execute(
            f"SELECT file_id, raw_exif_json, raw_ffprobe_json{select_extra} FROM media_metadata WHERE {cond}"
        ).fetchall()
        if rows:
            cold_batch: list[tuple[int, bytes]] = []
            for r in rows:
                fid = int(r["file_id"])
                legacy_all = r["all_metadata_json"] if has_legacy_all_col else None
                exif_str = str(r["raw_exif_json"] or "{}")
                ffp_str = str(r["raw_ffprobe_json"] or "{}")
                if legacy_all and str(legacy_all).strip() not in ("", "{}"):
                    blob = _compress_raw_json(str(legacy_all))
                else:
                    try:
                        exif_obj = json.loads(exif_str) if exif_str not in ("", "{}") else {}
                    except ValueError:
                        exif_obj = {}
                    try:
                        ffp_obj = json.loads(ffp_str) if ffp_str not in ("", "{}") else {}
                    except ValueError:
                        ffp_obj = {}
                    blob = _compress_raw_json({"exif": exif_obj, "ffprobe": ffp_obj})
                cold_batch.append((fid, blob))

            conn.executemany(
                """
                INSERT INTO media_raw_metadata(file_id, raw_json_zlib) VALUES (?, ?)
                ON CONFLICT(file_id) DO UPDATE SET raw_json_zlib = excluded.raw_json_zlib
                """,
                cold_batch,
            )
            if has_legacy_all_col:
                conn.execute(
                    "UPDATE media_metadata SET raw_exif_json = '{}', raw_ffprobe_json = '{}', all_metadata_json = NULL"
                )
            else:
                conn.execute(
                    "UPDATE media_metadata SET raw_exif_json = '{}', raw_ffprobe_json = '{}'"
                )
            logger.info("Migrated %d raw metadata JSON blob(s) into zlib cold table.", len(cold_batch))
            changed = True

        # Ensure covering indexes for fast single-pass counts.
        for idx_sql in (
            "CREATE INDEX IF NOT EXISTS idx_files_cover_stats ON files(is_junk, deleted_after_export, category, blake3_hash, file_size)",
            "CREATE INDEX IF NOT EXISTS idx_meta_cover_stats ON media_metadata(file_id, is_screenshot, phash, location_city)",
        ):
            conn.execute(idx_sql)

        # Create & populate SQLite FTS5 full-text search index.
        try:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS media_search_fts USING fts5(
                    file_id UNINDEXED,
                    file_name,
                    source_path,
                    device_name,
                    location_text,
                    ai_caption,
                    ai_event,
                    ai_tags,
                    tokenize='unicode61',
                    prefix='2 3'
                )
                """
            )
            self._fts5_enabled = True
        except sqlite3.OperationalError as exc:
            self._fts5_enabled = False
            logger.warning("SQLite FTS5 unavailable (%s); falling back to LIKE search.", exc)
            return changed

        fts_count = int(conn.execute("SELECT COUNT(*) FROM media_search_fts").fetchone()[0] or 0)
        file_count = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] or 0)
        if force_populate or (file_count > 0 and fts_count == 0):
            self._rebuild_fts_in_conn(conn)
            logger.info("Populated media_search_fts with %d row(s).", file_count)
            changed = True
        return changed

    def _ensure_v7_devices_and_archive(self, conn: sqlite3.Connection) -> bool:
        """Idempotently add Iteration 008 additive v7 columns, indexes & non-destructive backfill."""
        changed = False
        file_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(files)").fetchall()}
        backfill_platforms = False
        for col_name, col_def in (
            ("device_platform", "TEXT NOT NULL DEFAULT 'Other'"),
            ("capture_app", "TEXT NOT NULL DEFAULT ''"),
            ("source_missing", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in file_cols:
                conn.execute(f"ALTER TABLE files ADD COLUMN {col_name} {col_def}")
                logger.info("Added additive v7 column files.%s", col_name)
                changed = True
                if col_name == "device_platform":
                    backfill_platforms = True

        src_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(source_folders)").fetchall()}
        for col_name, col_def in (
            ("is_archived", "INTEGER NOT NULL DEFAULT 0"),
            ("archived_at", "TEXT"),
        ):
            if col_name not in src_cols:
                conn.execute(f"ALTER TABLE source_folders ADD COLUMN {col_name} {col_def}")
                logger.info("Added additive v7 column source_folders.%s", col_name)
                changed = True

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS device_aliases (
                raw_key TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                platform TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rearrange_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                export_item_id INTEGER,
                file_id INTEGER,
                old_dest_path TEXT NOT NULL,
                new_dest_path TEXT NOT NULL,
                old_sidecar_path TEXT NOT NULL DEFAULT '',
                new_sidecar_path TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                error_message TEXT NOT NULL DEFAULT '',
                moved_at TEXT NOT NULL
            )
            """
        )
        for idx_sql in (
            "CREATE INDEX IF NOT EXISTS idx_files_platform ON files(device_platform)",
            "CREATE INDEX IF NOT EXISTS idx_files_source_missing ON files(source_missing)",
            "CREATE INDEX IF NOT EXISTS idx_source_archived ON source_folders(is_archived, enabled)",
            "CREATE INDEX IF NOT EXISTS idx_rearrange_logs_run ON rearrange_logs(run_id)",
        ):
            conn.execute(idx_sql)

        if backfill_platforms:
            dev_rows = conn.execute(
                "SELECT DISTINCT COALESCE(normalized_device, 'Unknown') AS dev FROM media_metadata"
            ).fetchall()
            updates = [( _infer_basic_platform(str(r["dev"])), str(r["dev"])) for r in dev_rows]
            for plat, dev in updates:
                if plat != "Other":
                    conn.execute(
                        """
                        UPDATE files SET device_platform = ?
                        WHERE id IN (SELECT file_id FROM media_metadata WHERE normalized_device = ?)
                        """,
                        (plat, dev),
                    )
            logger.info("Backfilled device_platform for %d distinct device(s).", len(updates))
        return changed

    def _ensure_v8_video_presets_dest(self, conn: sqlite3.Connection) -> bool:
        """Idempotently add Iteration 009 additive v8 columns, backfill ``dest_root``, and indexes."""
        changed = False
        file_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(files)").fetchall()}
        for col_name, col_def in (
            ("is_downloaded_video", "INTEGER NOT NULL DEFAULT 0"),
            ("is_social_media", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in file_cols:
                conn.execute(f"ALTER TABLE files ADD COLUMN {col_name} {col_def}")
                logger.info("Added additive v8 column files.%s", col_name)
                changed = True

        src_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(source_folders)").fetchall()}
        if "custom_destination" not in src_cols:
            conn.execute("ALTER TABLE source_folders ADD COLUMN custom_destination TEXT DEFAULT NULL")
            logger.info("Added additive v8 column source_folders.custom_destination")
            changed = True

        ei_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(export_items)").fetchall()}
        if "dest_root" not in ei_cols:
            conn.execute("ALTER TABLE export_items ADD COLUMN dest_root TEXT NOT NULL DEFAULT ''")
            logger.info("Added additive v8 column export_items.dest_root")
            changed = True

        # Non-destructively backfill export_items.dest_root from export_runs.destination_root.
        cur = conn.execute(
            """
            UPDATE export_items
            SET dest_root = COALESCE(
                (SELECT er.destination_root FROM export_runs er WHERE er.id = export_items.export_run_id),
                ''
            )
            WHERE dest_root = ''
            """
        )
        if (cur.rowcount or 0) > 0:
            changed = True

        for idx_sql in (
            "CREATE INDEX IF NOT EXISTS idx_files_downloaded ON files(is_downloaded_video)",
            "CREATE INDEX IF NOT EXISTS idx_files_social ON files(is_social_media)",
            "CREATE INDEX IF NOT EXISTS idx_export_items_dest_hash ON export_items(dest_root, source_hash, verified_copy_hash_match)",
        ):
            conn.execute(idx_sql)
        return changed

    def _rebuild_fts_in_conn(self, conn: sqlite3.Connection) -> int:
        if not self._fts5_enabled:
            return 0
        conn.execute("DELETE FROM media_search_fts;")
        cur = conn.execute(
            """
            INSERT INTO media_search_fts(
                file_id, file_name, source_path, device_name,
                location_text, ai_caption, ai_event, ai_tags
            )
            SELECT
                f.id,
                COALESCE(f.file_name, ''),
                COALESCE(f.abs_path, ''),
                COALESCE(m.normalized_device, ''),
                TRIM(
                    COALESCE(m.location_place, '') || ' ' ||
                    COALESCE(m.location_city, '') || ' ' ||
                    COALESCE(m.location_district, '') || ' ' ||
                    COALESCE(m.location_state, '') || ' ' ||
                    COALESCE(m.location_country, '')
                ),
                COALESCE(ai.caption, ''),
                COALESCE(ai.event_label, ''),
                COALESCE(ai.tags_json, '')
            FROM files f
            LEFT JOIN media_metadata m ON m.file_id = f.id
            LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
            """
        )
        return max(0, int(cur.rowcount or 0))

    def _sync_fts_for_file_ids(self, conn: sqlite3.Connection, file_ids: list[int]) -> None:
        if not self._fts5_enabled or not file_ids:
            return
        unique_ids = list(dict.fromkeys(int(i) for i in file_ids))
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            conn.execute(f"DELETE FROM media_search_fts WHERE file_id IN ({placeholders})", chunk)
            conn.execute(
                f"""
                INSERT INTO media_search_fts(
                    file_id, file_name, source_path, device_name,
                    location_text, ai_caption, ai_event, ai_tags
                )
                SELECT
                    f.id,
                    COALESCE(f.file_name, ''),
                    COALESCE(f.abs_path, ''),
                    COALESCE(m.normalized_device, ''),
                    TRIM(
                        COALESCE(m.location_place, '') || ' ' ||
                        COALESCE(m.location_city, '') || ' ' ||
                        COALESCE(m.location_district, '') || ' ' ||
                        COALESCE(m.location_state, '') || ' ' ||
                        COALESCE(m.location_country, '')
                    ),
                    COALESCE(ai.caption, ''),
                    COALESCE(ai.event_label, ''),
                    COALESCE(ai.tags_json, '')
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
                WHERE f.id IN ({placeholders})
                """,
                chunk,
            )

    def rebuild_fts_index(self) -> int:
        """Rebuild the entire ``media_search_fts`` FTS5 index inside one transaction."""
        with self.transaction() as conn:
            return self._rebuild_fts_in_conn(conn)

    # ------------------------------------------------------------------
    # Source Folders
    # ------------------------------------------------------------------
    def add_source_folder(self, path: str, label: str = "", recursive: bool = True) -> int:
        """Register (or re-enable / unarchive) a read-only source folder and return its row ID."""
        now = utc_now_iso()
        norm_label = label or Path(path).name or path
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO source_folders(path, label, enabled, recursive, is_archived, archived_at, added_at)
                VALUES (?, ?, 1, ?, 0, NULL, ?)
                ON CONFLICT(path) DO UPDATE SET
                    enabled = 1,
                    recursive = excluded.recursive,
                    is_archived = 0,
                    archived_at = NULL
                """,
                (path, norm_label, int(recursive), now),
            )
            row = conn.execute("SELECT id FROM source_folders WHERE path = ?", (path,)).fetchone()
            return int(row["id"])

    def list_source_folders(
        self,
        *,
        enabled_only: bool = False,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        """List configured source folders (excludes archived sources by default)."""
        clauses = ["1=1"]
        if not include_archived:
            clauses.append("COALESCE(is_archived, 0) = 0")
        if enabled_only:
            clauses.append("enabled = 1")
        sql = f"SELECT * FROM source_folders WHERE {' AND '.join(clauses)} ORDER BY id ASC"
        with self.read_connection() as conn:
            return [dict(r) for r in conn.execute(sql).fetchall()]

    def set_source_folder_enabled(self, folder_id: int, enabled: bool) -> None:
        """Enable or disable a source folder without deleting its catalog history."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE source_folders SET enabled = ? WHERE id = ?",
                (int(enabled), folder_id),
            )

    def archive_source_folder(self, folder_id: int) -> None:
        """Archive a source folder: removes from active scans while retaining ALL dedup hashes & metadata."""
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE source_folders
                SET enabled = 0, is_archived = 1, archived_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), folder_id),
            )

    def remove_source_unexported_only(self, folder_id: int) -> int:
        """Delete ONLY unexported catalog rows for a source (preserves export_items & exported hashes)."""
        with self.transaction() as conn:
            unexported_ids = [
                int(r["id"])
                for r in conn.execute(
                    """
                    SELECT f.id FROM files f
                    WHERE f.source_folder_id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM export_items ei
                          WHERE (ei.file_id = f.id OR (f.blake3_hash IS NOT NULL AND ei.source_hash = f.blake3_hash))
                            AND ei.verified_copy_hash_match = 1
                      )
                    """,
                    (folder_id,),
                ).fetchall()
            ]
            if unexported_ids:
                for start in range(0, len(unexported_ids), 500):
                    chunk = unexported_ids[start : start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    conn.execute(f"DELETE FROM files WHERE id IN ({placeholders})", chunk)
                    if self._fts5_enabled:
                        conn.execute(
                            f"DELETE FROM media_search_fts WHERE file_id IN ({placeholders})", chunk
                        )
            # Archive the source row rather than cascading away verified exported history.
            conn.execute(
                """
                UPDATE source_folders
                SET enabled = 0, is_archived = 1, archived_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), folder_id),
            )
            return len(unexported_ids)

    def mark_source_missing(self, folder_id: int, missing: bool) -> None:
        """Mark files under an offline/deleted source folder without purging hashes."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE files SET source_missing = ? WHERE source_folder_id = ?",
                (int(missing), folder_id),
            )

    def count_historical_exported_hashes(self) -> int:
        """Return count of distinct verified exported BLAKE3 hashes retained for permanent dedup."""
        with self.read_connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(DISTINCT source_hash) AS cnt
                FROM export_items
                WHERE verified_copy_hash_match = 1 AND source_hash IS NOT NULL AND source_hash != ''
                """
            ).fetchone()
            return int(row["cnt"] or 0)

    def set_source_custom_destination(self, folder_id: int, custom_dest: str | None) -> None:
        """Assign or clear (``None``) a custom export destination folder for one source."""
        val = custom_dest.strip() if custom_dest and custom_dest.strip() else None
        with self.transaction() as conn:
            conn.execute(
                "UPDATE source_folders SET custom_destination = ? WHERE id = ?",
                (val, folder_id),
            )

    def list_export_targets(self, default_dest: str = "") -> list[dict[str, Any]]:
        """Return export targets: Default target plus one entry per custom source destination."""
        import os

        sources = self.list_source_folders(enabled_only=True, include_archived=False)
        default_sources: list[dict[str, Any]] = []
        custom_groups: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        for s in sources:
            cd = str(s.get("custom_destination") or "").strip()
            if not cd:
                default_sources.append(s)
            else:
                norm = os.path.normcase(os.path.normpath(cd))
                if norm not in custom_groups:
                    custom_groups[norm] = (cd, [])
                custom_groups[norm][1].append(s)

        targets: list[dict[str, Any]] = [
            {
                "kind": "default",
                "destination": default_dest,
                "source_ids": [int(s["id"]) for s in default_sources],
                "source_count": len(default_sources),
                "label": (
                    f"Default Destination ({default_dest or 'Not set'}) — {len(default_sources)} source(s)"
                ),
            }
        ]
        for cd, group_sources in sorted(custom_groups.values(), key=lambda t: t[0].lower()):
            targets.append(
                {
                    "kind": "custom",
                    "destination": cd,
                    "source_ids": [int(s["id"]) for s in group_sources],
                    "source_count": len(group_sources),
                    "label": f"Custom: {cd} — {len(group_sources)} source(s)",
                }
            )
        return targets

    def list_distinct_destinations(self) -> list[str]:
        """Return distinct custom destination paths configured on source folders."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT custom_destination AS d
                FROM source_folders
                WHERE custom_destination IS NOT NULL AND custom_destination != ''
                ORDER BY d ASC
                """
            ).fetchall()
            return [str(r["d"]) for r in rows]

    def get_historical_exported_hashes(self, destination_root: str | None = None) -> dict[str, str]:
        """Return ``{source_hash: verified_destination_path}`` across verified exports.

        When ``destination_root`` is supplied, filters strictly to verified exports inside
        that destination root (enabling independent per-destination deduplication).
        """
        import os

        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT ei.source_hash, ei.destination_path,
                       COALESCE(NULLIF(ei.dest_root, ''), er.destination_root) AS eff_root,
                       ei.id
                FROM export_items ei
                JOIN export_runs er ON er.id = ei.export_run_id
                WHERE ei.verified_copy_hash_match = 1
                  AND ei.status != 'removed_junk'
                  AND ei.source_hash IS NOT NULL AND ei.source_hash != ''
                  AND ei.destination_path != ''
                ORDER BY ei.id DESC
                """
            ).fetchall()
        target_norm = (
            os.path.normcase(os.path.normpath(destination_root.strip()))
            if destination_root and destination_root.strip()
            else ""
        )
        out: dict[str, str] = {}
        for r in rows:
            if target_norm:
                eff_norm = os.path.normcase(os.path.normpath(str(r["eff_root"] or "")))
                if eff_norm != target_norm:
                    continue
            sh = str(r["source_hash"])
            if sh not in out:
                out[sh] = str(r["destination_path"])
        return out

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
            paths = [r.abs_path for r in records]
            id_rows = _chunked_in_query(
                conn,
                "SELECT id FROM files WHERE abs_path IN ({placeholders})",
                paths,
            )
            self._sync_fts_for_file_ids(conn, [int(r["id"]) for r in id_rows])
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

    def fetch_non_junk_files(
        self,
        *,
        only_missing_metadata: bool = False,
        include_archived: bool = False,
        source_folder_ids: list[int] | None = None,
    ) -> list[FileRecord]:
        """Return non-junk, non-recycled files as typed ``FileRecord`` instances."""
        if source_folder_ids is not None and len(source_folder_ids) == 0:
            return []
        sql = """
            SELECT f.* FROM files f
            LEFT JOIN media_metadata m ON m.file_id = f.id
            LEFT JOIN source_folders sf ON sf.id = f.source_folder_id
            WHERE f.is_junk = 0 AND COALESCE(f.deleted_after_export, 0) = 0
        """
        if not include_archived:
            sql += " AND COALESCE(sf.is_archived, 0) = 0"
        if only_missing_metadata:
            sql += " AND m.file_id IS NULL"
        with self.read_connection() as conn:
            if source_folder_ids is not None:
                rows = _chunked_in_query(
                    conn,
                    sql + " AND f.source_folder_id IN ({placeholders}) ORDER BY f.id ASC",
                    list(dict.fromkeys(int(i) for i in source_folder_ids)),
                )
            else:
                rows = conn.execute(sql + " ORDER BY f.id ASC").fetchall()
            return [row_to_file_record(r) for r in rows]

    def fetch_files_by_ids(self, file_ids: list[int]) -> list[FileRecord]:
        """Fetch specific file records by ID (chunk-safe beyond 32,766 variables)."""
        if not file_ids:
            return []
        unique_ids = list(dict.fromkeys(int(i) for i in file_ids))
        with self.read_connection() as conn:
            rows = _chunked_in_query(
                conn, "SELECT * FROM files WHERE id IN ({placeholders})", unique_ids
            )
            return [row_to_file_record(r) for r in rows]

    def fetch_file_ids_for_recheck(self, slice_name: str) -> list[int]:
        """Return file IDs matching a targeted category slice (never touches disk)."""
        clauses = ["COALESCE(f.deleted_after_export, 0) = 0"]
        if slice_name == "junk":
            clauses.append("f.is_junk = 1")
        elif slice_name == "screenshots":
            clauses.append("f.is_junk = 0 AND COALESCE(m.is_screenshot, 0) = 1")
        elif slice_name == "unknown_device":
            clauses.append(
                "f.is_junk = 0 AND COALESCE(m.normalized_device, 'Unknown') IN ('Unknown', '', 'UnknownDevice')"
            )
        elif slice_name == "missing_date":
            clauses.append("f.is_junk = 0 AND (m.capture_date IS NULL OR m.capture_date = '')")
        elif slice_name == "low_conf_screenshots":
            clauses.append(
                "f.is_junk = 0 AND COALESCE(m.screenshot_score, 0) >= 0.35 AND COALESCE(m.screenshot_score, 0) <= 0.75"
            )
        else:
            raise ValueError(f"Unknown re-check slice: {slice_name}")
        sql = f"""
            SELECT f.id FROM files f
            LEFT JOIN media_metadata m ON m.file_id = f.id
            WHERE {' AND '.join(clauses)}
            ORDER BY f.id ASC
        """
        with self.read_connection() as conn:
            return [int(r["id"]) for r in conn.execute(sql).fetchall()]

    def fetch_existing_for_rule_recheck(self) -> list[dict[str, Any]]:
        """Load compact existing rows needed for instant DB-only junk/screenshot/device re-check."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    f.id, f.abs_path, f.file_name, f.extension, f.category,
                    f.file_size, f.is_junk, f.junk_reason,
                    m.camera_make, m.camera_model, m.normalized_device, m.device_source,
                    m.width, m.height, m.duration_sec, m.is_screenshot, m.screenshot_score,
                    m.raw_exif_json, rm.raw_json_zlib
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN media_raw_metadata rm ON rm.file_id = f.id
                WHERE COALESCE(f.deleted_after_export, 0) = 0
                ORDER BY f.id ASC
                """
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                blob = d.pop("raw_json_zlib", None)
                if blob:
                    exif_obj, _ffp, _raw = _decompress_raw_json(blob)
                    d["raw_exif_json"] = json.dumps(exif_obj, ensure_ascii=False, default=str)
                out.append(d)
            return out

    def apply_bulk_classification(
        self,
        file_ids: list[int],
        *,
        is_junk: bool | None = None,
        junk_reason: str = "manual_override",
        is_screenshot: bool | None = None,
    ) -> int:
        """Apply bulk classification updates safely using ``executemany``."""
        if not file_ids:
            return 0
        now = utc_now_iso()
        unique_ids = list(dict.fromkeys(int(i) for i in file_ids))
        with self.transaction() as conn:
            if is_junk is not None:
                reason = junk_reason if is_junk else ""
                conn.executemany(
                    "UPDATE files SET is_junk = ?, junk_reason = ?, updated_at = ? WHERE id = ?",
                    [(int(is_junk), reason, now, fid) for fid in unique_ids],
                )
            if is_screenshot is not None:
                conn.executemany(
                    "INSERT OR IGNORE INTO media_metadata(file_id, extracted_at) VALUES (?, ?)",
                    [(fid, now) for fid in unique_ids],
                )
                score = 1.0 if is_screenshot else 0.0
                conn.executemany(
                    """
                    UPDATE media_metadata
                    SET is_screenshot = ?, screenshot_score = ?,
                        screenshot_signals_json = '{"manual_override": true}'
                    WHERE file_id = ?
                    """,
                    [(int(is_screenshot), score, fid) for fid in unique_ids],
                )
            self._sync_fts_for_file_ids(conn, unique_ids)
        return len(unique_ids)

    def apply_rule_recheck_updates(
        self,
        file_updates: list[tuple[int, str, int]],
        meta_updates: list[tuple[int, float, str, str, str, int]],
    ) -> None:
        """Persist instant DB-only rule re-check updates in one serialized transaction.

        Args:
            file_updates: ``[(is_junk_int, junk_reason, file_id), ...]``.
            meta_updates: ``[(is_screenshot_int, score, signals_json, normalized_device, device_source, file_id), ...]``.
        """
        now = utc_now_iso()
        with self.transaction() as conn:
            if file_updates:
                conn.executemany(
                    "UPDATE files SET is_junk = ?, junk_reason = ?, updated_at = ? WHERE id = ?",
                    [(ij, reason, now, fid) for ij, reason, fid in file_updates],
                )
            if meta_updates:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO media_metadata(file_id, extracted_at) VALUES (?, ?)
                    """,
                    [(row[5], now) for row in meta_updates],
                )
                conn.executemany(
                    """
                    UPDATE media_metadata
                    SET is_screenshot = ?, screenshot_score = ?,
                        screenshot_signals_json = ?,
                        normalized_device = ?, device_source = ?
                    WHERE file_id = ?
                    """,
                    meta_updates,
                )
            touched_ids = [int(r[2]) for r in file_updates] + [int(r[5]) for r in meta_updates]
            self._sync_fts_for_file_ids(conn, touched_ids)

    def query_catalog(
        self,
        *,
        search: str = "",
        category: str = "",
        include_junk: bool = False,
        junk_filter: str = "",
        destination_filter: str = "",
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
            junk_filter=junk_filter,
            destination_filter=destination_filter,
            only_screenshots=only_screenshots,
            only_duplicates=only_duplicates,
            only_unique=only_unique,
            device=device,
            use_fts=self._fts5_enabled,
        )
        sql = f"""
            SELECT
                f.id, f.source_folder_id, f.abs_path, f.rel_path, f.file_name, f.extension,
                f.file_type, f.category, f.file_size, f.mtime_ns, f.ctime_ns, f.atime_ns,
                f.is_junk, f.junk_reason, f.blake3_hash, f.pair_group_id,
                f.export_bucket, f.planned_export_path,
                COALESCE(f.device_platform, 'Other') AS device_platform,
                COALESCE(f.is_downloaded_video, 0) AS is_downloaded_video,
                COALESCE(f.is_social_media, 0) AS is_social_media,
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
            LEFT JOIN source_folders sf ON sf.id = f.source_folder_id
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
        junk_filter: str = "",
        destination_filter: str = "",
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
            junk_filter=junk_filter,
            destination_filter=destination_filter,
            only_screenshots=only_screenshots,
            only_duplicates=only_duplicates,
            only_unique=only_unique,
            device=device,
            use_fts=self._fts5_enabled,
        )
        sql = f"""
            SELECT COUNT(*) AS cnt
            FROM files f
            LEFT JOIN source_folders sf ON sf.id = f.source_folder_id
            LEFT JOIN media_metadata m ON m.file_id = f.id
            LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
            WHERE {where_sql}
        """
        with self.read_connection() as conn:
            row = conn.execute(sql, params).fetchone()
            return int(row["cnt"] or 0)

    def get_file_detail(self, file_id: int) -> dict[str, Any] | None:
        """Fetch full detail record, lazily decompressing cold zlib raw metadata for ONE row."""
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
                    rm.raw_json_zlib,
                    ai.caption AS ai_caption, ai.tags_json AS ai_tags_json,
                    ai.category AS ai_category, ai.event_label AS ai_event_label,
                    ai.scene_type AS ai_scene_type, ai.quality_notes AS ai_quality_notes
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN media_raw_metadata rm ON rm.file_id = f.id
                LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
                WHERE f.id = ?
                """,
                (file_id,),
            ).fetchone()
            if row is None:
                return None
            detail = dict(row)
            blob = detail.pop("raw_json_zlib", None)
            if blob:
                exif_obj, ffp_obj, raw_text = _decompress_raw_json(blob)
                detail["raw_exif_json"] = json.dumps(exif_obj, ensure_ascii=False, default=str)
                detail["raw_ffprobe_json"] = json.dumps(ffp_obj, ensure_ascii=False, default=str)
                detail["all_metadata_json"] = raw_text
            else:
                detail["all_metadata_json"] = None
            return detail

    @staticmethod
    def _build_catalog_where(
        *,
        search: str,
        category: str,
        include_junk: bool,
        junk_filter: str = "",
        destination_filter: str = "",
        only_screenshots: bool,
        only_duplicates: bool,
        only_unique: bool,
        device: str,
        use_fts: bool = False,
    ) -> tuple[str, list[Any]]:
        clauses = ["COALESCE(f.deleted_after_export, 0) = 0"]
        params: list[Any] = []
        mode = junk_filter.lower().strip() if junk_filter else ("all" if include_junk else "hide")
        if mode == "hide":
            clauses.append("f.is_junk = 0")
        elif mode == "only":
            clauses.append("f.is_junk = 1")
        elif mode == "presets":
            clauses.append("f.is_junk = 1 AND f.junk_reason = 'editing_preset_or_asset'")
        dest_mode = destination_filter.strip()
        if dest_mode and dest_mode.lower() != "all":
            if dest_mode.lower() == "default":
                clauses.append("COALESCE(NULLIF(sf.custom_destination, ''), '') = ''")
            else:
                clauses.append("LOWER(COALESCE(sf.custom_destination, '')) = LOWER(?)")
                params.append(dest_mode)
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
            fts_expr = _build_fts_query(search) if use_fts else None
            if fts_expr is not None:
                clauses.append(
                    "f.id IN (SELECT file_id FROM media_search_fts WHERE media_search_fts MATCH ?)"
                )
                params.append(fts_expr)
            else:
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
            self._sync_fts_for_file_ids(conn, [file_id])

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
        """Return distinct normalized device names present in the catalog (matches DevicesView)."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT COALESCE(m.normalized_device, 'Unknown') AS dev
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                WHERE COALESCE(f.deleted_after_export, 0) = 0
                ORDER BY dev ASC
                """
            ).fetchall()
            return [str(r["dev"]) for r in rows]

    # ------------------------------------------------------------------
    # Devices, Aliases & Rearrange Repository Methods (v7)
    # ------------------------------------------------------------------
    def get_device_aliases_map(self) -> dict[str, tuple[str, str]]:
        """Return ``{raw_key_lower: (display_name, platform)}`` persisted in ``device_aliases``."""
        with self.read_connection() as conn:
            rows = conn.execute("SELECT raw_key, display_name, platform FROM device_aliases").fetchall()
            return {
                str(r["raw_key"]).strip().lower(): (str(r["display_name"]), str(r["platform"]))
                for r in rows
            }

    def upsert_device_alias(self, raw_key: str, display_name: str, platform: str) -> None:
        """Persist a single rename/merge rule so future scans normalize automatically."""
        key = raw_key.strip().lower()
        if not key:
            return
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO device_aliases(raw_key, display_name, platform, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(raw_key) DO UPDATE SET
                    display_name = excluded.display_name,
                    platform = excluded.platform,
                    updated_at = excluded.updated_at
                """,
                (key, display_name.strip(), platform.strip() or "Other", utc_now_iso()),
            )

    def list_devices_summary(
        self,
        *,
        search: str = "",
        platform: str = "All",
        unknown_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return aggregated device summary rows for the Devices tab."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    COALESCE(m.normalized_device, 'Unknown') AS device_name,
                    COALESCE(NULLIF(f.device_platform, ''), 'Other') AS platform,
                    COUNT(DISTINCT f.id) AS file_count,
                    COALESCE(SUM(CASE WHEN COALESCE(f.deleted_after_export, 0) = 0 THEN f.file_size ELSE 0 END), 0) AS total_bytes,
                    GROUP_CONCAT(DISTINCT COALESCE(m.device_source, 'none')) AS sources,
                    GROUP_CONCAT(DISTINCT NULLIF(TRIM(COALESCE(m.camera_make, '') || ' ' || COALESCE(m.camera_model, '')), '')) AS sample_raw_tags,
                    MIN(f.abs_path) AS sample_path,
                    GROUP_CONCAT(DISTINCT NULLIF(f.capture_app, '')) AS capture_apps
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                WHERE f.is_junk = 0 AND COALESCE(f.deleted_after_export, 0) = 0
                GROUP BY COALESCE(m.normalized_device, 'Unknown'), COALESCE(NULLIF(f.device_platform, ''), 'Other')
                ORDER BY file_count DESC, device_name ASC
                """
            ).fetchall()

        s_low = search.strip().lower()
        p_filter = platform.strip()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            dev_name = str(d["device_name"] or "Unknown")
            plat = str(d["platform"] or "Other")
            raw_tags = str(d.get("sample_raw_tags") or "")[:120]
            sample_path = str(d.get("sample_path") or "")
            sample_folders = " / ".join(Path(sample_path).parts[-4:-1]) if sample_path else ""
            is_unknown = (
                dev_name.lower() in {"", "unknown", "unknowndevice", "unknown device"}
                or dev_name.startswith(("SM-", "ASUS_Z01", "ASUS_I00", "CPH", "RMX", "V2"))
                or bool(re.match(r"^\d{2,4}\s+", dev_name))
            )
            status = "Needs Review" if is_unknown else ("App Tagged" if d.get("capture_apps") else "Verified")
            if p_filter and p_filter != "All" and plat != p_filter:
                continue
            if unknown_only and not is_unknown:
                continue
            if s_low and s_low not in dev_name.lower() and s_low not in plat.lower() and s_low not in raw_tags.lower():
                continue
            out.append(
                {
                    "device_name": dev_name,
                    "platform": plat,
                    "file_count": int(d["file_count"] or 0),
                    "total_bytes": int(d["total_bytes"] or 0),
                    "device_source": str(d.get("sources") or "none"),
                    "sample_raw_tags": raw_tags,
                    "sample_folders": sample_folders,
                    "capture_apps": str(d.get("capture_apps") or ""),
                    "status": status,
                }
            )
        return out

    def rename_or_merge_devices(
        self,
        old_names: list[str],
        new_name: str,
        new_platform: str,
    ) -> tuple[int, int, list[int]]:
        """Rename or merge 1+ device names permanently via ``device_aliases`` + SQLite + FTS5.

        Returns:
            Tuple ``(updated_file_count, already_exported_count, affected_file_ids)``.
        """
        cleaned_new = new_name.strip()
        if not old_names or not cleaned_new:
            return 0, 0, []
        plat = new_platform.strip() or _infer_basic_platform(cleaned_new)
        now = utc_now_iso()
        unique_olds = list(dict.fromkeys(n.strip() for n in old_names if n.strip()))

        with self.transaction() as conn:
            for old in unique_olds:
                if old.lower() != cleaned_new.lower():
                    conn.execute(
                        """
                        INSERT INTO device_aliases(raw_key, display_name, platform, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(raw_key) DO UPDATE SET
                            display_name = excluded.display_name,
                            platform = excluded.platform,
                            updated_at = excluded.updated_at
                        """,
                        (old.lower(), cleaned_new, plat, now),
                    )
            rows = _chunked_in_query(
                conn,
                "SELECT file_id FROM media_metadata WHERE normalized_device IN ({placeholders})",
                unique_olds,
            )
            fids = [int(r["file_id"]) for r in rows]
            if fids:
                conn.executemany(
                    "UPDATE media_metadata SET normalized_device = ?, device_source = 'alias' WHERE file_id = ?",
                    [(cleaned_new, fid) for fid in fids],
                )
                conn.executemany(
                    "UPDATE files SET device_platform = ?, updated_at = ? WHERE id = ?",
                    [(plat, now, fid) for fid in fids],
                )
                self._sync_fts_for_file_ids(conn, fids)

            exported_cnt = 0
            if fids:
                exp_rows = _chunked_in_query(
                    conn,
                    """
                    SELECT COUNT(DISTINCT file_id) AS cnt FROM export_items
                    WHERE file_id IN ({placeholders}) AND verified_copy_hash_match = 1
                    """,
                    fids,
                )
                exported_cnt = sum(int(r["cnt"] or 0) for r in exp_rows)
            return len(fids), exported_cnt, fids

    def fetch_rows_for_device_redetect(self) -> list[dict[str, Any]]:
        """Load metadata + cold JSON + path/time context for DB-only video & folder-consensus detection."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    f.id, f.source_folder_id, f.abs_path, f.file_name, f.extension, f.category,
                    f.file_size, f.is_junk, f.device_platform, f.capture_app,
                    COALESCE(f.is_downloaded_video, 0) AS is_downloaded_video,
                    COALESCE(f.is_social_media, 0) AS is_social_media,
                    sf.path AS source_root_path,
                    m.camera_make, m.camera_model, m.normalized_device, m.device_source,
                    m.capture_date, m.duration_sec, m.is_screenshot,
                    m.raw_exif_json, m.raw_ffprobe_json, rm.raw_json_zlib
                FROM files f
                LEFT JOIN source_folders sf ON sf.id = f.source_folder_id
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN media_raw_metadata rm ON rm.file_id = f.id
                WHERE COALESCE(f.deleted_after_export, 0) = 0
                ORDER BY f.id ASC
                """
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                blob = d.pop("raw_json_zlib", None)
                if blob:
                    exif_obj, ffp_obj, _raw = _decompress_raw_json(blob)
                    d["raw_exif_json"] = json.dumps(exif_obj, ensure_ascii=False, default=str)
                    d["raw_ffprobe_json"] = json.dumps(ffp_obj, ensure_ascii=False, default=str)
                out.append(d)
            return out

    def apply_device_redetect_updates(
        self,
        meta_updates: list[tuple[str, str, int]],
        file_updates: list[tuple[str, str, int]],
        *,
        extra_file_flags: list[tuple[int, int, int]] | None = None,
        screenshot_ids: list[int] | None = None,
    ) -> None:
        """Persist DB-only 5-layer + video + consensus device updates and refresh FTS5."""
        now = utc_now_iso()
        touched: list[int] = []
        with self.transaction() as conn:
            if meta_updates:
                conn.executemany(
                    "INSERT OR IGNORE INTO media_metadata(file_id, extracted_at) VALUES (?, ?)",
                    [(row[2], now) for row in meta_updates],
                )
                conn.executemany(
                    "UPDATE media_metadata SET normalized_device = ?, device_source = ? WHERE file_id = ?",
                    meta_updates,
                )
                touched.extend(int(row[2]) for row in meta_updates)
            if file_updates:
                conn.executemany(
                    "UPDATE files SET device_platform = ?, capture_app = ?, updated_at = ? WHERE id = ?",
                    [(plat, app, now, fid) for plat, app, fid in file_updates],
                )
                touched.extend(int(row[2]) for row in file_updates)
            if extra_file_flags:
                conn.executemany(
                    "UPDATE files SET is_downloaded_video = ?, is_social_media = ?, updated_at = ? WHERE id = ?",
                    [(is_dl, is_soc, now, fid) for is_dl, is_soc, fid in extra_file_flags],
                )
                touched.extend(int(row[2]) for row in extra_file_flags)
            if screenshot_ids:
                conn.executemany(
                    "INSERT OR IGNORE INTO media_metadata(file_id, extracted_at) VALUES (?, ?)",
                    [(fid, now) for fid in screenshot_ids],
                )
                conn.executemany(
                    "UPDATE media_metadata SET is_screenshot = 1, screenshot_score = MAX(COALESCE(screenshot_score, 0), 0.90) WHERE file_id = ?",
                    [(fid,) for fid in screenshot_ids],
                )
                touched.extend(int(fid) for fid in screenshot_ids)
            self._sync_fts_for_file_ids(conn, touched)

    def list_verified_export_items_for_root(self, destination_root: str) -> list[dict[str, Any]]:
        """Return latest verified ``export_items`` rows for a destination root joined with catalog data."""
        import os

        target_norm = os.path.normcase(os.path.normpath(destination_root.strip()))
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    ei.id AS export_item_id, ei.export_run_id, ei.file_id,
                    ei.source_path, ei.destination_path, ei.sidecar_path,
                    ei.source_hash, ei.dest_hash, ei.verified_copy_hash_match,
                    COALESCE(NULLIF(ei.dest_root, ''), er.destination_root) AS destination_root,
                    f.source_folder_id, f.rel_path, f.file_name, f.extension,
                    f.file_type, f.category, f.file_size, f.mtime_ns, f.ctime_ns, f.atime_ns,
                    f.blake3_hash, f.pair_group_id, f.device_platform, f.capture_app,
                    COALESCE(f.is_junk, 0) AS is_junk, COALESCE(f.junk_reason, '') AS junk_reason,
                    COALESCE(f.is_downloaded_video, 0) AS is_downloaded_video,
                    COALESCE(f.is_social_media, 0) AS is_social_media,
                    m.capture_date, m.date_source, m.date_confidence,
                    m.camera_make, m.camera_model, m.normalized_device, m.device_source,
                    m.width, m.height, m.duration_sec, m.video_codec, m.audio_codec, m.frame_rate,
                    m.gps_lat, m.gps_lon, m.location_place, m.location_city, m.location_district,
                    m.location_state, m.location_country, m.location_country_code, m.location_source,
                    m.orientation, m.is_screenshot, m.screenshot_score, m.screenshot_signals_json,
                    m.extractor_used,
                    ai.caption AS ai_caption, ai.event_label AS ai_event_label,
                    ai.category AS ai_category, ai.tags_json AS ai_tags_json
                FROM export_items ei
                JOIN export_runs er ON er.id = ei.export_run_id
                LEFT JOIN files f ON f.id = ei.file_id
                LEFT JOIN media_metadata m ON m.file_id = ei.file_id
                LEFT JOIN ai_enrichment ai ON ai.blake3_hash = COALESCE(ei.source_hash, f.blake3_hash)
                WHERE er.is_dry_run = 0
                  AND ei.status = 'copied'
                  AND ei.verified_copy_hash_match = 1
                  AND ei.destination_path != ''
                ORDER BY ei.id DESC
                """
            ).fetchall()

        seen_files: set[int] = set()
        out: list[dict[str, Any]] = []
        for r in rows:
            root_norm = os.path.normcase(os.path.normpath(str(r["destination_root"] or "")))
            if root_norm != target_norm:
                continue
            fid = int(r["file_id"] or 0)
            if fid and fid in seen_files:
                continue
            if fid:
                seen_files.add(fid)
            out.append(dict(r))
        return out

    def count_unexported_unique_files(
        self,
        destination_root: str,
        *,
        source_folder_ids: list[int] | None = None,
    ) -> int:
        """Count non-junk unique files for a destination target not yet verified-exported there."""
        exported = set(self.get_historical_exported_hashes(destination_root).keys())
        files = self.fetch_non_junk_files(source_folder_ids=source_folder_ids)
        seen: set[str] = set()
        count = 0
        for f in files:
            if f.source_missing:
                continue
            if f.blake3_hash:
                if f.blake3_hash in exported or f.blake3_hash in seen:
                    continue
                seen.add(f.blake3_hash)
            count += 1
        return count

    def update_export_item_status(
        self, export_item_id: int, status: str, *, error_message: str = ""
    ) -> None:
        """Update status (e.g., ``'removed_junk'``) on an ``export_items`` audit row."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE export_items SET status = ?, error_message = ? WHERE id = ?",
                (status, error_message, export_item_id),
            )

    def apply_rearrange_batch(self, run_id: str, moves: list[dict[str, Any]]) -> None:
        """Persist rearranged destination & sidecar paths atomically into SQLite + ``rearrange_logs``."""
        if not moves:
            return
        now = utc_now_iso()
        with self.transaction() as conn:
            for mv in moves:
                eid = int(mv["export_item_id"])
                fid = int(mv["file_id"])
                old_dest = str(mv["old_dest_path"])
                new_dest = str(mv["new_dest_path"])
                old_sc = str(mv.get("old_sidecar_path") or "")
                new_sc = str(mv.get("new_sidecar_path") or "")
                bucket = str(mv.get("bucket_label") or "")
                status = str(mv.get("status") or "moved")
                err = str(mv.get("error_message") or "")
                if status == "moved":
                    conn.execute(
                        "UPDATE export_items SET destination_path = ?, sidecar_path = ? WHERE id = ?",
                        (new_dest, new_sc, eid),
                    )
                    if fid:
                        conn.execute(
                            "UPDATE files SET planned_export_path = ?, export_bucket = ?, updated_at = ? WHERE id = ?",
                            (new_dest, bucket, now, fid),
                        )
                conn.execute(
                    """
                    INSERT INTO rearrange_logs(
                        run_id, export_item_id, file_id, old_dest_path, new_dest_path,
                        old_sidecar_path, new_sidecar_path, status, error_message, moved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, eid, fid, old_dest, new_dest, old_sc, new_sc, status, err, now),
                )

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
                        "{}",
                        "{}",
                        m.extractor_used,
                        now,
                    )
                    for fid, m in items
                ],
            )
            cold_rows = [
                (fid, _compress_raw_json({"exif": m.raw_exif, "ffprobe": m.raw_ffprobe}))
                for fid, m in items
                if m.raw_exif or m.raw_ffprobe
            ]
            if cold_rows:
                conn.executemany(
                    """
                    INSERT INTO media_raw_metadata(file_id, raw_json_zlib) VALUES (?, ?)
                    ON CONFLICT(file_id) DO UPDATE SET raw_json_zlib = excluded.raw_json_zlib
                    """,
                    cold_rows,
                )
            conn.executemany(
                "UPDATE files SET device_platform = ?, capture_app = ?, is_downloaded_video = ?, is_social_media = ? WHERE id = ?",
                [
                    (
                        m.device_platform or "Other",
                        m.capture_app or "",
                        int(m.is_downloaded_video),
                        int(m.is_social_media),
                        fid,
                    )
                    for fid, m in items
                ],
            )
            self._sync_fts_for_file_ids(conn, [fid for fid, _ in items])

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
        """Return map ``file_id -> MetadataRecord`` (chunk-safe, unpacks cold zlib blobs & platform)."""
        with self.read_connection() as conn:
            base_sql = (
                "SELECT m.*, rm.raw_json_zlib, f.device_platform, f.capture_app, "
                "COALESCE(f.is_downloaded_video, 0) AS is_downloaded_video, "
                "COALESCE(f.is_social_media, 0) AS is_social_media "
                "FROM media_metadata m "
                "JOIN files f ON f.id = m.file_id "
                "LEFT JOIN media_raw_metadata rm ON rm.file_id = m.file_id"
            )
            if file_ids is None:
                rows = conn.execute(base_sql).fetchall()
            elif not file_ids:
                return {}
            else:
                unique_ids = list(dict.fromkeys(int(i) for i in file_ids))
                rows = _chunked_in_query(
                    conn,
                    f"{base_sql} WHERE m.file_id IN ({{placeholders}})",
                    unique_ids,
                )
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

    def _build_dedup_group_where(
        self,
        group_type: str | None,
        *,
        filter_export_status: str = "all",
        search: str = "",
    ) -> tuple[str, list[Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if group_type:
            clauses.append("dg.group_type = ?")
            params.append(group_type)
        status_mode = (filter_export_status or "all").lower().strip()
        if status_mode == "verified_exported":
            clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM dedup_members dm
                    JOIN files f ON f.id = dm.file_id
                    JOIN export_items ei
                      ON ei.source_hash = f.blake3_hash
                     AND ei.verified_copy_hash_match = 1
                     AND ei.destination_path != ''
                    WHERE dm.group_id = dg.id
                      AND dm.is_keeper = 0
                      AND COALESCE(f.deleted_after_export, 0) = 0
                )
                """
            )
        elif status_mode == "not_exported":
            clauses.append(
                """
                NOT EXISTS (
                    SELECT 1 FROM dedup_members dm
                    JOIN files f ON f.id = dm.file_id
                    JOIN export_items ei
                      ON ei.source_hash = f.blake3_hash
                     AND ei.verified_copy_hash_match = 1
                     AND ei.destination_path != ''
                    WHERE dm.group_id = dg.id AND dm.is_keeper = 0
                )
                """
            )
        elif status_mode == "recycled":
            clauses.append(
                """
                NOT EXISTS (
                    SELECT 1 FROM dedup_members dm
                    JOIN files f ON f.id = dm.file_id
                    WHERE dm.group_id = dg.id
                      AND dm.is_keeper = 0
                      AND COALESCE(f.deleted_after_export, 0) = 0
                )
                """
            )
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM dedup_members dm
                    JOIN files f ON f.id = dm.file_id
                    WHERE dm.group_id = dg.id
                      AND (f.file_name LIKE ? OR f.abs_path LIKE ?)
                )
                """
            )
            params.extend([like, like])
        return " AND ".join(clauses), params

    def count_dedup_groups(
        self,
        group_type: str | None = None,
        *,
        filter_export_status: str = "all",
        search: str = "",
    ) -> int:
        """Count duplicate groups matching type, export-verification status, and search."""
        where_sql, params = self._build_dedup_group_where(
            group_type, filter_export_status=filter_export_status, search=search
        )
        with self.read_connection() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM dedup_groups dg WHERE {where_sql}", params
            ).fetchone()
            return int(row["cnt"] or 0)

    def _hydrate_dedup_groups(
        self, conn: sqlite3.Connection, groups: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not groups:
            return []
        group_ids = [int(g["id"]) for g in groups]
        member_rows = _chunked_in_query(
            conn,
            """
            SELECT dm.group_id, dm.is_keeper, dm.distance,
                   f.id AS file_id, f.abs_path, f.file_name, f.file_size,
                   f.category, f.blake3_hash, f.mtime_ns,
                   COALESCE(f.deleted_after_export, 0) AS deleted_after_export,
                   f.deleted_at, f.deleted_verified_dest,
                   m.width, m.height, m.capture_date, m.normalized_device
            FROM dedup_members dm
            JOIN files f ON f.id = dm.file_id
            LEFT JOIN media_metadata m ON m.file_id = f.id
            WHERE dm.group_id IN ({placeholders})
            ORDER BY dm.group_id ASC, dm.is_keeper DESC, f.abs_path ASC
            """,
            group_ids,
        )
        hashes = list(
            {
                str(r["blake3_hash"])
                for r in member_rows
                if r["blake3_hash"]
            }
        )
        verified_by_hash: dict[str, str] = {}
        if hashes:
            export_rows = _chunked_in_query(
                conn,
                """
                SELECT source_hash, destination_path, id
                FROM export_items
                WHERE source_hash IN ({placeholders})
                  AND verified_copy_hash_match = 1
                  AND destination_path != ''
                ORDER BY id DESC
                """,
                hashes,
            )
            for er in export_rows:
                sh = str(er["source_hash"])
                if sh not in verified_by_hash:
                    verified_by_hash[sh] = str(er["destination_path"])

        members_by_group: dict[int, list[dict[str, Any]]] = {gid: [] for gid in group_ids}
        for r in member_rows:
            m = dict(r)
            digest = str(m.get("blake3_hash") or "")
            vdest = verified_by_hash.get(digest, "")
            recycled = bool(m.get("deleted_after_export"))
            m["verified_dest_path"] = m.get("deleted_verified_dest") or vdest
            if recycled:
                m["export_status"] = "recycled"
            elif vdest:
                m["export_status"] = "verified_exported"
            else:
                m["export_status"] = "not_exported"
            members_by_group[int(m["group_id"])].append(m)

        for group in groups:
            g_members = members_by_group.get(int(group["id"]), [])
            group["members"] = g_members
            non_keepers = [m for m in g_members if not int(m.get("is_keeper") or 0)]
            if non_keepers and all(m["export_status"] == "recycled" for m in non_keepers):
                group["group_export_status"] = "recycled"
            elif any(m["export_status"] == "verified_exported" for m in non_keepers):
                group["group_export_status"] = "verified_exported"
            else:
                group["group_export_status"] = "not_exported"
        return groups

    def list_dedup_groups_page(
        self,
        group_type: str | None = None,
        *,
        filter_export_status: str = "all",
        search: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Return a paginated slice of duplicate groups hydrated with live export verification."""
        where_sql, params = self._build_dedup_group_where(
            group_type, filter_export_status=filter_export_status, search=search
        )
        sql = f"""
            SELECT dg.* FROM dedup_groups dg
            WHERE {where_sql}
            ORDER BY dg.reclaimable_bytes DESC, dg.member_count DESC, dg.id ASC
            LIMIT ? OFFSET ?
        """
        with self.read_connection() as conn:
            groups = [dict(r) for r in conn.execute(sql, [*params, limit, offset]).fetchall()]
            return self._hydrate_dedup_groups(conn, groups)

    def list_dedup_groups(self, group_type: str | None = None) -> list[dict[str, Any]]:
        """List all dedup groups with batched member hydration (no N+1 queries)."""
        where_sql, params = self._build_dedup_group_where(group_type)
        sql = f"""
            SELECT dg.* FROM dedup_groups dg
            WHERE {where_sql}
            ORDER BY dg.reclaimable_bytes DESC, dg.member_count DESC, dg.id ASC
        """
        with self.read_connection() as conn:
            groups = [dict(r) for r in conn.execute(sql, params).fetchall()]
            return self._hydrate_dedup_groups(conn, groups)

    def list_eligible_verified_duplicates(
        self,
        *,
        group_ids: list[int] | None = None,
        file_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        """List exact non-keeper duplicate copies eligible for post-export Recycle Bin cleanup."""
        with self.read_connection() as conn:
            base_sql = """
                SELECT
                    dg.id AS group_id, dg.group_type,
                    dm.is_keeper,
                    f.id AS file_id, f.abs_path, f.file_name, f.file_size,
                    f.blake3_hash, COALESCE(f.deleted_after_export, 0) AS deleted_after_export
                FROM dedup_members dm
                JOIN dedup_groups dg ON dg.id = dm.group_id
                JOIN files f ON f.id = dm.file_id
                WHERE dg.group_type = 'exact'
                  AND dm.is_keeper = 0
                  AND COALESCE(f.deleted_after_export, 0) = 0
                  AND f.blake3_hash IS NOT NULL
            """
            if file_ids is not None:
                if not file_ids:
                    return []
                rows = _chunked_in_query(
                    conn,
                    base_sql + " AND f.id IN ({placeholders})",
                    list(dict.fromkeys(int(i) for i in file_ids)),
                )
            elif group_ids is not None:
                if not group_ids:
                    return []
                rows = _chunked_in_query(
                    conn,
                    base_sql + " AND dg.id IN ({placeholders})",
                    list(dict.fromkeys(int(i) for i in group_ids)),
                )
            else:
                rows = conn.execute(base_sql).fetchall()

            if not rows:
                return []

            hashes = list({str(r["blake3_hash"]) for r in rows if r["blake3_hash"]})
            proof_by_hash: dict[str, dict[str, Any]] = {}
            exp_rows = _chunked_in_query(
                conn,
                """
                SELECT ei.source_hash, ei.dest_hash, ei.post_xmp_hash,
                       ei.destination_path, ei.verified_copy_hash_match, ei.xmp_written,
                       er.destination_root, ei.id
                FROM export_items ei
                JOIN export_runs er ON er.id = ei.export_run_id
                WHERE ei.source_hash IN ({placeholders})
                  AND ei.verified_copy_hash_match = 1
                  AND ei.destination_path != ''
                ORDER BY ei.id DESC
                """,
                hashes,
            )
            for er in exp_rows:
                sh = str(er["source_hash"])
                if sh not in proof_by_hash:
                    proof_by_hash[sh] = dict(er)

            eligible: list[dict[str, Any]] = []
            for r in rows:
                digest = str(r["blake3_hash"])
                proof = proof_by_hash.get(digest)
                if not proof:
                    continue
                item = dict(r)
                item["verified_dest_path"] = str(proof["destination_path"])
                item["destination_root"] = str(proof["destination_root"])
                item["source_hash"] = str(proof["source_hash"])
                item["dest_hash"] = proof["dest_hash"]
                item["post_xmp_hash"] = proof["post_xmp_hash"]
                item["xmp_written"] = int(proof["xmp_written"] or 0)
                item["verified_copy_hash_match"] = int(proof["verified_copy_hash_match"] or 0)
                eligible.append(item)
            return eligible

    def get_verified_export_proof_for_hash(self, blake3_hash: str) -> dict[str, Any] | None:
        """Return latest verified ``export_items`` row for a BLAKE3 hash (or None)."""
        if not blake3_hash:
            return None
        with self.read_connection() as conn:
            row = conn.execute(
                """
                SELECT ei.source_hash, ei.dest_hash, ei.post_xmp_hash,
                       ei.destination_path, ei.verified_copy_hash_match, ei.xmp_written,
                       er.destination_root
                FROM export_items ei
                JOIN export_runs er ON er.id = ei.export_run_id
                WHERE ei.source_hash = ?
                  AND ei.verified_copy_hash_match = 1
                  AND ei.destination_path != ''
                ORDER BY ei.id DESC
                LIMIT 1
                """,
                (blake3_hash,),
            ).fetchone()
            return dict(row) if row is not None else None

    def mark_duplicate_recycled(self, file_id: int, verified_dest: str) -> None:
        """Record that an exact duplicate copy was safely moved to the Windows Recycle Bin."""
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE files
                SET deleted_after_export = 1,
                    deleted_at = ?,
                    deleted_verified_dest = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), verified_dest, utc_now_iso(), file_id),
            )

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

    def fetch_ai_candidates_by_ids(self, file_ids: list[int]) -> list[dict[str, Any]]:
        """Return joined metadata records for targeted AI re-check (chunk-safe beyond 32,766)."""
        if not file_ids:
            return []
        unique_ids = list(dict.fromkeys(int(i) for i in file_ids))
        with self.read_connection() as conn:
            rows = _chunked_in_query(
                conn,
                """
                SELECT
                    f.id, f.abs_path, f.file_name, f.extension, f.category,
                    f.file_size, f.blake3_hash, f.pair_group_id,
                    m.capture_date, m.date_source, m.normalized_device,
                    m.width, m.height, m.duration_sec,
                    m.is_screenshot, m.screenshot_score,
                    m.location_place, m.location_city, m.location_district,
                    m.location_state, m.location_country, m.raw_exif_json,
                    rm.raw_json_zlib
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN media_raw_metadata rm ON rm.file_id = f.id
                WHERE f.id IN ({placeholders})
                  AND COALESCE(f.deleted_after_export, 0) = 0
                ORDER BY COALESCE(m.capture_date, '') ASC, f.id ASC
                """,
                unique_ids,
            )
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                blob = d.pop("raw_json_zlib", None)
                if blob:
                    exif_obj, _ffp_obj, _raw = _decompress_raw_json(blob)
                    d["raw_exif_json"] = json.dumps(exif_obj, ensure_ascii=False, default=str)
                out.append(d)
            return out

    def upsert_enrichment(
        self,
        result: EnrichmentResult,
        *,
        reset_suggestions_applied: bool = False,
    ) -> None:
        """Persist a single content-addressed AI enrichment record plus normalized ``ai_tags``."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO ai_enrichment(
                    blake3_hash, model_name, caption, tags_json, category,
                    event_label, scene_type, quality_notes,
                    normalized_device_ai, is_screenshot_ai, is_junk_ai,
                    raw_response_json, input_tokens, output_tokens, enriched_at,
                    suggestions_applied
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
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
                    enriched_at = excluded.enriched_at,
                    suggestions_applied = CASE WHEN ? THEN 0 ELSE ai_enrichment.suggestions_applied END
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
                    int(reset_suggestions_applied),
                ),
            )
            conn.execute("DELETE FROM ai_tags WHERE blake3_hash = ?", (result.blake3_hash,))
            clean_tags = sorted({t.strip().lower() for t in result.tags if t.strip()})
            if clean_tags:
                conn.executemany(
                    "INSERT OR IGNORE INTO ai_tags(blake3_hash, tag) VALUES (?, ?)",
                    [(result.blake3_hash, tag) for tag in clean_tags],
                )
            matching_fids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM files WHERE blake3_hash = ?", (result.blake3_hash,)
                ).fetchall()
            ]
            self._sync_fts_for_file_ids(conn, matching_fids)

    def get_ai_tags(self, blake3_hash: str) -> list[str]:
        """Return normalized keywords stored in ``ai_tags`` for a content hash."""
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT tag FROM ai_tags WHERE blake3_hash = ? ORDER BY tag ASC",
                (blake3_hash,),
            ).fetchall()
            return [str(r["tag"]) for r in rows]

    def count_ai_enrichments(self) -> int:
        """Return total stored successful AI enrichment rows."""
        with self.read_connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM ai_enrichment").fetchone()
            return int(row["cnt"] or 0)

    def list_ai_enrichments(self, limit: int = 250, offset: int = 0) -> list[dict[str, Any]]:
        """List a paginated slice of AI enrichment entries joined with primary source filename."""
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
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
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

    def get_ai_enrichment_counts(self) -> dict[str, int]:
        """Single-pass covering-index SQL aggregate for successful AI counts (excludes errors)."""
        with self.read_connection() as conn:
            agg = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN ai.blake3_hash IS NOT NULL THEN 1 ELSE 0 END), 0) AS total_enriched,
                    COALESCE(SUM(CASE WHEN ai.blake3_hash IS NOT NULL AND COALESCE(m.is_screenshot, 0) = 0 AND f.category = 'photo' THEN 1 ELSE 0 END), 0) AS photos_enriched,
                    COALESCE(SUM(CASE WHEN ai.blake3_hash IS NOT NULL AND COALESCE(m.is_screenshot, 0) = 0 AND f.category = 'video' THEN 1 ELSE 0 END), 0) AS videos_enriched,
                    COALESCE(SUM(CASE WHEN ai.blake3_hash IS NOT NULL AND COALESCE(m.is_screenshot, 0) = 0 AND f.category = 'raw' THEN 1 ELSE 0 END), 0) AS raw_enriched,
                    COALESCE(SUM(CASE WHEN ai.blake3_hash IS NOT NULL AND COALESCE(m.is_screenshot, 0) = 1 THEN 1 ELSE 0 END), 0) AS screenshots_enriched,
                    COALESCE(SUM(CASE WHEN ai.blake3_hash IS NULL THEN 1 ELSE 0 END), 0) AS remaining
                FROM files f
                LEFT JOIN media_metadata m ON m.file_id = f.id
                LEFT JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
                WHERE f.is_junk = 0
                  AND COALESCE(f.deleted_after_export, 0) = 0
                  AND f.category IN ('photo', 'video', 'raw')
                  AND NOT EXISTS (
                      SELECT 1 FROM dedup_members dm
                      JOIN dedup_groups dg ON dg.id = dm.group_id
                      WHERE dm.file_id = f.id AND dg.group_type = 'exact' AND dm.is_keeper = 0
                  )
                """
            ).fetchone()
            failed_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM ai_item_errors e
                WHERE NOT EXISTS (
                    SELECT 1 FROM ai_enrichment a WHERE a.blake3_hash = e.blake3_hash
                )
                """
            ).fetchone()
            return {
                "total_enriched": int(agg["total_enriched"] or 0),
                "photos_enriched": int(agg["photos_enriched"] or 0),
                "videos_enriched": int(agg["videos_enriched"] or 0),
                "raw_enriched": int(agg["raw_enriched"] or 0),
                "screenshots_enriched": int(agg["screenshots_enriched"] or 0),
                "remaining": int(agg["remaining"] or 0),
                "failed_count": int(failed_row["cnt"] or 0),
            }

    def get_ai_stats(self) -> dict[str, int]:
        """Return strictly successfully-enriched media-type counts (single-pass SQL)."""
        return self.get_ai_enrichment_counts()

    def get_pending_ai_suggestions_count(self) -> int:
        """Fast single-pass SQL count of unapplied AI row suggestions."""
        with self.read_connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN ai.is_screenshot_ai = 1 AND COALESCE(m.is_screenshot, 0) = 0 THEN 1 ELSE 0 END), 0)
                    + COALESCE(SUM(CASE WHEN ai.is_junk_ai = 1 AND f.is_junk = 0 AND COALESCE(m.is_screenshot, 0) = 0 AND COALESCE(ai.is_screenshot_ai, 0) != 1 THEN 1 ELSE 0 END), 0)
                    + COALESCE(SUM(CASE WHEN ai.normalized_device_ai != '' AND LOWER(COALESCE(m.normalized_device, 'unknown')) IN ('', 'unknown', 'unknowndevice', 'dm1q', 'dm2q', 'dm3q', 'e1q', 'e2q', 'e3q') AND LOWER(ai.normalized_device_ai) != LOWER(COALESCE(m.normalized_device, 'unknown')) THEN 1 ELSE 0 END), 0)
                    + COALESCE(SUM(CASE WHEN ai.event_label != '' AND ai.category NOT IN ('', 'other') THEN 1 ELSE 0 END), 0)
                    AS cnt
                FROM files f
                JOIN ai_enrichment ai ON ai.blake3_hash = f.blake3_hash
                LEFT JOIN media_metadata m ON m.file_id = f.id
                WHERE COALESCE(f.deleted_after_export, 0) = 0
                  AND COALESCE(ai.suggestions_applied, 0) = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM dedup_members dm
                      JOIN dedup_groups dg ON dg.id = dm.group_id
                      WHERE dm.file_id = f.id AND dg.group_type = 'exact' AND dm.is_keeper = 0
                  )
                """
            ).fetchone()
            return int(row["cnt"] or 0)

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
        dest_root: str = "",
    ) -> None:
        """Record an individual file outcome for an export run."""
        with self.transaction() as conn:
            eff_root = dest_root
            if not eff_root:
                r = conn.execute(
                    "SELECT destination_root FROM export_runs WHERE id = ?", (export_run_id,)
                ).fetchone()
                eff_root = str(r["destination_root"]) if r else ""
            conn.execute(
                """
                INSERT INTO export_items(
                    export_run_id, file_id, source_path, destination_path,
                    collision_action, status, source_hash, dest_hash,
                    verified_copy_hash_match, post_xmp_hash, sidecar_path,
                    xmp_written, timestamps_applied, error_message, processed_at,
                    dest_root
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    eff_root,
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
            conn.execute("DELETE FROM media_raw_metadata;")
            conn.execute("DELETE FROM media_metadata;")
            conn.execute("DELETE FROM files;")
            if self._fts5_enabled:
                conn.execute("DELETE FROM media_search_fts;")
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
                "media_raw_metadata",
                "media_metadata",
                "files",
                "scan_errors",
                "scan_sessions",
                "ai_item_errors",
                "ai_tags",
                "ai_enrichment",
                "rearrange_logs",
                "device_aliases",
                "source_folders",
                "app_settings",
            ):
                conn.execute(f"DELETE FROM {tbl};")
            if self._fts5_enabled:
                conn.execute("DELETE FROM media_search_fts;")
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
                    SUM(CASE WHEN is_junk = 0 AND COALESCE(deleted_after_export, 0) = 0 THEN 1 ELSE 0 END) AS media_count,
                    SUM(CASE WHEN is_junk = 1 AND COALESCE(deleted_after_export, 0) = 0 THEN 1 ELSE 0 END) AS junk_count,
                    SUM(CASE WHEN COALESCE(deleted_after_export, 0) = 1 THEN 1 ELSE 0 END) AS recycled_count,
                    SUM(CASE WHEN is_junk = 0 AND COALESCE(deleted_after_export, 0) = 0 AND category = 'photo' THEN 1 ELSE 0 END) AS photo_count,
                    SUM(CASE WHEN is_junk = 0 AND COALESCE(deleted_after_export, 0) = 0 AND category = 'video' THEN 1 ELSE 0 END) AS video_count,
                    SUM(CASE WHEN is_junk = 0 AND COALESCE(deleted_after_export, 0) = 0 AND category = 'raw' THEN 1 ELSE 0 END) AS raw_count,
                    SUM(CASE WHEN is_junk = 0 AND COALESCE(deleted_after_export, 0) = 0 THEN file_size ELSE 0 END) AS total_bytes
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
                "recycled_count": int(totals["recycled_count"] or 0),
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
        device_platform=str(row["device_platform"] or "") if "device_platform" in row.keys() else "",  # noqa: SIM118
        capture_app=str(row["capture_app"] or "") if "capture_app" in row.keys() else "",  # noqa: SIM118
        source_missing=bool(row["source_missing"]) if "source_missing" in row.keys() else False,  # noqa: SIM118
        is_downloaded_video=bool(row["is_downloaded_video"]) if "is_downloaded_video" in row.keys() else False,  # noqa: SIM118
        is_social_media=bool(row["is_social_media"]) if "is_social_media" in row.keys() else False,  # noqa: SIM118
    )


def row_to_metadata_record(row: sqlite3.Row) -> MetadataRecord:
    """Convert a SQLite ``media_metadata`` row (plus optional cold zlib blob) into ``MetadataRecord``."""
    raw_exif: dict[str, Any] = {}
    raw_ffprobe: dict[str, Any] = {}
    if "raw_json_zlib" in row.keys() and row["raw_json_zlib"]:  # noqa: SIM118
        raw_exif, raw_ffprobe, _ = _decompress_raw_json(row["raw_json_zlib"])
    else:
        raw_exif = json.loads(row["raw_exif_json"] or "{}")
        raw_ffprobe = json.loads(row["raw_ffprobe_json"] or "{}")
    return MetadataRecord(
        capture_date=row["capture_date"],
        date_source=str(row["date_source"] or "none"),
        date_confidence=str(row["date_confidence"] or "none"),
        camera_make=row["camera_make"],
        camera_model=row["camera_model"],
        normalized_device=row["normalized_device"],
        device_source=str(row["device_source"] or "none"),
        device_platform=str(row["device_platform"] or "Other") if "device_platform" in row.keys() else _infer_basic_platform(row["normalized_device"]),  # noqa: SIM118
        capture_app=str(row["capture_app"] or "") if "capture_app" in row.keys() else "",  # noqa: SIM118
        is_downloaded_video=bool(row["is_downloaded_video"]) if "is_downloaded_video" in row.keys() else False,  # noqa: SIM118
        is_social_media=bool(row["is_social_media"]) if "is_social_media" in row.keys() else False,  # noqa: SIM118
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
        raw_exif=raw_exif,
        raw_ffprobe=raw_ffprobe,
        extractor_used=str(row["extractor_used"] or "none"),
    )
