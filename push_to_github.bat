@echo off
cd /d "%~dp0"
where git >nul 2>&1 || (echo Git is not installed. Get it from https://git-scm.com/download/win & pause & exit /b 1)
if not exist .git (
  git init -b main
  git remote add origin https://github.com/bishwasadh/phone-backup.git
)
git add -A
git commit -m "Update Phone Backup"
git push -u origin main
echo.
echo Done. See https://github.com/bishwasadh/phone-backup
pause
