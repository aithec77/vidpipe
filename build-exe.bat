@echo off
REM Builds a standalone Windows executable with PyInstaller.
REM ffmpeg/ffprobe are NOT bundled here: shipping them raises licensing and
REM size questions that belong to whoever distributes the build. Vidpipe finds
REM them on PATH, next to the exe, or via VIDPIPE_FFMPEG / VIDPIPE_FFPROBE.
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %ERRORLEVEL% NEQ 0 (
  echo Python launcher not found. Install Python 3.10+ from python.org.
  exit /b 3
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating build virtual environment...
  py -3 -m venv .venv || exit /b 1
)

".venv\Scripts\python.exe" -m pip install --upgrade pip pyinstaller || exit /b 1
REM The primary Level 3 is the unpacked Chrome extension and needs no Python
REM browser package. Playwright remains an optional legacy fallback.
".venv\Scripts\python.exe" -m pip install -e . || exit /b 1

".venv\Scripts\pyinstaller.exe" --noconfirm --clean ^
  --name vidpipe ^
  --console ^
  --collect-data vidpipe ^
  --add-data "vidpipe\ui;vidpipe\ui" ^
  vidpipe\__main__.py || exit /b 1

xcopy /E /I /Y "browser-extension" "dist\vidpipe\browser-extension" >nul || exit /b 1

echo.
echo Built dist\vidpipe\vidpipe.exe
echo Chrome extension copied to dist\vidpipe\browser-extension
echo Run "vidpipe.bat doctor" to verify ffmpeg and yt-dlp.
exit /b 0
