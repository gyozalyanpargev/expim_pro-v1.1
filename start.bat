@echo off
rem EXPIM: start on Windows. Creates .venv on first run, installs packages, opens the browser.
setlocal
cd /d "%~dp0"

set "PY="
python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=python"
if not defined PY py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=py -3"
if not defined PY (
  echo Python 3.10 or newer was not found.
  echo Install it from https://www.python.org and tick "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating .venv ...
  %PY% -m venv .venv || goto :failed
)

echo Installing packages ...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt || goto :failed

echo Starting EXPIM on http://127.0.0.1:8002  (close this window to stop)
start "" cmd /c "timeout /t 3 /nobreak >nul & start http://127.0.0.1:8002"
".venv\Scripts\python.exe" app\main.py
if errorlevel 1 pause
goto :eof

:failed
echo Something went wrong. See the messages above.
pause
exit /b 1
