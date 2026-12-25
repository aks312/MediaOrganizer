@echo off
setlocal enabledelayedexpansion

echo ================================================================
echo   MediaVault Windows Build Script (PyInstaller --onedir + ZIP)
echo ================================================================

cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python 3.12+ was not found on PATH.
    exit /b 1
)

python -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo [ERROR] PyInstaller is not installed. Run: python -m pip install -r requirements-dev.txt
    exit /b 1
)

echo [1/4] Checking bundled binaries in .\bin ...
if not exist "bin\exiftool.exe" (
    echo [WARN] bin\exiftool.exe not found. Built app will fall back to Pillow/piexif unless installed on target PATH.
)
if not exist "bin\ffprobe.exe" (
    echo [WARN] bin\ffprobe.exe not found. Video stream metadata requires ffprobe.exe in bin\ or PATH.
)

echo [2/4] Running pytest suite sanity check ...
python -m pytest -q
if errorlevel 1 (
    echo [ERROR] Tests failed. Aborting build.
    exit /b 1
)

echo [3/4] Running PyInstaller --onedir build ...
if exist "build\mediavault" (
    attrib -R "build\mediavault\*.*" /S /D >nul 2>nul
    rmdir /S /Q "build\mediavault" >nul 2>nul
)
if exist "dist\MediaVault" (
    attrib -R "dist\MediaVault\*.*" /S /D >nul 2>nul
    attrib -R "dist\MediaVault" >nul 2>nul
    rmdir /S /Q "dist\MediaVault" >nul 2>nul
)
python -m PyInstaller --noconfirm mediavault.spec
if errorlevel 1 (
    echo [ERROR] PyInstaller build failed.
    exit /b 1
)

REM Ensure bin/ folder (including exiftool_files/) is mirrored next to MediaVault.exe
if not exist "dist\MediaVault\bin" mkdir "dist\MediaVault\bin"
if exist "bin\exiftool.exe" copy /Y "bin\exiftool.exe" "dist\MediaVault\bin\" >nul
if exist "bin\exiftool_files" xcopy /E /I /Y "bin\exiftool_files" "dist\MediaVault\bin\exiftool_files\" >nul
if exist "dist\MediaVault\bin\exiftool_files" attrib -R "dist\MediaVault\bin\exiftool_files\*.*" /S /D >nul 2>nul
if exist "bin\ffprobe.exe" copy /Y "bin\ffprobe.exe" "dist\MediaVault\bin\" >nul
if exist "bin\ffmpeg.exe" copy /Y "bin\ffmpeg.exe" "dist\MediaVault\bin\" >nul

echo [4/4] Packaging portable ZIP archive ...
if not exist "release" mkdir "release"
set "ZIP_PATH=%~dp0release\MediaVault-portable-win64.zip"
if exist "%ZIP_PATH%" del /Q "%ZIP_PATH%"
python -c "import pathlib,time,zipfile; s=pathlib.Path(r'dist\MediaVault'); d=pathlib.Path(r'%ZIP_PATH%'); z=zipfile.ZipFile(d,'w',zipfile.ZIP_DEFLATED,compresslevel=6); fs=sorted(p for p in s.rglob('*') if p.is_file()); exec('for p in fs:\n for a in range(6):\n  try:\n   z.write(p,p.relative_to(s)); break\n  except PermissionError:\n   if a==5: raise\n   time.sleep(0.5)'); z.close(); print(f'ZIP_OK: {len(fs)} files, {d.stat().st_size/(1024*1024):.1f} MiB')"
if errorlevel 1 (
    echo [ERROR] Failed to create portable ZIP archive.
    exit /b 1
)

echo.
echo [DONE] Build outputs:
echo   - Folder bundle : dist\MediaVault\MediaVault.exe
echo   - Portable ZIP  : release\MediaVault-portable-win64.zip
echo.
echo Next step (optional): compile installer.iss with Inno Setup 6 to create MediaVault-Setup.exe.
endlocal
