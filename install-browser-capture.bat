@echo off
REM Installs the optional legacy Playwright fallback in Vidpipe's own virtual env.
REM The primary Chrome-extension Level 3 does not need this script.
REM Pass --system-browser to skip the managed Chromium download when Chrome,
REM Chromium or Edge is already installed.
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %ERRORLEVEL% NEQ 0 (
  echo Python launcher not found. Install Python 3.10+ first.
  exit /b 3
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating Vidpipe virtual environment...
  py -3 -m venv .venv || exit /b 1
)

echo Installing the Playwright controller...
".venv\Scripts\python.exe" -m pip install --upgrade pip || exit /b 1
".venv\Scripts\python.exe" -m pip install -e ".[sniffer]" || exit /b 1

if /I "%~1"=="--system-browser" goto verify
echo Installing Playwright Chromium. This is a one-time download...
".venv\Scripts\python.exe" -m playwright install chromium || exit /b 1

:verify
echo.
echo Browser capture installation finished. Restart Vidpipe, then verify:
call vidpipe.bat doctor
if exist "dist\vidpipe\vidpipe.exe" (
  echo.
  echo NOTE: An existing EXE must be rebuilt with build-exe.bat to include Playwright.
)
exit /b %ERRORLEVEL%
