"""Themed Manage Profiles dialog for creating, renaming, switching, and safely deleting libraries."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.profiles import ProfileManager, ProfileRecord
from src.ui.models import format_bytes


class NewProfileDialog(QDialog):
    """Create a new isolated library profile with optional custom storage folder."""

    def __init__(self, default_root_hint: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("New MediaVault Profile")
        self.resize(500, 220)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        intro = QLabel(
            "Each profile has its own completely separate catalog database, sources, settings, and export history. "
            "Your Gemini API key in Windows Credential Manager stays shared automatically."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("e.g., Sister, Work Archive, Parents")
        form.addRow("Profile name:", self._name_edit)

        dir_row = QHBoxLayout()
        self._dir_edit = QLineEdit()
        self._dir_edit.setPlaceholderText(f"Auto: {default_root_hint}\\<slug>")
        browse_btn = QPushButton("Browse...")
        browse_btn.setToolTip("Optional: pick a custom folder to store this profile's catalog database and logs.")
        browse_btn.clicked.connect(self._browse)
        dir_row.addWidget(self._dir_edit, 1)
        dir_row.addWidget(browse_btn)
        form.addRow("Storage folder:", dir_row)
        layout.addLayout(form)

        self._switch_chk = QCheckBox("Switch to this profile right away")
        self._switch_chk.setChecked(True)
        self._switch_chk.setToolTip("Immediately close the current library window and open the new profile.")
        layout.addWidget(self._switch_chk)

        buttons = QDialogButtonBox()
        ok_btn = QPushButton("Create Profile")
        ok_btn.setObjectName("primaryBtn")
        ok_btn.setToolTip("Create the new isolated profile and initialize its storage folder.")
        buttons.addButton(ok_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Custom Profile Storage Folder")
        if folder:
            self._dir_edit.setText(folder)

    def _on_accept(self) -> None:
        if not self._name_edit.text().strip():
            QMessageBox.information(self, "Name Required", "Enter a profile name first.")
            return
        self.accept()

    def values(self) -> tuple[str, str | None, bool]:
        custom = self._dir_edit.text().strip() or None
        return self._name_edit.text().strip(), custom, self._switch_chk.isChecked()


class ManageProfilesDialog(QDialog):
    """Manage all MediaVault library profiles safely (inherits active Dark/Light QSS)."""

    def __init__(
        self,
        profile_manager: ProfileManager,
        active_profile_id: str,
        *,
        is_job_running: Callable[[], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._pm = profile_manager
        self._active_id = active_profile_id
        self._is_job_running = is_job_running or (lambda: False)
        self._rows: list[ProfileRecord] = []
        self.switch_target_id: str | None = None

        self.setWindowTitle("Manage Profiles")
        self.resize(760, 400)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        info = QLabel(
            "Switch between completely separate media libraries inside one MediaVault app. "
            "Deleting an inactive profile removes only its catalog database and settings — never your photos or videos."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        self._table = QTableWidget(0, 4)
        self._table.setHorizontalHeaderLabels(["Name", "Active", "Database Location", "DB Size"])
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(0, 175)
        self._table.setColumnWidth(1, 70)
        self._table.setColumnWidth(3, 95)
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self._table, 1)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._new_btn = QPushButton("+ New Profile")
        self._new_btn.setObjectName("primaryBtn")
        self._new_btn.setToolTip("Create a new completely isolated media library profile.")
        self._new_btn.clicked.connect(self._create_profile)

        self._rename_btn = QPushButton("Rename")
        self._rename_btn.setToolTip("Change the display name of the selected profile without moving its database.")
        self._rename_btn.clicked.connect(self._rename_profile)

        self._switch_btn = QPushButton("Switch To Selected")
        self._switch_btn.setToolTip("Close this library window cleanly and open the selected profile.")
        self._switch_btn.clicked.connect(self._switch_selected)

        self._delete_btn = QPushButton("Delete Profile")
        self._delete_btn.setObjectName("dangerBtn")
        self._delete_btn.setToolTip("Delete the selected inactive profile's catalog database and settings only.")
        self._delete_btn.clicked.connect(self._delete_profile)

        close_btn = QPushButton("Close")
        close_btn.setToolTip("Close Manage Profiles without switching.")
        close_btn.clicked.connect(self.accept)

        bar.addWidget(self._new_btn)
        bar.addWidget(self._rename_btn)
        bar.addWidget(self._switch_btn)
        bar.addWidget(self._delete_btn)
        bar.addStretch(1)
        bar.addWidget(close_btn)
        layout.addLayout(bar)

        self.refresh()

    def refresh(self) -> None:
        self._rows = self._pm.list_profiles()
        self._table.setRowCount(len(self._rows))
        sel_row = 0
        for idx, rec in enumerate(self._rows):
            is_act = rec.id == self._active_id
            db_path = self._pm.resolve_data_dir(rec) / "mediavault.db"
            size_txt = format_bytes(self._pm.db_size_bytes(rec)) if db_path.is_file() else "New (empty)"
            name_item = QTableWidgetItem(rec.name)
            name_item.setData(Qt.ItemDataRole.UserRole, rec.id)
            self._table.setItem(idx, 0, name_item)
            self._table.setItem(idx, 1, QTableWidgetItem("Active" if is_act else ""))
            loc_item = QTableWidgetItem(str(db_path))
            loc_item.setToolTip(str(db_path))
            self._table.setItem(idx, 2, loc_item)
            self._table.setItem(idx, 3, QTableWidgetItem(size_txt))
            if is_act:
                sel_row = idx
        if self._rows:
            self._table.selectRow(sel_row)
        self._update_buttons()

    def _selected_record(self) -> ProfileRecord | None:
        row = self._table.currentRow()
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def _update_buttons(self) -> None:
        rec = self._selected_record()
        has_sel = rec is not None
        self._rename_btn.setEnabled(has_sel)
        if rec is None:
            self._switch_btn.setEnabled(False)
            self._delete_btn.setEnabled(False)
            return

        is_act = rec.id == self._active_id
        self._switch_btn.setEnabled(not is_act)
        if rec.is_default:
            self._delete_btn.setEnabled(False)
            self._delete_btn.setToolTip("The built-in Default profile cannot be deleted.")
        elif is_act:
            self._delete_btn.setEnabled(False)
            self._delete_btn.setToolTip("Switch to another profile before deleting the currently active profile.")
        else:
            self._delete_btn.setEnabled(True)
            self._delete_btn.setToolTip(
                "Deletes only this profile's catalog database and settings — never your photos or videos."
            )

    def _create_profile(self) -> None:
        dlg = NewProfileDialog(str(self._pm.profiles_root), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name, custom_dir, switch_now = dlg.values()
        try:
            rec = self._pm.create_profile(name, custom_dir=custom_dir)
        except ValueError as exc:
            QMessageBox.warning(self, "Cannot Create Profile", str(exc))
            return
        self.refresh()
        if switch_now:
            if self._is_job_running():
                QMessageBox.information(
                    self,
                    "Profile Created",
                    f"Created profile '{rec.name}'.\n\n"
                    "A task is currently running. Wait for it to finish or cancel it before switching profiles.",
                )
                return
            self.switch_target_id = rec.id
            self.accept()

    def _rename_profile(self) -> None:
        rec = self._selected_record()
        if rec is None:
            return
        new_name, ok = QInputDialog.getText(
            self, "Rename Profile", "New display name:", text=rec.name
        )
        if not ok or not new_name.strip():
            return
        try:
            self._pm.rename_profile(rec.id, new_name)
        except ValueError as exc:
            QMessageBox.warning(self, "Cannot Rename Profile", str(exc))
            return
        self.refresh()

    def _switch_selected(self) -> None:
        rec = self._selected_record()
        if rec is None or rec.id == self._active_id:
            return
        if self._is_job_running():
            QMessageBox.information(
                self,
                "Task In Progress",
                "A task is currently running. Please wait for it to finish or cancel it before switching profiles.",
            )
            return
        self.switch_target_id = rec.id
        self.accept()

    def _delete_profile(self) -> None:
        rec = self._selected_record()
        if rec is None or rec.is_default or rec.id == self._active_id:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Delete Profile")
        box.setText(
            f"Delete profile '{rec.name}'?\n\n"
            "Deletes only this profile's catalog database and settings — your photos and videos on disk are NEVER touched."
        )
        del_files = QCheckBox("Also remove this profile's catalog database & settings (Recycle Bin)")
        del_files.setChecked(True)
        box.setCheckBox(del_files)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        try:
            self._pm.delete_profile(rec.id, delete_catalog_files=del_files.isChecked())
        except ValueError as exc:
            QMessageBox.warning(self, "Cannot Delete Profile", str(exc))
            return
        self.refresh()
