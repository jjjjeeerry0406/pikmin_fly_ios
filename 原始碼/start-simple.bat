@echo off
setlocal
cd /d "%~dp0"
set "PY=%~dp0runtime\python.exe"
if exist "%PY%" goto :run
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist ".venv\.ready" (
  echo First run: installing required packages, this may take a few minutes...
  if not exist "%PY%" python -m venv .venv || goto :fail
  "%PY%" -m pip install --prefer-binary -r requirements-build.txt || goto :fail
  type nul > ".venv\.ready"
)
:run
"%PY%" -m app.desktop --simple %*
if errorlevel 1 goto :fail
exit /b 0
:fail
echo.
echo Failed to start. See the messages above.
pause
exit /b 1
