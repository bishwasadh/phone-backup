# Changelog

## 1.1.0 — 2026-12-06
- Dashboard: live progress, speed, time left, phones with per-type totals, recent files, settings, log, pause/resume, back up now, add/rename/remove phone.
- Tray icon opens the dashboard; Windows startup runs silently (`--no-window`).
- `PHONE_BACKUP_DATA` / `PHONE_BACKUP_PORT` env vars (used by tests).
- Automated end-to-end tests with a fake phone.

## 1.0.0 — 2026-12-05
- Automatic USB + Wi-Fi backup of Android internal storage, sorted by file type.
- Exact resume of interrupted files (1 MiB granularity, MD5-verified).
- Duplicate-free index per phone; moved files detected; drive found by label.
