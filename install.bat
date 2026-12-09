@echo off
REM ==============================================================================
REM  MISS MINUTES & JARVIS AI DESKTOP ASSISTANT - 1-CLICK SETUP SCRIPT
REM  Phase 8: Production Consolidation & Integration
REM ==============================================================================

echo.
echo ==================================================================
echo   🕒 WELCOME TO MISS MINUTES & JARVIS AI ASSISTANT SETUP 🕒
echo ==================================================================
echo.

REM Prefer a real per-user Python installation over the blocked WindowsApps alias.
set "PYTHON_EXE="
if exist "%~dp0.venv\Scripts\python.exe" set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
if not defined PYTHON_EXE if exist "%LocalAppData%\Programs\Python\Python314\python.exe" set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python314\python.exe"
if not defined PYTHON_EXE if exist "%LocalAppData%\Programs\Python\Python313\python.exe" set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python313\python.exe"
if not defined PYTHON_EXE (
    for /f "delims=" %%i in ('where python 2^>nul') do (
        echo %%i | findstr /i /c:"WindowsApps" >nul
        if errorlevel 1 if not defined PYTHON_EXE set "PYTHON_EXE=%%i"
    )
)
if not defined PYTHON_EXE (
    echo [ERROR] Python is not installed or not in your PATH.
    echo Please install Python 3.10+ from https://www.python.org/
    pause
    exit /b 1
)

echo [OK] Python detected:
"%PYTHON_EXE%" --version

if not exist ".venv" (
    echo [*] Creating isolated virtual environment (.venv)...
    "%PYTHON_EXE%" -m venv .venv
) else (
    echo [OK] Existing virtual environment found.
)

echo [*] Activating environment...
call .venv\Scripts\activate.bat

echo [*] Upgrading pip...
python -m pip install --upgrade pip

echo [*] Installing production dependencies from requirements.txt...
pip install -r requirements.txt

echo.
echo [*] Running automated self-diagnostics...
python main.py --diagnostics

echo.
echo ==================================================================
echo   [+] MISS MINUTES & JARVIS SETUP COMPLETED SUCCESSFULLY!
echo ==================================================================
echo.
echo How to launch:
echo   1. Desktop 1-Click:  Double-click "launch_miss_minutes.bat"
echo   2. Command Line:     python main.py
echo   3. Diagnostics:      python main.py --diagnostics
echo   4. Jarvis Dev Mode:  python main.py --jarvis
echo.
pause
