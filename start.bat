@echo off
setlocal

rem ============================================================
rem  canon-replay one-click launcher (Windows)
rem  Double-click this file. First run installs deps + builds UI.
rem  All Chinese messages are printed by start.py (UTF-8 safe).
rem  Keep this file ASCII-only: cmd reads .bat with the system
rem  code page (GBK on zh_CN), so non-ASCII here can garble.
rem ============================================================

cd /d "%~dp0"

rem Prefer a project venv, then WorkBuddy managed venv, then PATH python.
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY if exist "venv\Scripts\python.exe" set "PY=venv\Scripts\python.exe"
if not defined PY if exist "%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe" set "PY=%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not defined PY (
  for %%P in (python.exe) do (
    if not defined PY if exist "%%~$PATH:P" set "PY=%%~$PATH:P"
  )
)

if not defined PY (
  echo.
  echo   [X] Python not found.
  echo       Install Python 3.10+ and check "Add to PATH", then re-run.
  echo       https://www.python.org/downloads/
  echo.
  pause
  exit /b 1
)

echo.
echo   Starting canon-replay ...
echo.

"%PY%" "%~dp0start.py"
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
  echo.
  echo   [X] Launcher exited with code %RC%. See hints above.
  echo.
  pause
)

endlocal
