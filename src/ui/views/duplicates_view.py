"""Paginated exact/near duplicate review view with multi-locked Recycle Bin cleanup."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QThreadPool, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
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
from src.core.trash import RecycleSummary, verify_and_recycle_duplicates
from src.plugins.media.phash import run_phash_clustering
from src.ui.models import format_bytes
from src.ui.widgets.common import JobControlBar
from src.ui.workers import AsyncQueryLoader

DEFAULT_GROUPS_PAGE_SIZE = 200


class RecycleConfirmDialog(QDialog):
    """Explicit confirmation dialog enforcing Lock 1 & Lock 5 before Recycle Bin cleanup."""

    def __init__(self, candidates: list[dict[str, Any]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Confirm Safe Duplicate Cleanup (Recycle Bin)")
        self.resize(560, 300)

        total_bytes = sum(int(c.get("file_size") or 0) for c in candidates)
        roots = sorted({str(c.get("destination_root") or "") for c in candidates if c.get("destination_root")})
        roots_text = "\n".join(f"  • {r}" for r in roots) if roots else "  • (Verified export destination)"

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        summary = QLabel(
            f"Ready to move <b>{len(candidates):,}</b> verified exact duplicate copy(ies) "
            f"(<b>{format_bytes(total_bytes)}</b>) to the <b>Windows Recycle Bin</b>.<br><br>"
            "All 5 safety locks are enforced per file:<br>"
            "• Only non-keeper exact duplicates (keepers & unique copies stay untouched)<br>"
            "• Each file is checked live against your exported copy right before recycling<br>"
            "• Missing/unplugged destination drives immediately block recycling<br>"
            "• Strictly Windows Recycle Bin — never permanent delete"
        )
        summary.setWordWrap(True)
        layout.addWidget(summary)

        roots_lbl = QLabel(f"Verified destination root(s):\n{roots_text}")
        roots_lbl.setObjectName("pageSubtitle")
        roots_lbl.setWordWrap(True)
        layout.addWidget(roots_lbl)

        self._verify_hash_chk = QCheckBox(
            "Verify exported copy hash right before recycling (recommended; fast partial check for huge videos)"
        )
        self._verify_hash_chk.setChecked(True)
        self._verify_hash_chk.setToolTip(
            "Re-checks BLAKE3 hash (<= 50 MiB) or partial hash (> 50 MiB) on the live exported copy before recycling."
        )
        layout.addWidget(self._verify_hash_chk)

        self._confirm_chk = QCheckBox(
            "I understand these verified duplicate copies will be moved to the Windows Recycle Bin"
        )
        self._confirm_chk.setToolTip("Required safety confirmation before moving any duplicate copy to the Recycle Bin.")
        layout.addWidget(self._confirm_chk)

        buttons = QDialogButtonBox()
        self._ok_btn = QPushButton("Move to Recycle Bin")
        self._ok_btn.setObjectName("dangerBtn")
        self._ok_btn.setEnabled(False)
        self._ok_btn.setToolTip("Moves only verified non-keeper duplicate copies to the Windows Recycle Bin.")
        self._confirm_chk.toggled.connect(self._ok_btn.setEnabled)
        buttons.addButton(self._ok_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def options(self) -> tuple[bool, bool]:
        """Return ``(confirmed, verify_hash)``."""
        return self._confirm_chk.isChecked(), self._verify_hash_chk.isChecked()


class DuplicatesView(QWidget):
    """Paginated duplicate clusters view with keeper overrides & safe post-export cleanup."""

    def __init__(
        self,
        db: DatabaseManager,
        config: AppConfig,
        start_job: Callable[..., None],
        pause_job: Callable[[], None],
        cancel_job: Callable[[], None],
        on_data_changed: Callable[[], None],
        *,
        query_pool: QThreadPool | None = None,
        page_size: int = DEFAULT_GROUPS_PAGE_SIZE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._start_job = start_job
        self._on_data_changed = on_data_changed
        self._query_pool = query_pool or QThreadPool(self)
        self._page_size = max(10, page_size)
        self._busy = False
        self._page_index: dict[str, int] = {"exact": 0, "near": 0, "ai_similar": 0}
        self._total_groups: dict[str, int] = {"exact": 0, "near": 0, "ai_similar": 0}
        self._groups_cache: dict[str, list[dict[str, Any]]] = {"exact": [], "near": [], "ai_similar": []}
        self._eligible_count = 0
        self._eligible_bytes = 0
        self._refresh_req_id = 0
        self._active_loaders: set[AsyncQueryLoader] = set()

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(lambda: self._reset_page_and_refresh("exact"))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(10)

        title = QLabel("Duplicates & Near-Duplicates")
        title.setObjectName("pageTitle")
        sub = QLabel(
            "Review exact BLAKE3 matches and visual pHash clusters. Scanning and exporting are read-only; "
            "optional Recycle Bin cleanup is strictly locked to verified exported non-keeper duplicates."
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
        self._refresh_lbl = QLabel("")
        self._refresh_lbl.setObjectName("pageSubtitle")
        ctrl.addWidget(self._refresh_lbl)
        layout.addLayout(ctrl)

        self.job_bar = JobControlBar()
        self.job_bar.pause_clicked.connect(pause_job)
        self.job_bar.cancel_clicked.connect(cancel_job)
        layout.addWidget(self.job_bar)

        self._tabs = QTabWidget()
        self._build_exact_tab()
        self._near_widgets = self._build_tab("near")
        self._ai_sim_widgets = self._build_tab("ai_similar")
        self._tabs.addTab(self._exact_container, "Exact Duplicates")
        self._tabs.addTab(self._near_container, "Similar Photos")
        self._tabs.addTab(self._ai_sim_container, "AI-Suggested Similar (Review Only)")
        layout.addWidget(self._tabs, 1)

        self.refresh()

    def _build_exact_tab(self) -> None:
        container = QWidget()
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(10, 10, 10, 10)
        vbox.setSpacing(8)

        # Filter + safe cleanup bar
        top_bar = QHBoxLayout()
        self._exact_search = QLineEdit()
        self._exact_search.setPlaceholderText("Search filename or path inside duplicate groups...")
        self._exact_search.setToolTip("Filter exact duplicate groups by filename or source path.")
        self._exact_search.textChanged.connect(lambda _t: self._search_timer.start())
        top_bar.addWidget(self._exact_search, 2)

        self._export_status_combo = QComboBox()
        self._export_status_combo.addItem("All Exact Groups", "all")
        self._export_status_combo.addItem("Verified Exported (Safe to Clean)", "verified_exported")
        self._export_status_combo.addItem("Not Exported Yet", "not_exported")
        self._export_status_combo.addItem("Recycled", "recycled")
        self._export_status_combo.setToolTip("Filter exact duplicate groups by verified export status.")
        self._export_status_combo.currentIndexChanged.connect(lambda _i: self._reset_page_and_refresh("exact"))
        top_bar.addWidget(self._export_status_combo)

        self._recycle_sel_btn = QPushButton("Move Selected Verified Duplicates to Recycle Bin")
        self._recycle_sel_btn.setObjectName("dangerBtn")
        self._recycle_sel_btn.setToolTip(
            "Moves ONLY selected non-keeper exact duplicate copies that have a live verified export on disk to the Windows Recycle Bin."
        )
        self._recycle_sel_btn.clicked.connect(self._clean_selected_verified)
        top_bar.addWidget(self._recycle_sel_btn)

        self._recycle_all_btn = QPushButton("Clean All Verified Exported Duplicates...")
        self._recycle_all_btn.setObjectName("dangerBtn")
        self._recycle_all_btn.setToolTip(
            "Moves ALL verified exported non-keeper exact duplicate copies to the Windows Recycle Bin after live disk proof and confirmation."
        )
        self._recycle_all_btn.clicked.connect(self._clean_all_verified)
        top_bar.addWidget(self._recycle_all_btn)
        vbox.addLayout(top_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        glist = QListWidget()
        glist.setObjectName("panelList")
        glist.currentRowChanged.connect(lambda idx: self._show_group("exact", idx))

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        table = QTableWidget(0, 7)
        table.setHorizontalHeaderLabels(
            ["Role", "Export Status", "File Name", "Size", "Resolution", "Dist", "Source Path"]
        )
        table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().setVisible(False)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        table.setAlternatingRowColors(True)

        keeper_btn = QPushButton("Set Selected File as Keeper")
        keeper_btn.setToolTip("Keep this copy during export while marking other copies in the group as duplicates.")
        keeper_btn.clicked.connect(lambda: self._override_keeper("exact"))
        rv.addWidget(table, 1)
        rv.addWidget(keeper_btn, alignment=Qt.AlignmentFlag.AlignRight)

        splitter.addWidget(glist)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        vbox.addWidget(splitter, 1)

        # Pagination footer
        pager = QHBoxLayout()
        prev_btn = QPushButton("← Previous")
        prev_btn.setToolTip("Show the previous page of duplicate groups.")
        prev_btn.clicked.connect(lambda: self._step_page("exact", -1))
        page_lbl = QLabel("Page 1 / 1")
        page_lbl.setObjectName("pageSubtitle")
        next_btn = QPushButton("Next →")
        next_btn.setToolTip("Show the next page of duplicate groups.")
        next_btn.clicked.connect(lambda: self._step_page("exact", 1))
        pager.addWidget(prev_btn)
        pager.addWidget(page_lbl)
        pager.addWidget(next_btn)
        pager.addStretch(1)
        vbox.addLayout(pager)

        self._exact_container = container
        self._exact_list = glist
        self._exact_table = table
        self._exact_keeper_btn = keeper_btn
        self._exact_prev_btn = prev_btn
        self._exact_next_btn = next_btn
        self._exact_page_lbl = page_lbl

    def _build_tab(self, kind: str) -> tuple[QListWidget, QTableWidget, QPushButton, QPushButton, QPushButton, QLabel]:
        container = QWidget()
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(10, 10, 10, 10)
        vbox.setSpacing(8)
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

        pager = QHBoxLayout()
        prev_btn = QPushButton("← Previous")
        prev_btn.setToolTip("Show the previous page of duplicate groups.")
        prev_btn.clicked.connect(lambda _c=False, k=kind: self._step_page(k, -1))
        page_lbl = QLabel("Page 1 / 1")
        page_lbl.setObjectName("pageSubtitle")
        next_btn = QPushButton("Next →")
        next_btn.setToolTip("Show the next page of duplicate groups.")
        next_btn.clicked.connect(lambda _c=False, k=kind: self._step_page(k, 1))
        pager.addWidget(prev_btn)
        pager.addWidget(page_lbl)
        pager.addWidget(next_btn)
        pager.addStretch(1)
        vbox.addLayout(pager)

        if kind == "near":
            self._near_container = container
            self._near_list, self._near_table, self._near_keeper_btn = glist, table, keeper_btn
            self._near_prev_btn, self._near_next_btn, self._near_page_lbl = prev_btn, next_btn, page_lbl
        else:
            self._ai_sim_container = container
            self._ai_sim_list, self._ai_sim_table, self._ai_sim_keeper_btn = glist, table, keeper_btn
            self._ai_sim_prev_btn, self._ai_sim_next_btn, self._ai_sim_page_lbl = prev_btn, next_btn, page_lbl
        return glist, table, keeper_btn, prev_btn, next_btn, page_lbl

    def _reset_page_and_refresh(self, kind: str) -> None:
        self._page_index[kind] = 0
        self._refresh_kind(kind)

    def _step_page(self, kind: str, delta: int) -> None:
        total = self._total_groups[kind]
        max_page = max(0, (total - 1) // self._page_size)
        self._page_index[kind] = max(0, min(max_page, self._page_index[kind] + delta))
        self._refresh_kind(kind)

    def _kind_widgets(self, kind: str) -> tuple[QListWidget, QTableWidget, QPushButton, QPushButton, QLabel]:
        if kind == "exact":
            return self._exact_list, self._exact_table, self._exact_prev_btn, self._exact_next_btn, self._exact_page_lbl
        if kind == "near":
            return self._near_list, self._near_table, self._near_prev_btn, self._near_next_btn, self._near_page_lbl
        return self._ai_sim_list, self._ai_sim_table, self._ai_sim_prev_btn, self._ai_sim_next_btn, self._ai_sim_page_lbl

    def _update_cleanup_buttons(self) -> None:
        has_eligible = self._eligible_count > 0 and not self._busy
        self._recycle_sel_btn.setEnabled(has_eligible)
        self._recycle_all_btn.setEnabled(has_eligible)
        if self._eligible_count > 0:
            tip = (
                f"{self._eligible_count:,} verified exact duplicate copy(ies) "
                f"({format_bytes(self._eligible_bytes)}) are eligible to move to the Windows Recycle Bin."
            )
        else:
            tip = "Locked: Run a verified export first before duplicate cleanup is enabled."
        self._recycle_sel_btn.setToolTip(tip)
        self._recycle_all_btn.setToolTip(tip)

    def _apply_kind_data(
        self,
        kind: str,
        total: int,
        page_index: int,
        total_pages: int,
        groups: list[dict[str, Any]],
    ) -> None:
        glist, table, prev_btn, next_btn, page_lbl = self._kind_widgets(kind)
        self._total_groups[kind] = total
        self._page_index[kind] = page_index
        self._groups_cache[kind] = groups

        glist.blockSignals(True)
        glist.clear()
        for g in groups:
            badge = ""
            if kind == "exact":
                gst = g.get("group_export_status", "not_exported")
                if gst == "verified_exported":
                    badge = " [✓]"
                elif gst == "recycled":
                    badge = " [Recycled]"
            label = (
                f"{g['member_count']} files · "
                f"{format_bytes(int(g['reclaimable_bytes']))} saveable{badge}  [{str(g['group_key'])[:10]}]"
            )
            glist.addItem(QListWidgetItem(label))
        glist.blockSignals(False)

        page_lbl.setText(f"Page {page_index + 1} / {total_pages} ({total:,} groups)")
        prev_btn.setEnabled(page_index > 0)
        next_btn.setEnabled(page_index + 1 < total_pages)

        table.setRowCount(0)
        if groups:
            glist.setCurrentRow(0)
            self._show_group(kind, 0)

    def _refresh_kind(self, kind: str) -> None:
        self.refresh(kinds=(kind,))

    def refresh(self, *, kinds: tuple[str, ...] = ("exact", "near", "ai_similar")) -> None:
        self._refresh_req_id += 1
        req_id = self._refresh_req_id
        self._refresh_lbl.setText("Refreshing...")

        exp_filter = str(self._export_status_combo.currentData() or "all")
        search_txt = self._exact_search.text()
        page_size = self._page_size
        pages_snap = dict(self._page_index)

        def _fetch() -> dict[str, object]:
            results: dict[str, dict[str, object]] = {}
            for k in kinds:
                ef = exp_filter if k == "exact" else "all"
                st = search_txt if k == "exact" else ""
                total = self._db.count_dedup_groups(k, filter_export_status=ef, search=st)
                total_pages = max(1, (total + page_size - 1) // page_size)
                clamped = min(pages_snap[k], total_pages - 1)
                groups = self._db.list_dedup_groups_page(
                    k,
                    filter_export_status=ef,
                    search=st,
                    limit=page_size,
                    offset=clamped * page_size,
                )
                results[k] = {
                    "total": total,
                    "page_index": clamped,
                    "total_pages": total_pages,
                    "groups": groups,
                }
            eligible = self._db.list_eligible_verified_duplicates()
            return {
                "kinds": results,
                "eligible_count": len(eligible),
                "eligible_bytes": sum(int(e.get("file_size") or 0) for e in eligible),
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
        self._refresh_lbl.setText("")
        results = payload["kinds"]
        for k, data in results.items():
            self._apply_kind_data(
                k,
                int(data["total"]),
                int(data["page_index"]),
                int(data["total_pages"]),
                data["groups"],
            )
        self._eligible_count = int(payload["eligible_count"])
        self._eligible_bytes = int(payload["eligible_bytes"])
        self._update_cleanup_buttons()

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
            if kind == "exact":
                est = str(m.get("export_status") or "not_exported")
                vdest = str(m.get("verified_dest_path") or "")
                if est == "verified_exported":
                    status_item = QTableWidgetItem("Verified Exported ✓")
                    status_item.setForeground(QColor("#059669"))
                    status_item.setToolTip(f"Verified exported copy: {vdest}")
                elif est == "recycled":
                    status_item = QTableWidgetItem("Recycled")
                    status_item.setForeground(QColor("#64748B"))
                    status_item.setToolTip(f"Moved to Recycle Bin (verified dest: {vdest})")
                else:
                    status_item = QTableWidgetItem("Not Exported Yet")
                    status_item.setForeground(QColor("#D97706"))
                    status_item.setToolTip("Deletion strictly locked until a verified export exists.")
                table.setItem(r, 0, role_item)
                table.setItem(r, 1, status_item)
                table.setItem(r, 2, QTableWidgetItem(str(m["file_name"])))
                table.setItem(r, 3, QTableWidgetItem(format_bytes(int(m["file_size"]))))
                table.setItem(r, 4, QTableWidgetItem(res))
                table.setItem(r, 5, QTableWidgetItem(str(m["distance"])))
                table.setItem(r, 6, QTableWidgetItem(str(m["abs_path"])))
            else:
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

    def _clean_selected_verified(self) -> None:
        selected_rows = sorted({i.row() for i in self._exact_table.selectedItems()})
        if not selected_rows:
            QMessageBox.information(
                self,
                "No Rows Selected",
                "Select one or more verified duplicate rows in the table first.",
            )
            return
        file_ids: list[int] = []
        for r in selected_rows:
            item = self._exact_table.item(r, 0)
            if item is None:
                continue
            payload = item.data(Qt.ItemDataRole.UserRole)
            if payload:
                file_ids.append(int(payload[1]))
        candidates = self._db.list_eligible_verified_duplicates(file_ids=file_ids)
        if not candidates:
            QMessageBox.warning(
                self,
                "Deletion Locked",
                "None of the selected rows are eligible verified non-keeper exact duplicates.\n\n"
                "Keepers, unique files, and unexported duplicates are strictly protected.",
            )
            return
        self._prompt_and_recycle(candidates)

    def _clean_all_verified(self) -> None:
        candidates = self._db.list_eligible_verified_duplicates()
        if not candidates:
            QMessageBox.information(
                self,
                "Nothing Eligible",
                "No verified exported non-keeper exact duplicate copies are available to clean.",
            )
            return
        self._prompt_and_recycle(candidates)

    def _prompt_and_recycle(self, candidates: list[dict[str, Any]]) -> None:
        dlg = RecycleConfirmDialog(candidates, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        confirmed, verify_hash = dlg.options()
        if not confirmed:
            return

        def task(_pause, cancel, progress):
            return verify_and_recycle_duplicates(
                self._db,
                candidates,
                confirm_accepted=True,
                verify_hash=verify_hash,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job("Safe Duplicate Cleanup", task, self.job_bar, self._after_cleanup)

    def _after_cleanup(self, res: object) -> None:
        self.refresh()
        self._on_data_changed()
        if isinstance(res, RecycleSummary):
            detail = ""
            if res.blocked_reasons:
                sample = "\n".join(f"• {r}" for r in res.blocked_reasons[:5])
                detail = f"\n\nBlocked / skipped details:\n{sample}"
            QMessageBox.information(
                self,
                "Safe Cleanup Complete",
                f"Moved to Recycle Bin: {res.recycled_count:,} file(s) ({format_bytes(res.reclaimed_bytes)})\n"
                f"Blocked / skipped: {res.skipped_count:,}\n"
                f"Errors: {res.error_count:,}{detail}",
            )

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
        self._busy = busy
        self._exact_btn.setEnabled(not busy)
        self._near_btn.setEnabled(not busy)
        if busy:
            self._recycle_sel_btn.setEnabled(False)
            self._recycle_all_btn.setEnabled(False)
        else:
            self._update_cleanup_buttons()
