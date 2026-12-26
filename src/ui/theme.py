"""Modern Light & Dark QSS themes for MediaVault."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication

LIGHT_PALETTE = {
    "bg": "#F4F6FA",
    "surface": "#FFFFFF",
    "surface_alt": "#EEF2F7",
    "sidebar_bg": "#0F172A",
    "sidebar_text": "#CBD5E1",
    "sidebar_active_bg": "#1E293B",
    "sidebar_active_fg": "#FFFFFF",
    "accent": "#2563EB",
    "accent_hover": "#1D4ED8",
    "accent_soft": "#DBEAFE",
    "text": "#0F172A",
    "text_muted": "#64748B",
    "border": "#E2E8F0",
    "ok": "#059669",
    "ok_soft": "#D1FAE5",
    "warn": "#D97706",
    "warn_soft": "#FEF3C7",
    "danger": "#DC2626",
    "danger_soft": "#FEE2E2",
    "log_bg": "#0B1120",
    "log_fg": "#E2E8F0",
}

DARK_PALETTE = {
    "bg": "#0B1120",
    "surface": "#111827",
    "surface_alt": "#1E293B",
    "sidebar_bg": "#070B14",
    "sidebar_text": "#94A3B8",
    "sidebar_active_bg": "#1E293B",
    "sidebar_active_fg": "#F8FAFC",
    "accent": "#3B82F6",
    "accent_hover": "#60A5FA",
    "accent_soft": "#172554",
    "text": "#F1F5F9",
    "text_muted": "#94A3B8",
    "border": "#263244",
    "ok": "#10B981",
    "ok_soft": "#064E3B",
    "warn": "#F59E0B",
    "warn_soft": "#78350F",
    "danger": "#EF4444",
    "danger_soft": "#7F1D1D",
    "log_bg": "#030712",
    "log_fg": "#E2E8F0",
}


def resolve_theme_mode(setting: str) -> str:
    """Resolve ``'system' | 'light' | 'dark'`` into concrete ``'light'`` or ``'dark'``."""
    if setting in {"light", "dark"}:
        return setting
    app = QGuiApplication.instance()
    if app is not None:
        hints = QGuiApplication.styleHints()
        try:
            scheme = hints.colorScheme()
            if scheme == Qt.ColorScheme.Dark:
                return "dark"
            if scheme == Qt.ColorScheme.Light:
                return "light"
        except Exception:
            pass
    return "light"


def build_stylesheet(mode: str) -> str:
    """Generate the complete QSS stylesheet for the active color mode."""
    p = DARK_PALETTE if mode == "dark" else LIGHT_PALETTE
    return f"""
