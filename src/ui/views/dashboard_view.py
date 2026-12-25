"""Dashboard overview view showing tool health, KPIs, quick actions, and recent sessions."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import (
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


class DashboardView(QWidget):
    """Home overview with tool readiness badges, catalog KPIs, and activity log."""

    def __init__(
        self,
        db: DatabaseManager,
        plugin: MediaDomainPlugin,
        secrets: SecretStore,
        on_navigate: Callable[[int], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._plugin = plugin
        self._secrets = secrets
        self._on_navigate = on_navigate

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

        refresh_btn = QPushButton("Refresh")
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
        self._card_media = StatCard("Cataloged Media", "0", "Photos, videos & RAW")
        self._card_size = StatCard("Total Size", "0 B", "Non-junk media")
        self._card_dups = StatCard("Exact Duplicates", "0 groups", "0 B reclaimable")
        self._card_near = StatCard("Near-Duplicates", "0 clusters", "pHash similarity")
        self._card_shots = StatCard("Screenshots", "0", "Multi-signal classifier")
        self._card_ai = StatCard("AI Enriched", "0 items", "0 tokens used")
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
        btn_scan.clicked.connect(lambda: self._on_navigate(1))
        btn_dedup = QPushButton("2. Review Duplicates")
        btn_dedup.clicked.connect(lambda: self._on_navigate(3))
        btn_ai = QPushButton("3. Optional AI Enrich")
        btn_ai.clicked.connect(lambda: self._on_navigate(4))
        btn_export = QPushButton("4. Preview & Export")
        btn_export.clicked.connect(lambda: self._on_navigate(5))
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
        tools = self._plugin.get_tool_status()
        self._set_badge(self._exif_badge, "ExifTool", bool(tools["exiftool"]), missing_warn=True, missing_text="Fallback (Pillow)")
        self._set_badge(self._ffp_badge, "ffprobe", bool(tools["ffprobe"]), missing_warn=True, missing_text="Not Found")
        self._set_badge(self._ffm_badge, "ffmpeg", bool(tools["ffmpeg"]), missing_warn=False, missing_text="Optional")
        key, src = self._secrets.get_gemini_api_key()
        if key:
            self._ai_badge.setText(f"Gemini AI: Ready ({src})")
            self._ai_badge.setObjectName("badgeOk")
        else:
            self._ai_badge.setText("Gemini AI: Not Configured")
            self._ai_badge.setObjectName("badgeWarn")
        self._ai_badge.style().polish(self._ai_badge)

        stats = self._db.get_dashboard_stats()
        self._card_media.update_metric(
            f"{stats['media_count']:,}",
            f"{stats['photo_count']:,} photos · {stats['video_count']:,} videos · {stats['raw_count']:,} RAW · {stats['junk_count']:,} junk",
        )
        self._card_size.update_metric(
            format_bytes(stats["total_bytes"]),
            f"{stats['sources_count']} active source folder(s)",
        )
        self._card_dups.update_metric(
            f"{stats['exact_groups']:,} groups",
            f"{format_bytes(stats['exact_reclaimable'])} reclaimable on export",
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
            f"{stats['ai_count']:,} items",
            f"{stats['ai_tokens']:,} total tokens logged (DB-only)",
        )
        self._sessions_model.set_rows(self._db.list_scan_sessions(12))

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
