@echo off
rem CB-Monitor launcher: prepares the environment on first run, then starts the server.
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [1/2] Creating virtual environment...
  python -m venv .venv || goto :error
  echo [2/2] Installing dependencies...
  ".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt || goto :error
)
if not exist ".env" copy ".env.example" ".env" >nul

".venv\Scripts\python.exe" -m cbmonitor serve %*
goto :eof

:error
echo.
echo Setup failed. Make sure Python 3.11 or newer is installed and available as "python".
pause
exit /b 1
