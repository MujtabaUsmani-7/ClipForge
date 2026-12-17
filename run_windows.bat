@echo off
cd /d "%~dp0"
if not exist venv\Scripts\activate.bat (
  echo ClipForge is not set up yet. Please double-click setup_windows.bat first.
  pause
  exit /b 1
)
call venv\Scripts\activate.bat
python app.py
echo.
echo ClipForge has stopped.
pause
