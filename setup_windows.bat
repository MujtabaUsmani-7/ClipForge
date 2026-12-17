@echo off
setlocal
cd /d "%~dp0"
echo.
echo ===== ClipForge setup =====
echo.
set PYCMD=
py -3.12 --version >nul 2>&1 && set PYCMD=py -3.12
if "%PYCMD%"=="" ( py -3.11 --version >nul 2>&1 && set PYCMD=py -3.11 )
if "%PYCMD%"=="" (
  echo Python 3.12 was not found on this computer.
  echo.
  echo   1. Go to https://www.python.org/downloads/windows/
  echo   2. Download "Python 3.12" ^(Windows installer 64-bit^)
  echo   3. On the first screen tick "Add python.exe to PATH"
  echo   4. Finish the installation, then double-click setup_windows.bat again.
  echo.
  pause
  exit /b 1
)
echo Using %PYCMD%
if exist venv\Scripts\python.exe (
  venv\Scripts\python.exe --version >nul 2>&1
  if errorlevel 1 (
    echo The old "venv" folder is broken. Rebuilding it...
    rmdir /s /q venv
  )
)
if not exist venv\Scripts\python.exe (
  %PYCMD% -m venv venv
  if errorlevel 1 (
    echo Could not create the virtual environment.
    pause
    exit /b 1
  )
)
call venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo Installing the packages failed. Please send a screenshot of the red text.
  pause
  exit /b 1
)
echo.
echo ===== Checking your installation =====
python selftest.py
echo.
echo Setup finished. Start ClipForge by double-clicking run_windows.bat
pause
