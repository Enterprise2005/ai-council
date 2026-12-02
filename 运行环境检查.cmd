@echo off
setlocal
cd /d "%~dp0"
python app.py --doctor
echo.
pause
endlocal
