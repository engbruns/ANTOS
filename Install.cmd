@echo off
setlocal
set "antosPython=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%antosPython%" (
    "%antosPython%" -X utf8 -B "%~dp0install.py" %*
    exit /b
)
where py.exe >nul 2>nul
if not errorlevel 1 (
    py.exe -3 -X utf8 -B "%~dp0install.py" %*
    exit /b
)
where python.exe >nul 2>nul
if not errorlevel 1 (
    python.exe -X utf8 -B "%~dp0install.py" %*
    exit /b
)
echo Python 3.11 or newer is required. Use the bundled Codex runtime or pass its path to Install.ps1. 1>&2
exit /b 1
