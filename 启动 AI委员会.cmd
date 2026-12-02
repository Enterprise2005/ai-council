@echo off
setlocal
cd /d "%~dp0"
python -X utf8 -B app.py
if errorlevel 1 (
  echo.
  echo Startup failed. Please copy the error above.
  pause
)
endlocal
