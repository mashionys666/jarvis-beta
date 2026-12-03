@echo off
chcp 65001 >nul
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if exist "%ROOT%\.venv\Scripts\python.exe" (
    "%ROOT%\.venv\Scripts\python.exe" "%ROOT%\app\jarvis_hud.py" %*
) else (
    py -3 "%ROOT%\app\jarvis_hud.py" %*
)
