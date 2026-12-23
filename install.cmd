@echo off
setlocal
title MacRunner Setup
set "PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%PS%" set "PS=powershell.exe"
"%PS%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
echo.
if not "%EXITCODE%"=="0" (
  echo MacRunner setup did not finish. Read the message above.
) else (
  echo MacRunner setup finished.
)
if not "%MACRUNNER_NO_PAUSE%"=="1" pause
exit /b %EXITCODE%
