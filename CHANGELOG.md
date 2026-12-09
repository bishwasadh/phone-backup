# Changelog

## 1.4.0 — 2026-12-07
- **WhatsApp viewer** (`View WhatsApp.bat`): turns an archived chat backup into offline web pages using
  `whatsapp-chat-exporter==0.13.1` and the owner's 64-digit key (asked each time, never saved).

## 1.3.0 — 2026-12-07
- **WhatsApp archive** (Android): `<phone>\WhatsApp\` keeps WhatsApp's media layout and a dated history of its
  databases. Built from the sorted copies with hard links; nothing is removed. Setting: `whatsapp_archive`.

## 1.2.1 — 2026-12-06
- Faster: index saved every 50 files / 3 s instead of 3 synced writes per file (big win on USB hard drives);
  resume records only for files over 16 MiB; 8 MiB write buffer.
- iPhone: photos prefetched in the background (up to 24 files / 160 MiB ahead); big files read in parallel
  16 MiB windows. Simulated 40 MB/s link: 27.9 → 38.2 MB/s.
- Fake iPhone can simulate USB latency/bandwidth for speed tests.

## 1.2.0 — 2026-12-06
- **iPhone support** (USB first, Wi-Fi second) via `pymobiledevice3`: camera roll sorted like Android,
  exact resume (SHA-1 verified), auto-approval with a preset folder name (`auto_name`).
- **Skip files already on the drive** (`iphone_skip_if_found_in`), e.g. videos sent earlier with LocalSend:
  matched by content (size + first/last 1 MiB) or by name + date; recorded in a new `elsewhere` table.
- Device layer (`AndroidDevice` / `IOSDevice`) so both phone types share the same copy/index code.
- Dashboard: iPhone setup hints, "tap Trust" status, count of skipped files.
- Tests: fake iPhone + 17 new checks.

## 1.1.0 — 2026-12-06
- Dashboard: live progress, speed, time left, phones with per-type totals, recent files, settings, log, pause/resume, back up now, add/rename/remove phone.
- Tray icon opens the dashboard; Windows startup runs silently (`--no-window`).
- `PHONE_BACKUP_DATA` / `PHONE_BACKUP_PORT` env vars (used by tests).
- Automated end-to-end tests with a fake phone.

## 1.0.0 — 2026-12-05
- Automatic USB + Wi-Fi backup of Android internal storage, sorted by file type.
- Exact resume of interrupted files (1 MiB granularity, MD5-verified).
- Duplicate-free index per phone; moved files detected; drive found by label.
