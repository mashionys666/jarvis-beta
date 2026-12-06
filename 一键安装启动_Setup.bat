@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -File "%~dp0scripts\windows_bootstrap.ps1"
exit /b %errorlevel%
