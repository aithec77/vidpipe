@echo off
REM Vidpipe CLI launcher. This entry point is never removed: the GUI is a skin
REM over the same library, so scripts and power users keep working.
setlocal
set "HERE=%~dp0"

REM A Russian or emoji video title is UTF-8. Without these lines the
REM console code page (cp866/cp1251) can neither decode nor print it, and
REM the run dies with UnicodeDecodeError after the download has finished.
chcp 65001 >nul 2>nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8:replace"

REM 1) bundled runtime produced by build-exe.bat
if exist "%HERE%dist\vidpipe\vidpipe.exe" (
  "%HERE%dist\vidpipe\vidpipe.exe" %*
  exit /b %ERRORLEVEL%
)

REM 2) local virtual environment
if exist "%HERE%.venv\Scripts\python.exe" (
  "%HERE%.venv\Scripts\python.exe" -m vidpipe %*
  exit /b %ERRORLEVEL%
)

REM 3) system Python
where py >nul 2>nul
if %ERRORLEVEL%==0 (
  py -3 -m vidpipe %*
  exit /b %ERRORLEVEL%
)
where python >nul 2>nul
if %ERRORLEVEL%==0 (
  python -m vidpipe %*
  exit /b %ERRORLEVEL%
)

echo Python 3.10+ was not found. Install it from python.org, or build the
echo standalone executable with build-exe.bat.
exit /b 3
