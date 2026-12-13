@echo off
rem One-time setup on a new Windows machine. Double-click it or run: setup.bat
setlocal
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && py -3 -c "import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] <= (3,13) else 1)" >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && python -c "import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] <= (3,13) else 1)" >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python 3.11, 3.12 or 3.13 is required. Install it from https://www.python.org/downloads/
  echo and tick "Add python.exe to PATH" in the installer, then run setup.bat again.
  pause
  exit /b 1
)

if not exist "venv\Scripts\python.exe" (
  echo Creating virtual environment...
  %PY% -m venv venv || goto :error
)

echo Installing Python packages...
"venv\Scripts\python.exe" -m pip install --upgrade pip >nul
"venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :error

if not exist ".env" (
  copy ".env.example" ".env" >nul
  echo.
  echo Created .env from .env.example. Opening it now: paste your DATABASE_URL, save, then close Notepad.
  notepad ".env"
)

echo.
"venv\Scripts\python.exe" scripts\check_setup.py --browser
echo.
echo To scrape later, run: venv\Scripts\python -m scraper.orchestrator
pause
exit /b 0

:error
echo Setup failed. Scroll up for the error.
pause
exit /b 1
