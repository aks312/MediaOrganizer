"""Optional Gemini AI enrichment view (strictly DB-only, content-hash cached)."""

from __future__ import annotations

import json
from collections.abc import Callable

from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, SecretStore, save_config
from src.core.database import DatabaseManager
from src.plugins.media.ai_enricher import GeminiEnricher, verify_api_key
from src.ui.models import DictTableModel
from src.ui.widgets.common import JobControlBar


class AiEnrichView(QWidget):
    """Configure and trigger optional Gemini Vision/Video-keyframe enrichment."""

    def __init__(
        self,
        db: DatabaseManager,
        config: AppConfig,
        secrets: SecretStore,
        start_job: Callable[..., None],
        pause_job: Callable[[], None],
        cancel_job: Callable[[], None],
        on_data_changed: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._secrets = secrets
        self._start_job = start_job
        self._on_data_changed = on_data_changed

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QLabel("AI Enrich (Optional)")
        title.setObjectName("pageTitle")
        sub = QLabel(
            "Optionally send resized JPEG thumbnails (max 768px) or single video keyframes to Gemini. Results are cached by BLAKE3 hash and stored STRICTLY in SQLite."
        )
        sub.setObjectName("pageSubtitle")
        sub.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(sub)

        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(10)

        row1 = QHBoxLayout()
        self._key_badge = QLabel("API Key: Checking")
        row1.addWidget(self._key_badge)
        row1.addSpacing(16)
        row1.addWidget(QLabel("Model:"))
        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.addItems(["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"])
        self._model_combo.setCurrentText(self._config.gemini_model)
        row1.addWidget(self._model_combo, 1)
        row1.addWidget(QLabel("Batch limit:"))
        self._limit_spin = QSpinBox()
        self._limit_spin.setRange(1, 5000)
        self._limit_spin.setValue(50)
        row1.addWidget(self._limit_spin)
        cl.addLayout(row1)

        row2 = QHBoxLayout()
        self._test_btn = QPushButton("Test API Key")
        self._test_btn.clicked.connect(self._test_key)
        self._est_btn = QPushButton("Estimate Cost & Tokens")
        self._est_btn.clicked.connect(self._estimate)
        self._run_btn = QPushButton("Run AI Enrichment")
        self._run_btn.setObjectName("primaryBtn")
        self._run_btn.clicked.connect(self._run_enrich)
        self._est_label = QLabel("No estimate yet.")
        self._est_label.setObjectName("pageSubtitle")
        row2.addWidget(self._test_btn)
        row2.addWidget(self._est_btn)
        row2.addWidget(self._run_btn)
        row2.addWidget(self._est_label, 1)
        cl.addLayout(row2)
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
        self._table.setColumnWidth(4, 280)
        layout.addWidget(self._table, 1)

        self.refresh()

    def refresh(self) -> None:
        key, src = self._secrets.get_gemini_api_key()
        if key:
            self._key_badge.setText(f"API Key: Configured ({src})")
            self._key_badge.setObjectName("badgeOk")
        else:
            self._key_badge.setText("API Key: Missing (set in Settings)")
            self._key_badge.setObjectName("badgeWarn")
        self._key_badge.style().polish(self._key_badge)

        rows = self._db.list_ai_enrichments(500)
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
        self._model.set_rows(formatted)

    def _estimate(self) -> None:
        enricher = GeminiEnricher(
            self._db,
            api_key="",
            model_name=self._model_combo.currentText().strip() or "gemini-2.5-flash",
            max_image_dim=self._config.ai_max_image_dim,
            ffmpeg_override=self._config.ffmpeg_path,
        )
        est = enricher.estimate(max_items=self._limit_spin.value())
        self._est_label.setText(
            f"{est.to_enrich} new unique item(s) ({est.already_cached} cached) · "
            f"~{est.est_input_tokens:,} in / ~{est.est_output_tokens:,} out tokens · "
            f"est. ~${est.est_cost_usd:.4f} USD"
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
        self._config.gemini_model = model
        save_config(self._config)

        enricher = GeminiEnricher(
            self._db,
            api_key=key,
            model_name=model,
            max_image_dim=self._config.ai_max_image_dim,
            ffmpeg_override=self._config.ffmpeg_path,
        )
        est = enricher.estimate(max_items=limit)
        if est.to_enrich == 0:
            QMessageBox.information(self, "Nothing to Enrich", "All unique candidate items are already cached.")
            return

        ans = QMessageBox.question(
            self,
            "Confirm Gemini API Request",
            f"Send up to {est.to_enrich} resized JPEG thumbnails/keyframes to {model}?\n\n"
            f"Estimated usage: ~{est.est_input_tokens + est.est_output_tokens:,} tokens.\n"
            "Source files will NOT be modified; results are stored in SQLite only.",
        )
        if ans != QMessageBox.StandardButton.Yes:
            return

        def task(pause, cancel, progress):
            return enricher.run(
                max_items=limit,
                pause_controller=pause,
                cancel_event=cancel,
                progress_cb=progress,
            )

        self._start_job("Gemini AI Enrich", task, self.job_bar, self._after_job)

    def _after_job(self, _res: object) -> None:
        self.refresh()
        self._on_data_changed()

    def set_busy(self, busy: bool) -> None:
        self._run_btn.setEnabled(not busy)
        self._est_btn.setEnabled(not busy)
        self._test_btn.setEnabled(not busy)
