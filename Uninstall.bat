@echo off
cd /d "%~dp0"
python "%~dp0phone_backup.py" --remove-startup
echo Removed from startup. Right-click the tray icon and choose Quit to stop it now.
echo Your backups were not touched.
pause
