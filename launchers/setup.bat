@echo off
rem Console-only troubleshooting entry, for use from an existing terminal.
setlocal
set JARVIS_BOOTSTRAP_HEADLESS=1
py -3 "%~dp0bootstrap.py" all
exit /b %errorlevel%
