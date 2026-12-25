"""Exact BLAKE3 duplicate groups & perceptual near-duplicate cluster review view."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, save_config
from src.core.database import DatabaseManager
from src.core.hasher import TwoStageHasher
from src.plugins.media.phash import run_phash_clustering
from src.ui.models import format_bytes
from src.ui.widgets.common import JobControlBar


class DuplicatesView(QWidget):
    """Review exact and near-duplicate clusters and override keeper selections."""

    def __init__(
        self,
        db: DatabaseManager,
        config: AppConfig,
        start_job: Callable[..., None],
        pause_job: Callable[[], None],
        cancel_job: Callable[[], None],
        on_data_changed: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._start_job = start_job
        self._on_data_changed = on_data_changed
        self._groups_cache: dict[str, list[dict[str, Any]]] = {"exact": [], "near": [], "ai_similar": []}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QLabel("Duplicates & Near-Duplicates")
        title.setObjectName("pageTitle")
        sub = QLabel(
            "Review exact BLAKE3 matches and visual pHash clusters. Marking a keeper only controls which copy is exported — originals are NEVER deleted."
        )
        sub.setObjectName("pageSubtitle")
        sub.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(sub)

        # Controls bar
        ctrl = QHBoxLayout()
        self._exact_btn = QPushButton("Find Exact Duplicates")
        self._exact_btn.setObjectName("primaryBtn")
        self._exact_btn.setToolTip(
            "Find byte-for-byte identical files across all folders. Uses fast BLAKE3 hashing; originals are never deleted."
        )
        self._exact_btn.clicked.connect(self._run_exact)
        ctrl.addWidget(self._exact_btn)

        ctrl.addSpacing(12)
        sim_lbl = QLabel("Visual similarity strictness:")
        sim_lbl.setToolTip("Lower values require closer visual matches; higher values catch heavier edits (pHash Hamming distance).")
        ctrl.addWidget(sim_lbl)
        self._thresh_spin = QSpinBox()
        self._thresh_spin.setRange(0, 20)
        self._thresh_spin.setValue(self._config.phash_threshold)
        self._thresh_spin.setToolTip("Maximum pHash Hamming distance (default: 6). Lower = stricter matching.")
        ctrl.addWidget(self._thresh_spin)

        self._near_btn = QPushButton("Find Similar Photos")
        self._near_btn.setToolTip("Group resized or re-compressed photos that look visually similar (uses pHash/dHash).")
        self._near_btn.clicked.connect(self._run_near)
        ctrl.addWidget(self._near_btn)
        ctrl.addStretch(1)
        layout.addLayout(ctrl)

        self.job_bar = JobControlBar()
        self.job_bar.pause_clicked.connect(pause_job)
        self.job_bar.cancel_clicked.connect(cancel_job)
        layout.addWidget(self.job_bar)

        self._tabs = QTabWidget()
        self._exact_list, self._exact_table, self._exact_keeper_btn = self._build_tab("exact")
        self._near_list, self._near_table, self._near_keeper_btn = self._build_tab("near")
        self._ai_sim_list, self._ai_sim_table, self._ai_sim_keeper_btn = self._build_tab("ai_similar")
        self._tabs.addTab(self._exact_container, "Exact Duplicates")
        self._tabs.addTab(self._near_container, "Similar Photos")
        self._tabs.addTab(self._ai_sim_container, "AI-Suggested Similar (Review Only)")
        layout.addWidget(self._tabs, 1)

        self.refresh()

    def _build_tab(
        self, kind: str
    ) -> tuple[QListWidget, QTableWidget, QPushButton]:
        container = QWidget()
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(10, 10, 10, 10)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        glist = QListWidget()
        glist.setObjectName("panelList")
        glist.currentRowChanged.connect(lambda idx, k=kind: self._show_group(k, idx))

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        table = QTableWidget(0, 6)
        table.setHorizontalHeaderLabels(["Role", "File Name", "Size", "Resolution", "Dist", "Source Path"])
        table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().setVisible(False)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setAlternatingRowColors(True)

        keeper_btn = QPushButton("Set Selected File as Keeper")
        keeper_btn.setToolTip("Keep this copy during export while marking other copies in the group as duplicates.")
        keeper_btn.clicked.connect(lambda _checked=False, k=kind: self._override_keeper(k))
        rv.addWidget(table, 1)
        rv.addWidget(keeper_btn, alignment=Qt.AlignmentFlag.AlignRight)

        splitter.addWidget(glist)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        vbox.addWidget(splitter, 1)

        if kind == "exact":
            self._exact_container = container
        elif kind == "near":
            self._near_container = container
        else:
            self._ai_sim_container = container
        return glist, table, keeper_btn

    def refresh(self) -> None:
        for kind, glist, table in (
            ("exact", self._exact_list, self._exact_table),
            ("near", self._near_list, self._near_table),
            ("ai_similar", self._ai_sim_list, self._ai_sim_table),
        ):
            groups = self._db.list_dedup_groups(kind)
            self._groups_cache[kind] = groups
            glist.clear()
            for g in groups:
                label = (
                    f"{g['member_count']} files · "
                    f"{format_bytes(int(g['reclaimable_bytes']))} saveable  [{str(g['group_key'])[:12]}]"
                )
                glist.addItem(QListWidgetItem(label))
            table.setRowCount(0)
            if groups:
                glist.setCurrentRow(0)

    def _show_group(self, kind: str, idx: int) -> None:
        groups = self._groups_cache[kind]
        table = (
            self._exact_table
            if kind == "exact"
            else (self._near_table if kind == "near" else self._ai_sim_table)
        )
        if not (0 <= idx < len(groups)):
            table.setRowCount(0)
            return
        members = groups[idx].get("members") or []
        table.setRowCount(len(members))
        for r, m in enumerate(members):
            role = "KEEPER" if m["is_keeper"] else "Duplicate"
            role_item = QTableWidgetItem(role)
            role_item.setData(Qt.ItemDataRole.UserRole, (int(groups[idx]["id"]), int(m["file_id"])))
            res = f"{m['width']}×{m['height']}" if m.get("width") and m.get("height") else "—"
            table.setItem(r, 0, role_item)
            table.setItem(r, 1, QTableWidgetItem(str(m["file_name"])))
            table.setItem(r, 2, QTableWidgetItem(format_bytes(int(m["file_size"]))))
            table.setItem(r, 3, QTableWidgetItem(res))
            table.setItem(r, 4, QTableWidgetItem(str(m["distance"])))
            table.setItem(r, 5, QTableWidgetItem(str(m["abs_path"])))

    def _override_keeper(self, kind: str) -> None:
        table = (
            self._exact_table
            if kind == "exact"
            else (self._near_table if kind == "near" else self._ai_sim_table)
        )
        row = table.currentRow()
        if row < 0:
            return
        payload = table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        if not payload:
            return
        gid, fid = payload
        self._db.set_dedup_keeper(gid, fid)
        self.refresh()
        self._on_data_changed()

    def _run_exact(self) -> None:
        def task(pause, cancel, progress):
            return TwoStageHasher(self._db).run(
                pause_controller=pause, cancel_event=cancel, progress_cb=progress
            )

        self._start_job("Exact Deduplication", task, self.job_bar, self._after_job)

    def _run_near(self) -> None:
        self._config.phash_threshold = self._thresh_spin.value()
        save_config(self._config)
        thresh = self._config.phash_threshold
        ffmpeg_override = self._config.ffmpeg_path

        def task(pause, cancel, progress):
            return run_phash_clustering(
                self._db,
                threshold=thresh,
                ffmpeg_override=ffmpeg_override,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job("Perceptual Hashing", task, self.job_bar, self._after_job)

    def _after_job(self, _res: object) -> None:
        self.refresh()
        self._on_data_changed()

    def set_busy(self, busy: bool) -> None:
        self._exact_btn.setEnabled(not busy)
        self._near_btn.setEnabled(not busy)