QWidget {{
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
    color: {p['text']};
}}
QMainWindow, QWidget#rootContent {{
    background-color: {p['bg']};
}}
QDialog, QMessageBox {{
    background-color: {p['surface']};
    color: {p['text']};
}}
QMessageBox QLabel {{
    color: {p['text']};
    background-color: transparent;
}}
QFrame#sidebar {{
    background-color: {p['sidebar_bg']};
    border: none;
}}
QLabel#brandTitle {{
    color: #FFFFFF;
    font-size: 20px;
    font-weight: 700;
    letter-spacing: 0.3px;
}}
QLabel#brandSubtitle {{
    color: #64748B;
    font-size: 11px;
}}
QFrame#profileBox {{
    background-color: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(148, 163, 184, 0.22);
    border-radius: 10px;
}}
QFrame#profileBoxActive {{
    background-color: rgba(20, 184, 166, 0.14);
    border: 1px solid rgba(45, 212, 191, 0.55);
    border-radius: 10px;
}}
QLabel#profileLabel {{
    color: #94A3B8;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.6px;
}}
QComboBox#profileCombo {{
    background-color: #1E293B;
    color: #F8FAFC;
    border: 1px solid rgba(148, 163, 184, 0.30);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 12px;
}}
QPushButton#profileManageBtn {{
    background-color: rgba(255, 255, 255, 0.08);
    color: #E2E8F0;
    border: 1px solid rgba(148, 163, 184, 0.30);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 11px;
    font-weight: 600;
}}
QPushButton#profileManageBtn:hover {{
    background-color: rgba(255, 255, 255, 0.15);
}}
QListWidget#navList {{
    background-color: transparent;
    border: none;
    outline: none;
    padding: 4px 8px;
}}
QListWidget#navList::item {{
    color: {p['sidebar_text']};
    padding: 10px 14px;
    border-radius: 8px;
    margin: 2px 0;
    font-size: 13px;
    font-weight: 500;
}}
QListWidget#navList::item:hover {{
    background-color: rgba(255, 255, 255, 0.06);
    color: #FFFFFF;
}}
QListWidget#navList::item:selected {{
    background-color: {p['accent']};
    color: #FFFFFF;
    font-weight: 600;
}}
QFrame#readOnlyBadge {{
    background-color: rgba(16, 185, 129, 0.14);
    border: 1px solid rgba(16, 185, 129, 0.35);
    border-radius: 8px;
}}
QLabel#readOnlyText {{
    color: #34D399;
    font-size: 11px;
    font-weight: 600;
}}
QFrame#card, QFrame#statCard, QFrame#previewPane {{
    background-color: {p['surface']};
    border: 1px solid {p['border']};
    border-radius: 12px;
}}
QLabel#pageTitle {{
    font-size: 22px;
    font-weight: 700;
    color: {p['text']};
}}
QLabel#pageSubtitle {{
    font-size: 13px;
    color: {p['text_muted']};
}}
QLabel#sectionTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {p['text']};
}}
QLabel#statTitle {{
    font-size: 12px;
    font-weight: 600;
    color: {p['text_muted']};
}}
QLabel#statValue {{
    font-size: 24px;
    font-weight: 700;
    color: {p['text']};
}}
QLabel#statSub {{
    font-size: 11px;
    color: {p['text_muted']};
}}
QLabel#badgeOk {{
    background-color: {p['ok_soft']};
    color: {p['ok']};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#badgeWarn {{
    background-color: {p['warn_soft']};
    color: {p['warn']};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#badgeDanger {{
    background-color: {p['danger_soft']};
    color: {p['danger']};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 600;
}}
QPushButton {{
    background-color: {p['surface']};
    color: {p['text']};
    border: 1px solid {p['border']};
    border-radius: 8px;
    padding: 7px 14px;
    font-weight: 500;
}}
QPushButton:hover {{
    background-color: {p['surface_alt']};
}}
QPushButton:disabled {{
    color: {p['text_muted']};
    background-color: {p['surface_alt']};
    border: 1px solid {p['border']};
}}
QPushButton#primaryBtn {{
    background-color: {p['accent']};
    color: #FFFFFF;
    border: none;
    font-weight: 600;
}}
QPushButton#primaryBtn:hover {{
    background-color: {p['accent_hover']};
}}
QPushButton#primaryBtn:disabled {{
    background-color: {p['surface_alt']};
    color: {p['text_muted']};
    border: 1px solid {p['border']};
}}
QPushButton#dangerBtn {{
    background-color: {p['danger']};
    color: #FFFFFF;
    border: none;
    font-weight: 600;
}}
QPushButton#dangerBtn:hover {{
    background-color: #B91C1C;
}}
QPushButton#dangerBtn:disabled {{
    background-color: {'#3B2D30' if mode == 'dark' else '#E8DCDE'};
    color: {'#8E7A7E' if mode == 'dark' else '#9C8A8D'};
    border: 1px solid {'#4E3A3E' if mode == 'dark' else '#D5C5C8'};
}}
QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {p['surface']};
    color: {p['text']};
    border: 1px solid {p['border']};
    border-radius: 8px;
    padding: 6px 10px;
    selection-background-color: {p['accent']};
}}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus {{
    border: 1px solid {p['accent']};
}}
QPlainTextEdit#logConsole {{
    background-color: {p['log_bg']};
    color: {p['log_fg']};
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 12px;
    border: 1px solid {p['border']};
    border-radius: 10px;
    padding: 8px;
}}
QTableView, QTableWidget, QListWidget#panelList {{
    background-color: {p['surface']};
    alternate-background-color: {p['surface_alt']};
    border: 1px solid {p['border']};
    border-radius: 10px;
    gridline-color: {p['border']};
    selection-background-color: {p['accent_soft']};
    selection-color: {p['text']};
}}
QHeaderView::section {{
    background-color: {p['surface_alt']};
    color: {p['text_muted']};
    border: none;
    border-bottom: 1px solid {p['border']};
    padding: 7px 10px;
    font-weight: 600;
    font-size: 12px;
}}
QProgressBar {{
    background-color: {p['surface_alt']};
    border: 1px solid {p['border']};
    border-radius: 7px;
    height: 14px;
    text-align: center;
    font-size: 11px;
    font-weight: 600;
}}
QProgressBar::chunk {{
    background-color: {p['accent']};
    border-radius: 6px;
}}
QTabWidget::pane {{
    border: 1px solid {p['border']};
    border-radius: 10px;
    background-color: {p['surface']};
    top: -1px;
}}
QTabBar::tab {{
    background-color: transparent;
    color: {p['text_muted']};
    padding: 8px 16px;
    font-weight: 600;
    border-bottom: 2px solid transparent;
}}
QTabBar::tab:selected {{
    color: {p['accent']};
    border-bottom: 2px solid {p['accent']};
}}
QGroupBox {{
    border: 1px solid {p['border']};
    border-radius: 10px;
    margin-top: 10px;
    padding-top: 12px;
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: {p['text_muted']};
}}
QCheckBox {{
    spacing: 8px;
}}
"""
