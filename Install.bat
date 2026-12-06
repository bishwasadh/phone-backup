@echo off
cd /d "%~dp0"
echo Installing Phone Backup...
python -m pip install --user --quiet pystray pillow
if errorlevel 1 (echo Could not install helpers - check internet & pause & exit /b 1)
python "%~dp0phone_backup.py" --install-startup
start "" pythonw "%~dp0phone_backup.py"
echo.
echo Done! Look for the blue phone icon near the clock (it may be under the ^ arrow).
pause
