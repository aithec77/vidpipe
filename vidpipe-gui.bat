@echo off
REM Starts the local UI server and opens the browser. The window must stay
REM open: it is the downloader. Closing it stops the queue.
setlocal
title Vidpipe - local UI
call "%~dp0vidpipe.bat" gui %*
if %ERRORLEVEL% NEQ 0 (
  echo.
  echo Vidpipe exited with code %ERRORLEVEL%.
  pause
)
exit /b %ERRORLEVEL%
