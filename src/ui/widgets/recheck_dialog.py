"""Reusable dialog for targeted category-based re-checking (local rules/metadata or AI)."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from src.core.database import DatabaseManager

RECHECK_SLICES: tuple[tuple[str, str], ...] = (
    ("junk", "All items marked as Junk"),
    ("screenshots", "All Screenshots"),
    ("unknown_device", "Unknown Device items"),
    ("missing_date", "Missing Date (Unsorted_NoDate) items"),
    ("low_conf_screenshots", "Low-confidence Screenshots (0.35–0.75)"),
)


class RecheckCategoryDialog(QDialog):
    """Let the user re-check a specific existing slice without re-scanning the entire library."""

    def __init__(self, db: DatabaseManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Re-check Category...")
        self.resize(520, 310)
        self._db = db

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        intro = QLabel(
            "Target one existing slice of your catalog without re-scanning your entire library. "
            "Source files on disk are never modified or deleted."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        form.setSpacing(8)
        self._slice_combo = QComboBox()
        for key, label in RECHECK_SLICES:
            self._slice_combo.addItem(label, key)
        self._slice_combo.setToolTip("Choose which subset of existing catalog rows to re-check.")
        self._slice_combo.currentIndexChanged.connect(self._update_count)
        form.addRow("Category slice:", self._slice_combo)

        self._count_lbl = QLabel("0 items")
        self._count_lbl.setObjectName("pageSubtitle")
        form.addRow("Matching items:", self._count_lbl)
        layout.addLayout(form)

        self._radio_local = QRadioButton("Re-run Local Rules / Refresh File Metadata (ExifTool + ffprobe)")
        self._radio_local.setChecked(True)
        self._radio_local.setToolTip(
            "Re-reads metadata from disk only for files in this slice and updates local rules."
        )
        self._radio_ai = QRadioButton("Run Metadata-Only AI Re-check (Gemini text-only)")
        self._radio_ai.setToolTip(
            "Sends only SQLite text metadata for items in this slice to Gemini. Zero images/videos uploaded."
        )
        self._force_ai_chk = QCheckBox("Force re-analyze already-enriched items in this category")
        self._force_ai_chk.setEnabled(False)
        self._force_ai_chk.setToolTip(
            "When checked, items in this slice that already succeeded earlier will be sent to Gemini again."
        )
        self._radio_ai.toggled.connect(self._force_ai_chk.setEnabled)

        layout.addWidget(self._radio_local)
        layout.addWidget(self._radio_ai)
        layout.addWidget(self._force_ai_chk)
        layout.addStretch(1)

        buttons = QDialogButtonBox()
        run_btn = QPushButton("Start Targeted Re-check")
        run_btn.setObjectName("primaryBtn")
        run_btn.setToolTip("Run the selected re-check on only the matching catalog slice.")
        buttons.addButton(run_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._update_count()

    def _update_count(self) -> None:
        slice_key = str(self._slice_combo.currentData())
        ids = self._db.fetch_file_ids_for_recheck(slice_key)
        self._count_lbl.setText(f"{len(ids):,} matching file(s)")

    def selection(self) -> tuple[str, str, bool]:
        """Return ``(slice_key, mode, force_reanalyze)`` where mode is ``'local'`` or ``'ai'``."""
        slice_key = str(self._slice_combo.currentData())
        mode = "ai" if self._radio_ai.isChecked() else "local"
        return slice_key, mode, self._force_ai_chk.isChecked()
