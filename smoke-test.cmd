@echo off
setlocal
title MacRunner Smoke Test
set "PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%PS%" set "PS=powershell.exe"
"%PS%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0smoke-test.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
echo.
if not "%MACRUNNER_NO_PAUSE%"=="1" pause
exit /b %EXITCODE%
