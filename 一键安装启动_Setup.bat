@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "VENV_PY=.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import sys; sys.exit(sys.version_info[:2] < (3,10))" >nul 2>&1
    if not errorlevel 1 goto dependencies
)
py -3 -c "import sys; sys.exit(sys.version_info[:2] < (3,10))" >nul 2>&1
if not errorlevel 1 goto launcher
set "PYTHON_EXE="
for /f "delims=" %%P in ('where.exe python.exe python3.exe 2^>nul ^| findstr.exe /i /v /c:"WindowsApps"') do (
    if not defined PYTHON_EXE (
        set "CANDIDATE=%%P"
        call :check_candidate
    )
)
if defined PYTHON_EXE goto executable
echo 请安装 Python 3.10 或更高版本，然后重新运行安装程序。
echo Please install Python 3.10 or later, then run Setup again.
start "" "https://www.python.org/downloads/"
goto failed

:check_candidate
"%CANDIDATE%" -c "import sys; sys.exit(sys.version_info[:2] < (3,10))" >nul 2>&1
if not errorlevel 1 set "PYTHON_EXE=%CANDIDATE%"
exit /b 0

:launcher
py -3 -m venv .venv || goto failed
goto dependencies

:executable
"%PYTHON_EXE%" -m venv .venv || goto failed

:dependencies
"%VENV_PY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo 重试清华镜像 / Retrying with the Tsinghua mirror...
    "%VENV_PY%" -m pip install --index-url https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt || goto failed
)
"%VENV_PY%" jarvis_ctl.py install || goto failed
popd
exit /b 0

:failed
echo 安装未完成 / Setup did not complete.
pause
popd
exit /b 1
