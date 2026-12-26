"""Dashboard overview view showing tool health, KPIs, quick actions, and recent sessions."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from src.core.config import SecretStore
from src.core.database import DatabaseManager
from src.plugins.media.plugin import MediaDomainPlugin
from src.ui.models import DictTableModel, format_bytes
from src.ui.widgets.common import StatCard
from src.ui.workers import AsyncQueryLoader


class DashboardView(QWidget):
    """Home overview with tool readiness badges, catalog KPIs, and activity log."""

    def __init__(
        self,
        db: DatabaseManager,
        plugin: MediaDomainPlugin,
        secrets: SecretStore,
        on_navigate: Callable[[int], None],
        *,
        query_pool: QThreadPool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._plugin = plugin
        self._secrets = secrets
        self._on_navigate = on_navigate
        self._query_pool = query_pool or QThreadPool(self)
        self._refresh_req_id = 0
        self._active_loaders: set[AsyncQueryLoader] = set()
        self._last_applied_req_id = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)

        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title = QLabel("Dashboard")
        title.setObjectName("pageTitle")
        sub = QLabel("Overview of your local read-only media catalog, tools, and recent runs.")
        sub.setObjectName("pageSubtitle")
        title_box.addWidget(title)
        title_box.addWidget(sub)
        header.addLayout(title_box, 1)

        self._refresh_lbl = QLabel("")
        self._refresh_lbl.setObjectName("pageSubtitle")
        header.addWidget(self._refresh_lbl)

        refresh_btn = QPushButton("Refresh")
        refresh_btn.setToolTip("Reload catalog counts, engine status, and recent scan history.")
        refresh_btn.clicked.connect(self.refresh)
        header.addWidget(refresh_btn)
        layout.addLayout(header)

        # Tool health strip
        health_card = QFrame()
        health_card.setObjectName("card")
        hl = QHBoxLayout(health_card)
        hl.setContentsMargins(16, 12, 16, 12)
        hl.setSpacing(10)
        lbl = QLabel("Engine Health:")
        lbl.setObjectName("sectionTitle")
        hl.addWidget(lbl)
        self._exif_badge = QLabel("ExifTool: Checking")
        self._ffp_badge = QLabel("ffprobe: Checking")
        self._ffm_badge = QLabel("ffmpeg: Checking")
        self._ai_badge = QLabel("Gemini AI: Optional")
        for b in (self._exif_badge, self._ffp_badge, self._ffm_badge, self._ai_badge):
            hl.addWidget(b)
        hl.addStretch(1)
        layout.addWidget(health_card)

        # KPI Cards
        grid = QGridLayout()
        grid.setSpacing(12)
        self._card_media = StatCard("Unique Media", "0", "Photos, videos & RAW")
        self._card_media.setToolTip("Unique files that will be copied during export (duplicates collapsed).")
        self._card_size = StatCard("Unique Size (Export)", "0 B", "Total scanned: 0 B")
        self._card_size.setToolTip("Estimated disk space needed for export vs total bytes scanned across sources.")
        self._card_dups = StatCard("Exact Duplicates", "0 groups", "0 B reclaimable")
        self._card_dups.setToolTip("Identical files found across folders (uses BLAKE3 hash). Originals are never deleted.")
        self._card_near = StatCard("Near-Duplicates", "0 clusters", "Visual similarity")
        self._card_near.setToolTip("Visually similar photos such as resized or re-saved copies (uses pHash/dHash).")
        self._card_shots = StatCard("Screenshots", "0", "Automatic detection")
        self._card_shots.setToolTip("Items flagged as phone or PC screenshots using filename, folder, and image clues.")
        self._card_ai = StatCard("AI Enriched", "0 items", "0 remaining · 0 failed")
        self._card_ai.setToolTip("Unique items successfully labeled by Gemini using metadata only (no media uploaded).")
        grid.addWidget(self._card_media, 0, 0)
        grid.addWidget(self._card_size, 0, 1)
        grid.addWidget(self._card_dups, 0, 2)
        grid.addWidget(self._card_near, 1, 0)
        grid.addWidget(self._card_shots, 1, 1)
        grid.addWidget(self._card_ai, 1, 2)
        layout.addLayout(grid)

        # Quick workflow actions
        actions = QHBoxLayout()
        actions.setSpacing(10)
        btn_scan = QPushButton("1. Scan Sources")
        btn_scan.setObjectName("primaryBtn")
        btn_scan.setToolTip("Add source folders (read-only) and scan them for media, metadata, and duplicates.")
        btn_scan.clicked.connect(lambda: self._on_navigate(1))
        btn_dedup = QPushButton("2. Review Duplicates")
        btn_dedup.setToolTip("Inspect exact duplicates, similar photos, and AI-suggested burst groups.")
        btn_dedup.clicked.connect(lambda: self._on_navigate(4))
        btn_ai = QPushButton("3. Optional AI Enrich")
        btn_ai.setToolTip("Optionally generate smart captions, events, and tags from metadata only.")
        btn_ai.clicked.connect(lambda: self._on_navigate(5))
        btn_export = QPushButton("4. Preview && Export")
        btn_export.setToolTip("Preview organized folders and safely copy verified files to a destination.")
        btn_export.clicked.connect(lambda: self._on_navigate(6))
        for b in (btn_scan, btn_dedup, btn_ai, btn_export):
            actions.addWidget(b)
        actions.addStretch(1)
        layout.addLayout(actions)

        # Recent scan sessions table
        recent_lbl = QLabel("Recent Scan Sessions")
        recent_lbl.setObjectName("sectionTitle")
        layout.addWidget(recent_lbl)

        self._sessions_model = DictTableModel(
            [
                ("id", "#"),
                ("status", "Status"),
                ("started_at", "Started (UTC)"),
                ("scanned_files", "Seen"),
                ("junk_files", "Junk"),
                ("error_count", "Errors"),
            ]
        )
        self._sessions_table = QTableView()
        self._sessions_table.setModel(self._sessions_model)
        self._sessions_table.setAlternatingRowColors(True)
        self._sessions_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._sessions_table.verticalHeader().setVisible(False)
        layout.addWidget(self._sessions_table, 1)

        self.refresh()

    def refresh(self) -> None:
        self._refresh_req_id += 1
        req_id = self._refresh_req_id
        self._refresh_lbl.setText("Refreshing...")

        def _fetch() -> dict[str, object]:
            return {
                "tools": self._plugin.get_tool_status(),
                "key_info": self._secrets.get_gemini_api_key(),
                "stats": self._db.get_dashboard_stats(),
                "ai_stats": self._db.get_ai_enrichment_counts(),
                "sessions": self._db.list_scan_sessions(12),
            }

        loader = AsyncQueryLoader(req_id, _fetch)
        self._active_loaders.add(loader)
        loader.signals.loaded.connect(self._on_loaded, Qt.ConnectionType.QueuedConnection)
        loader.signals.failed.connect(self._on_load_failed, Qt.ConnectionType.QueuedConnection)
        loader.signals.finished.connect(self._on_loader_finished, Qt.ConnectionType.QueuedConnection)
        self._query_pool.start(loader)

    def _on_loader_finished(self, loader: object) -> None:
        self._active_loaders.discard(loader)  # type: ignore[arg-type]

    def wait_for_refresh(self, timeout_ms: int = 5000) -> bool:
        ok = self._query_pool.waitForDone(timeout_ms)
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        return ok

    def _on_load_failed(self, req_id: int, _err: str) -> None:
        if req_id == self._refresh_req_id:
            self._refresh_lbl.setText("")

    def _on_loaded(self, req_id: int, payload: object) -> None:
        if req_id != self._refresh_req_id or not isinstance(payload, dict):
            return
        self._last_applied_req_id = req_id
        self._refresh_lbl.setText("")
        tools = payload["tools"]
        key, src = payload["key_info"]
        stats = payload["stats"]
        ai_stats = payload["ai_stats"]
        sessions = payload["sessions"]

        self._set_badge(self._exif_badge, "ExifTool", bool(tools["exiftool"]), missing_warn=True, missing_text="Fallback (Pillow)")
        self._set_badge(self._ffp_badge, "ffprobe", bool(tools["ffprobe"]), missing_warn=True, missing_text="Not Found")
        self._set_badge(self._ffm_badge, "ffmpeg", bool(tools["ffmpeg"]), missing_warn=False, missing_text="Optional")
        if key:
            self._ai_badge.setText(f"Gemini AI: Ready ({src})")
            self._ai_badge.setObjectName("badgeOk")
        else:
            self._ai_badge.setText("Gemini AI: Not Configured")
            self._ai_badge.setObjectName("badgeWarn")
        self._ai_badge.style().polish(self._ai_badge)

        self._card_media.update_metric(
            f"{stats['unique_media_count']:,}",
            (
                f"{stats['media_count']:,} scanned occurrence(s) · "
                f"{stats['photo_count']:,} photos · {stats['video_count']:,} videos · "
                f"{stats['raw_count']:,} RAW · {stats['junk_count']:,} junk"
            ),
        )
        self._card_size.update_metric(
            format_bytes(stats["unique_bytes"]),
            (
                f"Total scanned: {format_bytes(stats['total_bytes'])} · "
                f"{stats['sources_count']} active source(s)"
            ),
        )
        self._card_dups.update_metric(
            f"{stats['exact_groups']:,} groups",
            f"{stats['dup_copy_count']:,} dup copies · {format_bytes(stats['exact_reclaimable'])} reclaimable",
        )
        self._card_near.update_metric(
            f"{stats['near_groups']:,} clusters",
            f"{stats['phash_count']:,} perceptual hashes computed",
        )
        self._card_shots.update_metric(
            f"{stats['screenshot_count']:,}",
            f"{stats['meta_count']:,} metadata records indexed",
        )
        self._card_ai.update_metric(
            f"{ai_stats['total_enriched']:,} enriched",
            (
                f"{ai_stats['photos_enriched']:,}P · {ai_stats['videos_enriched']:,}V · "
                f"{ai_stats['raw_enriched']:,} RAW · {ai_stats['screenshots_enriched']:,} Shots · "
                f"{ai_stats['remaining']:,} left · {ai_stats['failed_count']:,} err"
            ),
        )
        self._sessions_model.set_rows(sessions)

    @staticmethod
    def _set_badge(
        label: QLabel, name: str, ok: bool, *, missing_warn: bool, missing_text: str
    ) -> None:
        if ok:
            label.setText(f"{name}: OK")
            label.setObjectName("badgeOk")
        else:
            label.setText(f"{name}: {missing_text}")
            label.setObjectName("badgeWarn" if missing_warn else "badgeWarn")
        label.style().polish(label)
