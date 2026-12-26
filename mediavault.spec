# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir build specification for MediaVault."""

from pathlib import Path

block_cipher = None
project_root = Path(SPECPATH)
bin_dir = project_root / "bin"

# Note: Portable external binaries in .\bin (exiftool.exe, exiftool_files/, ffprobe.exe, ffmpeg.exe)
# are mirrored once into dist\MediaVault\bin\ by build.bat instead of being duplicated inside _internal\.
datas = [
    (str(project_root / "assets"), "assets"),
]

hiddenimports = [
    "blake3",
    "pillow_heif",
    "piexif",
    "imagehash",
    "pywt",
    "scipy",
    "numpy",
    "keyring",
    "keyring.backends",
    "keyring.backends.Windows",
    "win32ctypes",
    "win32ctypes.core",
    "google.genai",
    "google.genai.types",
    "send2trash",
]

a = Analysis(
    [str(project_root / "src" / "main.py")],
    pathex=[str(project_root)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "pandas", "PySide6.QtWebEngine", "PySide6.QtWebEngineCore"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MediaVault",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(project_root / "assets" / "mediavault.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MediaVault",
)
