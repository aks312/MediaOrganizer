"""Settings view for theme, worker counts, binary overrides, and secure keyring API key."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from src.core.config import AppConfig, SecretStore, save_config
from src.plugins.media.plugin import MediaDomainPlugin


class SettingsView(QWidget):
    """Application settings with Windows Credential Manager secret storage."""

    def __init__(
        self,
        config: AppConfig,
        plugin: MediaDomainPlugin,
        secrets: SecretStore,
        on_theme_changed: Callable[[str], None],
        on_settings_saved: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._plugin = plugin
        self._secrets = secrets
        self._on_theme_changed = on_theme_changed
        self._on_settings_saved = on_settings_saved

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        title = QLabel("Settings")
        title.setObjectName("pageTitle")
        layout.addWidget(title)

        # Appearance & Runtime
        gen_box = QGroupBox("Appearance & Engine")
        gen_form = QFormLayout(gen_box)
        self._theme_combo = QComboBox()
        self._theme_combo.addItems(["system", "light", "dark"])
        self._theme_combo.setCurrentText(self._config.theme)
        gen_form.addRow("Color Theme:", self._theme_combo)

        self._workers_spin = QSpinBox()
        self._workers_spin.setRange(1, 32)
        self._workers_spin.setValue(self._config.worker_threads)
        gen_form.addRow("Worker Threads:", self._workers_spin)

        self._phash_spin = QSpinBox()
        self._phash_spin.setRange(0, 20)
        self._phash_spin.setValue(self._config.phash_threshold)
        gen_form.addRow("pHash Distance Threshold:", self._phash_spin)

        self._shot_spin = QDoubleSpinBox()
        self._shot_spin.setRange(0.10, 1.00)
        self._shot_spin.setSingleStep(0.05)
        self._shot_spin.setValue(self._config.screenshot_threshold)
        gen_form.addRow("Screenshot Score Threshold:", self._shot_spin)

        self._db_lbl = QLabel(str(self._config.db_path))
        self._db_lbl.setTextInteractionFlags(self._db_lbl.textInteractionFlags())
        gen_form.addRow("Active SQLite DB:", self._db_lbl)
        layout.addWidget(gen_box)

        # External Binaries
        bin_box = QGroupBox("External Tool Overrides (leave blank for /bin & PATH auto-detect)")
        bin_form = QFormLayout(bin_box)
        self._exif_edit = self._path_row(bin_form, "ExifTool path:", self._config.exiftool_path)
        self._ffp_edit = self._path_row(bin_form, "ffprobe path:", self._config.ffprobe_path)
        self._ffm_edit = self._path_row(bin_form, "ffmpeg path:", self._config.ffmpeg_path)
        self._tool_status_lbl = QLabel("")
        self._tool_status_lbl.setWordWrap(True)
        bin_form.addRow("Detected:", self._tool_status_lbl)
        layout.addWidget(bin_box)

        # Gemini API Key (OS Keyring)
        ai_box = QGroupBox("Optional Gemini API Key (Windows Credential Manager)")
        ai_form = QFormLayout(ai_box)
        self._key_status_lbl = QLabel("")
        ai_form.addRow("Status:", self._key_status_lbl)

        key_row = QHBoxLayout()
        self._key_input = QLineEdit()
        self._key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_input.setPlaceholderText("Paste GEMINI_API_KEY (never written to plaintext JSON/DB)")
        save_key_btn = QPushButton("Save Securely")
        save_key_btn.clicked.connect(self._save_api_key)
        clear_key_btn = QPushButton("Clear Key")
        clear_key_btn.clicked.connect(self._clear_api_key)
        key_row.addWidget(self._key_input, 1)
        key_row.addWidget(save_key_btn)
        key_row.addWidget(clear_key_btn)
        ai_form.addRow("API Key:", key_row)
        layout.addWidget(ai_box)

        save_row = QHBoxLayout()
        save_row.addStretch(1)
        save_btn = QPushButton("Save Settings")
        save_btn.setObjectName("primaryBtn")
        save_btn.clicked.connect(self._save_settings)
        save_row.addWidget(save_btn)
        layout.addLayout(save_row)
        layout.addStretch(1)

        self.refresh()

    def _path_row(self, form: QFormLayout, label: str, initial: str) -> QLineEdit:
        row = QHBoxLayout()
        edit = QLineEdit(initial)
        btn = QPushButton("Browse...")
        btn.clicked.connect(lambda _c=False, e=edit: self._pick_exe(e))
        row.addWidget(edit, 1)
        row.addWidget(btn)
        form.addRow(label, row)
        return edit

    def _pick_exe(self, target: QLineEdit) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Locate Executable", "", "Executables (*.exe);;All Files (*.*)"
        )
        if file_path:
            target.setText(file_path)

    def refresh(self) -> None:
        tools = self._plugin.get_tool_status()
        self._tool_status_lbl.setText(
            f"ExifTool: {tools['exiftool'] or 'Not found (Pillow fallback active)'}\n"
            f"ffprobe: {tools['ffprobe'] or 'Not found'}\n"
            f"ffmpeg: {tools['ffmpeg'] or 'Not found'}"
        )
        key, src = self._secrets.get_gemini_api_key()
        kr_state = "available" if self._secrets.keyring_available() else "unavailable"
        self._key_status_lbl.setText(
            f"{'Configured via ' + src if key else 'Not configured'} (OS keyring: {kr_state})"
        )

    def _save_api_key(self) -> None:
        raw = self._key_input.text().strip()
        if not raw:
            return
        if not self._secrets.keyring_available():
            ans = QMessageBox.warning(
                self,
                "Credential Manager Unavailable",
                "Windows Credential Manager is unavailable in this environment.\n"
                "Store the key in session memory only (cleared when MediaVault closes)?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        backend = self._secrets.set_gemini_api_key(raw, allow_session_fallback=True)
        self._key_input.clear()
        self.refresh()
        self._on_settings_saved()
        QMessageBox.information(self, "API Key Saved", f"Stored securely using backend: {backend}.")

    def _clear_api_key(self) -> None:
        self._secrets.delete_gemini_api_key()
        self._key_input.clear()
        self.refresh()
        self._on_settings_saved()

    def _save_settings(self) -> None:
        self._config.theme = self._theme_combo.currentText()
        self._config.worker_threads = self._workers_spin.value()
        self._config.phash_threshold = self._phash_spin.value()
        self._config.screenshot_threshold = self._shot_spin.value()
        self._config.exiftool_path = self._exif_edit.text().strip()
        self._config.ffprobe_path = self._ffp_edit.text().strip()
        self._config.ffmpeg_path = self._ffm_edit.text().strip()
        save_config(self._config)

        self._plugin.reconfigure(
            exiftool_override=self._config.exiftool_path,
            ffprobe_override=self._config.ffprobe_path,
            ffmpeg_override=self._config.ffmpeg_path,
            screenshot_threshold=self._config.screenshot_threshold,
        )
        self._on_theme_changed(self._config.theme)
        self.refresh()
        self._on_settings_saved()
        QMessageBox.information(self, "Settings Saved", "MediaVault settings have been updated.")
