"""Optional strictly metadata-only Gemini AI enrichment view with counts and Review & Apply dialog."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, SecretStore, save_config
from src.core.database import DatabaseManager
from src.core.exporter import SafeExporter
from src.core.plugin_base import DomainPlugin
from src.plugins.media.ai_enricher import (
    AiSuggestion,
    AiSuggestionsBundle,
    GeminiEnricher,
    apply_ai_suggestions,
    get_pending_ai_suggestions,
    verify_api_key,
)
from src.plugins.media.pipeline import run_metadata_extraction
from src.ui.models import DictTableModel
from src.ui.widgets.common import JobControlBar
from src.ui.widgets.recheck_dialog import RecheckCategoryDialog
from src.ui.workers import AsyncQueryLoader

DEFAULT_AI_PAGE_SIZE = 250


class AiSuggestionsDialog(QDialog):
    """Modal review dialog letting the user selectively apply AI cleanup/classification hints."""

    def __init__(self, bundle: AiSuggestionsBundle, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Review & Apply AI Suggestions")
        self.resize(860, 560)
        self._bundle = bundle
        self._rows: list[tuple[QTableWidgetItem, AiSuggestion]] = []

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        info = QLabel(
            "Review suggested updates before applying. Changes update only MediaVault's local catalog — "
            "your original files on disk are NEVER modified or deleted."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        # Category toggles
        cat_row = QHBoxLayout()
        self._chk_shots = QCheckBox(f"Screenshots ({len(bundle.screenshots)})")
        self._chk_shots.setChecked(bool(bundle.screenshots))
        self._chk_shots.setToolTip("Toggle all suggested screenshot classifications.")
        self._chk_shots.toggled.connect(lambda on: self._toggle_kind("screenshot", on))

        self._chk_junk = QCheckBox(f"Trash / Junk ({len(bundle.junk)})")
        self._chk_junk.setChecked(bool(bundle.junk))
        self._chk_junk.setToolTip("Toggle all suggested junk/cache exclusions (originals stay untouched).")
        self._chk_junk.toggled.connect(lambda on: self._toggle_kind("junk", on))

        self._chk_dev = QCheckBox(f"Improved Devices ({len(bundle.devices)})")
        self._chk_dev.setChecked(bool(bundle.devices))
        self._chk_dev.setToolTip("Toggle all suggested human-readable device name upgrades.")
        self._chk_dev.toggled.connect(lambda on: self._toggle_kind("device", on))

        self._chk_events = QCheckBox(f"Detected Events / Scenes ({len(bundle.events)})")
        self._chk_events.setChecked(bool(bundle.events))
        self._chk_events.setToolTip("Mark detected event and scene enrichment updates as reviewed.")
        self._chk_events.toggled.connect(lambda on: self._toggle_kind("event", on))

        self._chk_sim = QCheckBox(
            f"Flag {len(bundle.similar_groups)} Possible Duplicate / Burst Groups (review only)"
        )
        self._chk_sim.setChecked(bool(bundle.similar_groups))
        self._chk_sim.setToolTip(
            "Flags similar groups inside the Duplicates tab for manual review. Never auto-skips or deletes."
        )

        for c in (self._chk_shots, self._chk_junk, self._chk_dev, self._chk_events):
            cat_row.addWidget(c)
        cat_row.addStretch(1)
        layout.addLayout(cat_row)
        layout.addWidget(self._chk_sim)

        all_suggestions = bundle.actionable_rows
        self._table = QTableWidget(len(all_suggestions), 5)
        self._table.setHorizontalHeaderLabels(["Apply", "Type", "File", "Current Value", "AI Suggestion / Reason"])
        self._table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self._table.verticalHeader().setVisible(False)
        self._table.setAlternatingRowColors(True)

        for idx, s in enumerate(all_suggestions):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(Qt.CheckState.Checked)
            self._table.setItem(idx, 0, chk)
            self._table.setItem(idx, 1, QTableWidgetItem(s.kind.title()))
            self._table.setItem(idx, 2, QTableWidgetItem(s.file_name))
            self._table.setItem(idx, 3, QTableWidgetItem(s.current_value))
            sug_item = QTableWidgetItem(f"{s.suggested_value} — {s.reason}")
            sug_item.setToolTip(s.reason)
            self._table.setItem(idx, 4, sug_item)
            self._rows.append((chk, s))

        layout.addWidget(self._table, 1)

        buttons = QDialogButtonBox()
        apply_btn = QPushButton("Apply Selected Suggestions")
        apply_btn.setObjectName("primaryBtn")
        apply_btn.setToolTip("Update catalog classifications and recalculate planned export folders.")
        buttons.addButton(apply_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _toggle_kind(self, kind: str, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for chk, s in self._rows:
            if s.kind == kind:
                chk.setCheckState(state)

    def selected_suggestions(self) -> tuple[list[AiSuggestion], bool]:
        chosen = [s for chk, s in self._rows if chk.checkState() == Qt.CheckState.Checked]
        return chosen, self._chk_sim.isChecked()


class AiEnrichView(QWidget):
    """Configure and run strictly metadata-only Gemini enrichment (zero media uploads)."""

    def __init__(
        self,
        db: DatabaseManager,
        config: AppConfig,
        secrets: SecretStore,
        start_job: Callable[..., None],
        pause_job: Callable[[], None],
        cancel_job: Callable[[], None],
        on_data_changed: Callable[[], None],
        *,
        plugin: DomainPlugin | None = None,
        query_pool: QThreadPool | None = None,
        page_size: int = DEFAULT_AI_PAGE_SIZE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._secrets = secrets
        self._plugin = plugin
        self._query_pool = query_pool or QThreadPool(self)
        self._start_job = start_job
        self._on_data_changed = on_data_changed
        self._page_size = max(10, page_size)
        self._page_index = 0
        self._total_enriched_rows = 0
        self._refresh_req_id = 0
        self._last_applied_req_id = 0
        self._active_loaders: set[AsyncQueryLoader] = set()
        self._busy = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QLabel("AI Enrich (Optional)")
        title.setObjectName("pageTitle")
        sub = QLabel(
            "100% Privacy-Safe: Sends ONLY SQLite text metadata in fast batches — NO photos or videos ever leave your PC."
        )
        sub.setObjectName("pageSubtitle")
        sub.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(sub)

        # Compact breakdown summary bar (strictly excluding error rows from Enriched!)
        summary_card = QFrame()
        summary_card.setObjectName("card")
        sl = QHBoxLayout(summary_card)
        sl.setContentsMargins(14, 10, 14, 10)
        sl.setSpacing(14)
        self._enriched_summary_lbl = QLabel("Enriched: 0 total (0 Photos · 0 Videos · 0 RAW · 0 Screenshots)")
        self._enriched_summary_lbl.setObjectName("sectionTitle")
        self._enriched_summary_lbl.setToolTip(
            "Counts strictly unique items that succeeded with Gemini (errors are counted separately)."
        )
        self._remaining_lbl = QLabel("Remaining: 0 unenriched")
        self._remaining_lbl.setToolTip("Unique items in your catalog not yet labeled by AI.")
        self._failed_lbl = QLabel("Failed / Retryable: 0 errors")
        self._failed_lbl.setToolTip("Items whose previous AI request failed (e.g., temporary 503 error).")
        sl.addWidget(self._enriched_summary_lbl)
        sl.addStretch(1)
        self._refresh_lbl = QLabel("")
        self._refresh_lbl.setObjectName("pageSubtitle")
        sl.addWidget(self._refresh_lbl)
        sl.addWidget(self._remaining_lbl)
        sl.addWidget(self._failed_lbl)
        layout.addWidget(summary_card)

        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(10)

        row1 = QHBoxLayout()
        row1.setSpacing(10)
        self._key_badge = QLabel("API Key: Checking")
        self._key_badge.setToolTip("Shows whether a Gemini API key is configured in Windows Credential Manager or env.")
        row1.addWidget(self._key_badge)

        row1.addWidget(QLabel("Model:"))
        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.setMinimumWidth(190)
        self._model_combo.addItems(["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"])
        self._model_combo.setCurrentText(self._config.gemini_model)
        self._model_combo.setToolTip("Gemini model used for fast text-only batch enrichment (default: gemini-2.5-flash).")
        row1.addWidget(self._model_combo)

        row1.addWidget(QLabel("Scope:"))
        self._scope_combo = QComboBox()
        self._scope_combo.setMinimumWidth(270)
        self._scope_combo.addItem("Ambiguous items (uncertain screenshots / unknown device)", "ambiguous")
        self._scope_combo.addItem("All unenriched unique items", "all_unenriched")
        self._scope_combo.addItem("Photos only (skip videos)", "photos_only")
        self._scope_combo.addItem("Geotagged / no-caption items", "geotagged_no_caption")
        self._scope_combo.setToolTip("Choose which unenriched items to analyze. Already-enriched items are always skipped.")
        row1.addWidget(self._scope_combo, 1)
        cl.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(10)
        row2.addWidget(QLabel("Batch limit:"))
        self._limit_spin = QSpinBox()
        self._limit_spin.setRange(1, 50000)
        self._limit_spin.setValue(200)
        self._limit_spin.setToolTip("Maximum number of unenriched unique items to process in this run.")
        row2.addWidget(self._limit_spin)

        row2.addWidget(QLabel("Items/call:"))
        self._chunk_spin = QSpinBox()
        self._chunk_spin.setRange(5, 40)
        self._chunk_spin.setValue(max(5, min(40, int(self._config.ai_batch_size or 25))))
        self._chunk_spin.setToolTip(
            "Number of metadata records packed into a single Gemini API call (default 25; auto-splits if JSON truncates)."
        )
        row2.addWidget(self._chunk_spin)

        self._retry_failed_chk = QCheckBox("Include previously failed items")
        self._retry_failed_chk.setChecked(True)
        self._retry_failed_chk.setToolTip(
            "Retry items whose earlier API call failed (e.g., temporary 503/429). Already-succeeded items are ALWAYS skipped."
        )
        row2.addWidget(self._retry_failed_chk)
        row2.addStretch(1)
        cl.addLayout(row2)

        row3 = QHBoxLayout()
        row3.setSpacing(8)
        self._test_btn = QPushButton("Test API Key")
        self._test_btn.setToolTip("Check Gemini connectivity without sending any photos or metadata.")
        self._test_btn.clicked.connect(self._test_key)

        self._est_btn = QPushButton("Estimate Cost && Tokens")
        self._est_btn.setToolTip("Preview how many unenriched items, API calls, and tokens this run will use.")
        self._est_btn.clicked.connect(self._estimate)

        self._run_btn = QPushButton("Run AI Enrichment")
        self._run_btn.setObjectName("primaryBtn")
        self._run_btn.setToolTip("Analyze unenriched items using metadata only. Duplicate files and completed items are skipped.")
        self._run_btn.clicked.connect(self._run_enrich)

        self._apply_btn = QPushButton("Review && Apply AI Suggestions")
        self._apply_btn.setToolTip(
            "Review suggested screenshots, junk exclusions, cleaner device names, detected events, and possible burst groups."
        )
        self._apply_btn.clicked.connect(self._open_suggestions_dialog)

        self._recheck_cat_btn = QPushButton("Re-check Category...")
        self._recheck_cat_btn.setToolTip(
            "Target one existing slice (Junk, Screenshots, Unknown Device, Missing Date, or low-confidence) without re-scanning everything."
        )
        self._recheck_cat_btn.clicked.connect(self._open_recheck_category)

        self._est_label = QLabel("No estimate yet.")
        self._est_label.setObjectName("pageSubtitle")
        row3.addWidget(self._test_btn)
        row3.addWidget(self._est_btn)
        row3.addWidget(self._run_btn)
        row3.addWidget(self._apply_btn)
        row3.addWidget(self._recheck_cat_btn)
        row3.addWidget(self._est_label, 1)
        cl.addLayout(row3)
        layout.addWidget(card)

        self.job_bar = JobControlBar()
        self.job_bar.pause_clicked.connect(pause_job)
        self.job_bar.cancel_clicked.connect(cancel_job)
        layout.addWidget(self.job_bar)

        self._model = DictTableModel(
            [
                ("sample_file", "Sample File"),
                ("category", "Category"),
                ("event_label", "Event"),
                ("scene_type", "Scene"),
                ("caption", "Caption"),
                ("tags_display", "Tags"),
                ("model_name", "Model"),
                ("tokens", "Tokens"),
            ]
        )
        self._table = QTableView()
        self._table.setModel(self._model)
        self._table.setAlternatingRowColors(True)
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.verticalHeader().setVisible(False)
        self._table.setColumnWidth(0, 210)
        self._table.setColumnWidth(4, 280)
        layout.addWidget(self._table, 1)

        # Pagination footer (250 rows/page matching Library Catalog)
        pager = QHBoxLayout()
        self._prev_btn = QPushButton("← Previous")
        self._prev_btn.setToolTip("Go to the previous page of AI-enriched records.")
        self._prev_btn.clicked.connect(self._prev_page)
        self._page_lbl = QLabel("Page 1 / 1")
        self._page_lbl.setObjectName("pageSubtitle")
        self._next_btn = QPushButton("Next →")
        self._next_btn.setToolTip("Go to the next page of AI-enriched records.")
        self._next_btn.clicked.connect(self._next_page)
        pager.addWidget(self._prev_btn)
        pager.addWidget(self._page_lbl)
        pager.addWidget(self._next_btn)
        pager.addStretch(1)
        layout.addLayout(pager)

        self.refresh()

    def _prev_page(self) -> None:
        if self._page_index > 0:
            self._page_index -= 1
            self.refresh()

    def _next_page(self) -> None:
        max_page = max(0, (self._total_enriched_rows - 1) // self._page_size)
        if self._page_index < max_page:
            self._page_index += 1
            self.refresh()

    def refresh(self) -> None:
        self._refresh_req_id += 1
        req_id = self._refresh_req_id
        self._refresh_lbl.setText("Refreshing...")
        page_idx = self._page_index
        page_size = self._page_size

        def _fetch() -> dict[str, object]:
            key, src = self._secrets.get_gemini_api_key()
            ai_stats = self._db.get_ai_enrichment_counts()
            bundle = get_pending_ai_suggestions(self._db)
            total_rows = self._db.count_ai_enrichments()
            total_pages = max(1, (total_rows + page_size - 1) // page_size)
            clamped = min(page_idx, total_pages - 1)
            rows = self._db.list_ai_enrichments(limit=page_size, offset=clamped * page_size)
            formatted = []
            for r in rows:
                try:
                    tags = ", ".join(json.loads(r.get("tags_json") or "[]"))
                except ValueError:
                    tags = ""
                item = dict(r)
                item["tags_display"] = tags
                item["tokens"] = int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0)
                formatted.append(item)
            return {
                "key_present": bool(key),
                "key_src": src,
                "ai_stats": ai_stats,
                "suggestions_count": bundle.total_count,
                "total_rows": total_rows,
                "total_pages": total_pages,
                "page_index": clamped,
                "formatted": formatted,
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

        if payload["key_present"]:
            self._key_badge.setText(f"API Key: Configured ({payload['key_src']})")
            self._key_badge.setObjectName("badgeOk")
        else:
            self._key_badge.setText("API Key: Missing (set in Settings)")
            self._key_badge.setObjectName("badgeWarn")
        self._key_badge.style().polish(self._key_badge)

        ai_stats = payload["ai_stats"]
        self._enriched_summary_lbl.setText(
            f"Enriched: {ai_stats['total_enriched']:,} total "
            f"({ai_stats['photos_enriched']:,} Photos · {ai_stats['videos_enriched']:,} Videos · "
            f"{ai_stats['raw_enriched']:,} RAW · {ai_stats['screenshots_enriched']:,} Screenshots)"
        )
        self._remaining_lbl.setText(f"Remaining: {ai_stats['remaining']:,} unenriched")
        self._failed_lbl.setText(f"Failed / Retryable: {ai_stats['failed_count']:,} errors")

        sug_count = int(payload["suggestions_count"])
        self._apply_btn.setEnabled(sug_count > 0 and not self._busy)
        self._apply_btn.setText(
            f"Review && Apply AI Suggestions ({sug_count:,})"
            if sug_count > 0
            else "Review && Apply AI Suggestions"
        )

        self._total_enriched_rows = int(payload["total_rows"])
        total_pages = int(payload["total_pages"])
        self._page_index = int(payload["page_index"])
        self._model.set_rows(payload["formatted"])
        self._page_lbl.setText(
            f"Page {self._page_index + 1} / {total_pages} ({self._total_enriched_rows:,} records)"
        )
        self._prev_btn.setEnabled(self._page_index > 0)
        self._next_btn.setEnabled(self._page_index + 1 < total_pages)

    def _estimate(self) -> None:
        enricher = GeminiEnricher(
            self._db,
            api_key="",
            model_name=self._model_combo.currentText().strip() or "gemini-2.5-flash",
            batch_chunk_size=self._chunk_spin.value(),
        )
        scope = str(self._scope_combo.currentData())
        est = enricher.estimate(
            max_items=self._limit_spin.value(),
            scope=scope,
            include_failed=self._retry_failed_chk.isChecked(),
        )
        self._est_label.setText(
            f"{est.to_enrich:,} item(s) in {est.batch_calls:,} call(s) ({est.already_cached:,} already done) · "
            f"~{est.est_input_tokens:,} in / ~{est.est_output_tokens:,} out · ~${est.est_cost_usd:.4f}"
        )

    def _test_key(self) -> None:
        key, _src = self._secrets.get_gemini_api_key()
        if not key:
            QMessageBox.warning(self, "API Key Missing", "Configure your Gemini API key in Settings first.")
            return
        model = self._model_combo.currentText().strip() or "gemini-2.5-flash"

        def task(_pause, _cancel, _progress):
            return verify_api_key(key, model)

        def done(res: object) -> None:
            if isinstance(res, tuple) and len(res) == 2:
                ok, msg = res
                if ok:
                    QMessageBox.information(self, "API Key Valid", msg)
                else:
                    QMessageBox.warning(self, "API Key Test Failed", msg)

        self._start_job("Test Gemini API Key", task, self.job_bar, done)

    def _run_enrich(self) -> None:
        key, _src = self._secrets.get_gemini_api_key()
        if not key:
            QMessageBox.warning(
                self,
                "API Key Required",
                "Configure your Gemini API key in Settings (stored securely via Windows Credential Manager) "
                "or set GEMINI_API_KEY in the environment.",
            )
            return

        model = self._model_combo.currentText().strip() or "gemini-2.5-flash"
        limit = self._limit_spin.value()
        chunk_size = self._chunk_spin.value()
        scope = str(self._scope_combo.currentData())
        include_failed = self._retry_failed_chk.isChecked()
        self._config.gemini_model = model
        self._config.ai_batch_size = chunk_size
        save_config(self._config)

        enricher = GeminiEnricher(
            self._db,
            api_key=key,
            model_name=model,
            batch_chunk_size=chunk_size,
        )
        est = enricher.estimate(max_items=limit, scope=scope, include_failed=include_failed)
        if est.to_enrich == 0:
            QMessageBox.information(
                self,
                "Nothing to Enrich",
                "All matching unique items are already enriched and will not be sent again.",
            )
            return

        ans = QMessageBox.question(
            self,
            "Confirm Metadata-Only Gemini Request",
            f"Send text metadata for {est.to_enrich:,} unenriched item(s) in {est.batch_calls:,} batch call(s) to {model}?\n\n"
            f"NO photos or videos ever leave your PC.\n"
            f"Already-enriched items ({est.already_cached:,}) are skipped.\n"
            f"Estimated text usage: ~{est.est_input_tokens + est.est_output_tokens:,} tokens (~${est.est_cost_usd:.4f} USD).",
        )
        if ans != QMessageBox.StandardButton.Yes:
            return

        def task(pause, cancel, progress):
            return enricher.run(
                max_items=limit,
                scope=scope,
                include_failed=include_failed,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job("Gemini AI Enrich", task, self.job_bar, self._after_job)

    def _open_suggestions_dialog(self) -> None:
        bundle = get_pending_ai_suggestions(self._db)
        if bundle.total_count == 0:
            QMessageBox.information(self, "No Suggestions", "No unapplied AI suggestions are pending.")
            return
        dlg = AiSuggestionsDialog(bundle, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        selected, include_similar = dlg.selected_suggestions()
        sim_groups = bundle.similar_groups if include_similar else None
        applied, affected_ids = apply_ai_suggestions(self._db, selected, similar_groups=sim_groups)

        # Recalculate planned export paths ONLY for affected rows (never full 42k plan on UI thread!).
        if self._plugin is not None and affected_ids:
            dest_root = self._config.default_destination or "D:/MediaVaultExport"
            with contextlib.suppress(ValueError):
                SafeExporter(self._db, self._plugin).recalc_planned_paths_for_ids(
                    affected_ids,
                    dest_root,
                    strategy_name=self._config.default_folder_strategy,
                    naming_template=self._config.default_naming_template,
                    skip_exact_duplicates=self._config.skip_exact_duplicates,
                    split_screenshots=self._config.split_screenshots,
                    split_videos=self._config.split_videos,
                    group_by_platform=self._config.group_by_platform,
                    max_path_length=self._config.max_path_length,
                    max_filename_length=self._config.max_filename_length,
                )

        self.refresh()
        self._on_data_changed()
        QMessageBox.information(
            self,
            "Suggestions Applied",
            f"Applied {applied:,} suggestion(s) to the catalog.\n"
            "Dashboard, Catalog, Duplicates, and affected planned paths have been refreshed.",
        )

    def _open_recheck_category(self) -> None:
        dlg = RecheckCategoryDialog(self._db, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        slice_key, mode, force_reanalyze = dlg.selection()
        ids = self._db.fetch_file_ids_for_recheck(slice_key)
        if not ids:
            QMessageBox.information(self, "No Matching Items", "No catalog items match that category slice.")
            return

        if mode == "local":
            if self._plugin is None:
                QMessageBox.warning(self, "Unavailable", "Media plugin is not available.")
                return
            plugin = self._plugin

            def task(pause, cancel, progress):
                return run_metadata_extraction(
                    self._db,
                    plugin,
                    target_file_ids=ids,
                    pause_controller=pause,
                    cancel_event=cancel,
                    progress_cb=progress,
                )

            self._start_job(f"Re-scan Category ({slice_key})", task, self.job_bar, self._after_job)
            return

        key, _src = self._secrets.get_gemini_api_key()
        if not key:
            QMessageBox.warning(self, "API Key Required", "Configure your Gemini API key in Settings first.")
            return
        model = self._model_combo.currentText().strip() or "gemini-2.5-flash"
        chunk_size = self._chunk_spin.value()
        enricher = GeminiEnricher(self._db, api_key=key, model_name=model, batch_chunk_size=chunk_size)

        def ai_task(pause, cancel, progress):
            return enricher.run(
                max_items=len(ids),
                target_file_ids=ids,
                force_reanalyze=force_reanalyze,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job(f"AI Re-check ({slice_key})", ai_task, self.job_bar, self._after_job)

    def _after_job(self, _res: object) -> None:
        self.refresh()
        self._on_data_changed()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._run_btn.setEnabled(not busy)
        self._est_btn.setEnabled(not busy)
        self._test_btn.setEnabled(not busy)
        self._recheck_cat_btn.setEnabled(not busy)
        if busy:
            self._apply_btn.setEnabled(False)
        else:
            self.refresh()
