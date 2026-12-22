@echo off
setlocal
title Uninstall MacRunner
cd /d "%TEMP%" 2>nul
if errorlevel 1 cd /d "%SystemRoot%"
set "PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%PS%" set "PS=powershell.exe"
"%PS%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
echo.
if not "%EXITCODE%"=="0" (
  echo MacRunner uninstall did not finish. Read the message above.
  if not "%MACRUNNER_NO_PAUSE%"=="1" pause
)
exit /b %EXITCODE%
