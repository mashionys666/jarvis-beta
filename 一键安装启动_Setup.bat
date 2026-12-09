@echo off
if "%JARVIS_BOOTSTRAP_HEADLESS%"=="1" goto headless
wscript.exe //B "%~dp0scripts\launch_bootstrap_hidden.vbs"
exit /b %errorlevel%

:headless
powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -File "%~dp0scripts\windows_bootstrap.ps1"
exit /b %errorlevel%
