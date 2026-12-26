"""Settings view: theme, workers, binary overrides, secure keyring, and Data Management & Reset."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import (
    QCheckBox,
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
from src.core.database import DatabaseManager
from src.plugins.media.plugin import MediaDomainPlugin


class SettingsView(QWidget):
    """Application settings with OS keyring storage and safe data-reset actions."""

    def __init__(
        self,
        config: AppConfig,
        plugin: MediaDomainPlugin,
        secrets: SecretStore,
        on_theme_changed: Callable[[str], None],
        on_settings_saved: Callable[[], None],
        *,
        db: DatabaseManager | None = None,
        is_job_running: Callable[[], bool] | None = None,
        on_data_reset: Callable[[bool], None] | None = None,
        profile_name: str = "",
        on_manage_profiles: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._plugin = plugin
        self._secrets = secrets
        self._on_theme_changed = on_theme_changed
        self._on_settings_saved = on_settings_saved
        self._db = db
        self._is_job_running = is_job_running or (lambda: False)
        self._on_data_reset = on_data_reset
        self._profile_name = profile_name
        self._on_manage_profiles = on_manage_profiles

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QLabel("Settings")
        title.setObjectName("pageTitle")
        layout.addWidget(title)

        # Appearance & Runtime
        gen_box = QGroupBox("Appearance && Engine")
        gen_form = QFormLayout(gen_box)
        self._theme_combo = QComboBox()
        self._theme_combo.addItems(["system", "light", "dark"])
        self._theme_combo.setCurrentText(self._config.theme)
        self._theme_combo.setToolTip("Choose light, dark, or match your Windows appearance setting.")
        gen_form.addRow("Color Theme:", self._theme_combo)

        self._workers_spin = QSpinBox()
        self._workers_spin.setRange(1, 32)
        self._workers_spin.setValue(self._config.worker_threads)
        self._workers_spin.setToolTip("Number of background threads for thumbnail and worker tasks.")
        gen_form.addRow("Worker Threads:", self._workers_spin)

        self._phash_spin = QSpinBox()
        self._phash_spin.setRange(0, 20)
        self._phash_spin.setValue(self._config.phash_threshold)
        self._phash_spin.setToolTip("Visual similarity strictness for grouping similar photos (lower = stricter, pHash Hamming distance).")
        gen_form.addRow("Visual similarity strictness:", self._phash_spin)

        self._shot_spin = QDoubleSpinBox()
        self._shot_spin.setRange(0.10, 1.00)
        self._shot_spin.setSingleStep(0.05)
        self._shot_spin.setValue(self._config.screenshot_threshold)
        self._shot_spin.setToolTip("Minimum confidence score (0.10–1.00) before automatically tagging an image as a screenshot.")
        gen_form.addRow("Screenshot score threshold:", self._shot_spin)

        self._presets_chk = QCheckBox("Detect Lightroom/Photoshop presets && editing assets as junk")
        self._presets_chk.setChecked(self._config.detect_editing_presets)
        self._presets_chk.setToolTip(
            "Flags .dng presets (protecting real camera RAWs with Make/Model/Exposure/ISO), .psd, .cube, "
            ".lrtemplate, and images in explicit preset/asset folders as junk."
        )
        gen_form.addRow("", self._presets_chk)

        prof_row = QHBoxLayout()
        self._profile_lbl = QLabel(self._profile_name or "Default (My Media)")
        prof_row.addWidget(self._profile_lbl, 1)
        if self._on_manage_profiles is not None:
            manage_btn = QPushButton("Manage Profiles...")
            manage_btn.setToolTip(
                "Create, rename, switch, or safely delete isolated MediaVault library profiles."
            )
            manage_btn.clicked.connect(self._on_manage_profiles)
            prof_row.addWidget(manage_btn)
        gen_form.addRow("Active Profile:", prof_row)

        self._db_lbl = QLabel(str(self._config.db_path))
        gen_form.addRow("Active SQLite DB:", self._db_lbl)
        layout.addWidget(gen_box)

        # External Binaries
        bin_box = QGroupBox("External Tool Overrides (leave blank for /bin && PATH auto-detect)")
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
        save_key_btn.setToolTip("Store your Gemini API key in Windows Credential Manager (never in plaintext JSON or SQLite).")
        save_key_btn.clicked.connect(self._save_api_key)
        clear_key_btn = QPushButton("Clear Key")
        clear_key_btn.setToolTip("Delete the saved Gemini API key from Credential Manager and memory.")
        clear_key_btn.clicked.connect(self._clear_api_key)
        key_row.addWidget(self._key_input, 1)
        key_row.addWidget(save_key_btn)
        key_row.addWidget(clear_key_btn)
        ai_form.addRow("API Key:", key_row)
        layout.addWidget(ai_box)

        # Data Management & Reset
        reset_box = QGroupBox("Data Management && Reset (never deletes files on disk)")
        rl = QHBoxLayout(reset_box)
        rl.setSpacing(10)
        self._reset_plans_btn = QPushButton("Clear Export Plans && Logs")
        self._reset_plans_btn.setToolTip("Clears export history and planned paths while keeping scanned media and AI tags.")
        self._reset_plans_btn.clicked.connect(self._confirm_clear_export_plans)
        self._reset_cat_btn = QPushButton("Clear Catalog && Scan History")
        self._reset_cat_btn.setToolTip("Wipes catalog rows and compacts the DB while keeping source folders and settings (optional AI cache keep).")
        self._reset_cat_btn.clicked.connect(self._confirm_clear_catalog)
        self._reset_all_btn = QPushButton("Reset All Data (Factory Reset)")
        self._reset_all_btn.setObjectName("dangerBtn")
        self._reset_all_btn.setToolTip("Wipes all DB data, removes sources, and resets preferences (optionally keeps Gemini key). Never deletes files on disk.")
        self._reset_all_btn.clicked.connect(self._confirm_factory_reset)
        rl.addWidget(self._reset_plans_btn)
        rl.addWidget(self._reset_cat_btn)
        rl.addWidget(self._reset_all_btn)
        rl.addStretch(1)
        layout.addWidget(reset_box)

        save_row = QHBoxLayout()
        save_row.addStretch(1)
        save_btn = QPushButton("Save Settings")
        save_btn.setObjectName("primaryBtn")
        save_btn.setToolTip("Save appearance, worker thread count, thresholds, and tool path overrides.")
        save_btn.clicked.connect(self._save_settings)
        save_row.addWidget(save_btn)
        layout.addLayout(save_row)
        layout.addStretch(1)

        self.refresh()

    def _path_row(self, form: QFormLayout, label: str, initial: str) -> QLineEdit:
        row = QHBoxLayout()
        edit = QLineEdit(initial)
        btn = QPushButton("Browse...")
        btn.setToolTip(f"Locate custom executable for {label.rstrip(':')}")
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

    def set_profile_name(self, name: str) -> None:
        self._profile_name = name
        self._profile_lbl.setText(name or "Default (My Media)")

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

    def _guard_idle(self) -> bool:
        if self._db is None:
            return False
        if self._is_job_running():
            QMessageBox.warning(
                self,
                "Job In Progress",
                "Cancel or wait for the active background task before resetting MediaVault data.",
            )
            return False
        return True

    def _confirm_clear_export_plans(self) -> None:
        if not self._guard_idle() or self._db is None:
            return
        ans = QMessageBox.question(
            self,
            "Clear Export Plans & Logs",
            "Clear all export run history, audit logs, and planned destination paths?\n\n"
            "Your scanned catalog, metadata, AI cache, and disk files are preserved.",
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._db.clear_export_plans()
        if self._on_data_reset is not None:
            self._on_data_reset(False)
        QMessageBox.information(self, "Cleared", "Export plans and logs have been cleared.")

    def _confirm_clear_catalog(self) -> None:
        if not self._guard_idle() or self._db is None:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Clear Catalog & Scan History")
        box.setText(
            "Wipe all cataloged files, metadata, dedup groups, scan sessions/errors, and export logs, then VACUUM?\n\n"
            "Source folders, settings, and your files on disk remain intact."
        )
        keep_ai = QCheckBox("Keep AI enrichment hash cache")
        keep_ai.setChecked(True)
        box.setCheckBox(keep_ai)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        self._db.clear_catalog(keep_ai_cache=keep_ai.isChecked())
        if self._on_data_reset is not None:
            self._on_data_reset(False)
        QMessageBox.information(self, "Catalog Cleared", "Catalog cleared and SQLite database compacted.")

    def _confirm_factory_reset(self) -> None:
        if not self._guard_idle() or self._db is None:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("Factory Reset MediaVault")
        box.setText(
            "This clears ALL database tables, removes all configured source folders, and resets preferences to defaults.\n\n"
            "Your photos and videos on disk are NEVER deleted."
        )
        keep_key = QCheckBox("Keep saved Gemini API key in Windows Credential Manager")
        keep_key.setChecked(True)
        box.setCheckBox(keep_key)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        self._db.factory_reset()
        if not keep_key.isChecked():
            self._secrets.delete_gemini_api_key()
        defaults = AppConfig(data_dir=self._config.data_dir)
        for field_name in defaults.__slots__:
            setattr(self._config, field_name, getattr(defaults, field_name))
        save_config(self._config)
        self._theme_combo.setCurrentText(self._config.theme)
        self._workers_spin.setValue(self._config.worker_threads)
        self._phash_spin.setValue(self._config.phash_threshold)
        self._shot_spin.setValue(self._config.screenshot_threshold)
        self._exif_edit.clear()
        self._ffp_edit.clear()
        self._ffm_edit.clear()
        self._on_theme_changed(self._config.theme)
        if self._on_data_reset is not None:
            self._on_data_reset(True)
        self.refresh()
        QMessageBox.information(self, "Factory Reset Complete", "All MediaVault data and preferences were reset.")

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
        self._config.detect_editing_presets = self._presets_chk.isChecked()
        self._config.exiftool_path = self._exif_edit.text().strip()
        self._config.ffprobe_path = self._ffp_edit.text().strip()
        self._config.ffmpeg_path = self._ffm_edit.text().strip()
        save_config(self._config)

        self._plugin.reconfigure(
            exiftool_override=self._config.exiftool_path,
            ffprobe_override=self._config.ffprobe_path,
            ffmpeg_override=self._config.ffmpeg_path,
            screenshot_threshold=self._config.screenshot_threshold,
            detect_editing_presets=self._config.detect_editing_presets,
        )
        self._on_theme_changed(self._config.theme)
        self.refresh()
        self._on_settings_saved()
        QMessageBox.information(self, "Settings Saved", "MediaVault settings have been updated.")
