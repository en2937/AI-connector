@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B -m ai_connector.setup_gui --check >nul 2>&1
    if not errorlevel 1 goto run
)
where uv >nul 2>&1
if errorlevel 1 (
    echo uv is not installed. See README.md ^> Windows Setup.
    pause
    exit /b 1
)
echo A local virtual environment is required. This may download Python and project dependencies.
echo It will not install Agent apps, configure Feishu, or start the gateway.
choice /c YN /m "Create or repair the project virtual environment now"
if errorlevel 2 exit /b 2
uv sync --locked --no-dev
if errorlevel 1 (
    echo Installation failed. Resolve the error above and run setup.cmd again.
    pause
    exit /b 1
)
:run
".venv\Scripts\python.exe" -B -m ai_connector.setup_gui %*
if errorlevel 1 pause
