@echo off
cd /d "%~dp0"
echo Installing Phone Backup...
python -m pip install --user --quiet pystray pillow
if errorlevel 1 (echo Could not install helpers - check internet & pause & exit /b 1)
echo Installing iPhone support (pymobiledevice3)...
python -m pip install --user --quiet "pymobiledevice3==11.70.0"
if errorlevel 1 echo WARNING: iPhone support could not be installed. Android backups still work.
python "%~dp0phone_backup.py" --install-startup
start "" pythonw "%~dp0phone_backup.py"
echo.
echo Done! Look for the blue phone icon near the clock (it may be under the ^ arrow).
echo For iPhones, also install the free "Apple Devices" app from the Microsoft Store.
pause
