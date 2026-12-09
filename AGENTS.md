# AGENTS.md — handoff guide for AI assistants and developers

Read this whole file before changing anything. It is the single source of truth for how this
project works, why it works that way, and how to ship an update to the owner's PC.
Update it (and `CHANGELOG.md`) in the same commit as any behaviour change.

## 1. What this is

A Windows background program that copies all files from approved Android phones to an
external drive, sorted by file type, over USB or Wi-Fi, resumable and duplicate-free, with a
local web dashboard and a tray icon. Pure Python standard library + `pystray`/`pillow` (tray only).

## 2. Owner's setup

The owner's machine-specific details (Windows user folder, phone serial, drive letter, install path)
are kept **out of this public repo** in `LOCAL_SETUP.md` inside the install folder on the owner's PC
(git-ignored). Ask the owner for it, or read it if you have access to that folder.

Typical setup: Windows 11, Python 3.12 on PATH, ADB on PATH (from scrcpy), one OnePlus phone,
an external NTFS drive found by its label, program installed in `Documents\My Programs\Phone Backup`
(a plain copy of this repo, not a git clone), started at login via
`HKCU\Software\Microsoft\Windows\CurrentVersion\Run\PhoneBackup` → `pythonw phone_backup.py --no-window`.

The owner prefers **one task at a time with a verification check** before the next step,
and wants the assistant to do as much as possible itself.

## 3. Files

| File | Role |
|---|---|
| `phone_backup.py` | Everything except the dashboard and iPhone transport: config, ADB wrapper, device classes (`AndroidDevice`, `IOSDevice`), phone discovery, Wi-Fi handling, scan, copy/resume, index DB, `KnownCopies`, tray icon, CLI |
| `iphone.py` | iPhone transport on `pymobiledevice3` (AFC): `list_devices()`, `Session` (open/scan/read/sha1). Runs the library's asyncio code on a private loop thread (`call()`) |
| `dashboard.py` | Local HTTP server (127.0.0.1:8765): `GET /`, `GET /api/status`, `POST /api/action` |
| `dashboard.html` | Single-page dashboard (vanilla JS, polls `/api/status` every 1 s, light/dark) |
| `Install.bat` / `Uninstall.bat` | pip install helpers, add/remove startup entry, launch |
| `config.example.json` | Default settings (real `config.json` is created on first run; git-ignored) |
| `tests/fake_adb.py` | Fake `adb` that serves a local folder as a phone |
| `tests/run_tests.py` | End-to-end Android tests (21 checks) |
| `tests/fake_ios.py` | Fake iPhone (folder = media root), selected by `PHONE_BACKUP_FAKE_IOS` |
| `tests/run_ios_tests.py` | End-to-end iPhone tests (17 checks) |

Runtime files (git-ignored, created next to the program unless `PHONE_BACKUP_DATA` is set):
`config.json`, `state.json` (last known Wi-Fi IP per phone), `phone_backup.log` (rotating).

On the backup drive, per phone: `_backup_index.db` (SQLite) and `_incomplete\` (partial `.part` files).

## 4. How it works

**Main loop** (`Engine.run` → `tick()` every `poll_seconds`, in a background thread):
1. Reload `config.json` if its mtime changed.
2. Find the drive by volume label (`find_drive`, Win32 `GetVolumeInformationW`). `dest_override` bypasses this (tests).
3. `present_phones()`: `adb devices` → for each transport, `getprop ro.serialno` gives the **real serial**,
   so a phone is the same phone over USB (`abc12345`) or Wi-Fi (`192.168.x.x:5555`). USB is preferred.
4. For each approved phone that is present: on USB, `prepare_wireless()` once per USB session
   (saves Wi-Fi IP to `state.json`, runs `adb tcpip 5555` if `service.adb.tcp.port` isn't 5555). Then `backup()`.
5. Approved phones not present: `try_wireless()` every 30 s (`adb connect ip:5555`, plus `adb mdns services`
   for Android 11+ wireless debugging).
6. Unknown phones: recorded in `engine.unknown` → dashboard offers "Back up this phone".

**Scan**: one `adb shell` running `find /storage/emulated/0 \( <excludes> \) -prune -o -type f -exec stat -c '%s|%Y|%n' {} +`.
Output = size|mtime|path per line. Paths with invalid UTF-8 are skipped.

**Decide per file** (`backup()`):
- Index has same path + size + mtime → skip.
- Index has same path, different size/mtime → file changed on phone → recopy **over the same destination**.
- Index has another entry with same name + size + mtime → moved/duplicated on phone → record it pointing to the existing destination, no copy.
- Otherwise `choose_dest()`: `<Category>\[YYYY\MM\]<safe name>`; on name clash add ` (2)`, ` (3)`…; if a file already exists there with the same size and isn't in the index (index lost), adopt it.

**Speed** (1.2.1): the index commits every 50 files / 3 s with `PRAGMA synchronous=NORMAL` (was 3 synced
commits per file — the main cost on a USB hard drive); only files > 16 MiB (`RESUME_MIN`) get a `partial`
row before copying (small files simply restart); `.part` writes use an 8 MiB buffer. A crash loses at most
the last uncommitted rows; those files are re-adopted by `choose_dest` (same name + size), never duplicated.

**Copy + resume** (`copy_one()`):
- Stream via `adb exec-out "dd if='<path>' bs=1048576 skip=<k> 2>/dev/null"` into `_incomplete\<sha1(path)[:24]>.part`.
- On resume, the `.part` is truncated down to a 1 MiB boundary and `dd skip=k` continues from there.
- `partial` table stores the source size/mtime; if the source changed, the `.part` is discarded.
- Resumed files are verified with `md5sum` on the phone vs local MD5.
- Complete → `os.replace` into place, set mtime to the phone's, write index row.
- Returns `ok` / `gone` (device disappeared → stop this pass, resume later) / `failed` / `stopped` (pause/quit).

**iPhones** (`IOSDevice` + `iphone.py`):
- Found with `pymobiledevice3.usbmux.list_devices()` through Apple Mobile Device Service (installed by the
  **Apple Devices** app / iTunes). USB preferred over Network. Serial = UDID.
- First contact opens lockdown with `autopair=True` → phone shows **Trust This Computer** (must be unlocked).
  Until then `NeedsTrust` → status "unlock the iPhone and tap Trust"; retried every 15 s.
- `auto_name: {"iphone": "<name>"}` approves the first new iPhone with that folder name, then removes the key.
- On a USB pass, `set_enable_wifi_connections(True)` once per USB session → the phone later appears as
  `Network` on the same Wi-Fi (no IP handling needed).
- Scan: AFC walk of `iphone_folders` (default `/DCIM`), skipping dot-names and `iphone_skip_ext` (`.AAE`).
  `remote` = AFC path like `/DCIM/100APPLE/IMG_0001.HEIC`; same index, categories and `.part` naming as Android.
- Copy is pipelined (AFC multiplexes requests on one connection):
  - small files (≤ 16 MiB): `IOSDevice.hint()` is called with the next ~30 files of the pass and fetches up to
    24 files / 160 MiB ahead in the background (`Session.fetch` → Future); `IOSPrefetched` hands them over.
  - big files: `IOSStream` reads 16 MiB windows, 3 in flight, each window = parallel 4 MiB `pread`s,
    starting at the 1 MiB-aligned resume offset.
  Resumed files verified with the phone's own SHA-1 (`get_file_hash`). Disconnect → failed future → short
  file → `alive()` false → `gone` → resumes next time.
- **Already on the drive** (`KnownCopies`, iPhone only): before copying a new file, folders in
  `iphone_skip_if_found_in` (relative = on the backup drive, e.g. `iphone` = `D:\iphone`) are checked. Match =
  same size + same SHA-1 of first and last 1 MiB (hashed on the phone), **or** same name ignoring `-2`/` (2)`
  suffixes + same category + mtime within 2 s (catches LocalSend re-encodes). Matches are recorded in the
  `elsewhere` table and never copied; those folders are only read, never changed.

**WhatsApp archive** (`archive_whatsapp`, Android only, `whatsapp_archive`): runs at the end of every backup pass
(also after a disconnect). For indexed files under `Android/media/com.whatsapp/WhatsApp/` it hard links the sorted
copy into `<phone>\WhatsApp\`: media keeps its path; `Databases\` and `Backups\` go to `History\<file date>[ (n)]\`.
Works because updates use `os.replace`, so older links keep the old content. Never write into a backed-up file
in place. The databases stay encrypted; never put the owner's 64-digit key in this repo.

**WhatsApp viewer** (`whatsapp_viewer.py`, run by `View WhatsApp.bat`, which installs the pinned exporter once):
reads `History\*\Databases\msgstore.db.crypt15`, writes `<phone>\WhatsApp Viewer\` (it may rewrite files there only),
deletes the decrypted `msgstore.db` afterwards. Increment databases are not read. Test: `tests/run_viewer_tests.py`.

**Index DB** (`_backup_index.db`, per phone):
```
files(remote PK, name, size, mtime, dest, dest_key, copied_at)   -- dest is RELATIVE to the phone folder
partial(remote PK, size, mtime)
elsewhere(remote PK, size, mtime, path, how, found_at)   -- iPhone files already on the drive elsewhere
```
`dest` is relative on purpose: the drive letter can change. `dest_key` = lower-case dest (Windows is case-insensitive).

**Dashboard**: `Dashboard.status()` reads live `Engine` fields (`status`, `progress`, `recent`, `errors`,
`present_info`, `unknown`, `drive_root`, `bytes_written`) + per-phone stats from the index (cached 8 s) +
last 80 log lines. Actions: `pause`, `resume`, `backup_now`, `open_folder`, `open_log`, `add_phone`,
`rename_phone`, `remove_phone`, `save_settings`. POSTs with a foreign `Origin` are rejected (403).
Opened as an Edge app window (`msedge --app=`), falling back to the default browser.

**Single instance**: Windows mutex `PhoneBackupSingleInstance`. Launching again just opens the dashboard.

## 5. Rules — don't break these

1. **Never delete or modify files on the phone.** This is a copy-only tool.
2. **Never delete files on the backup drive** except `.part` files in `_incomplete\`.
3. Keep `dest` in the index **relative**, and keep the index schema backward compatible
   (add columns with defaults / new tables; never rename or drop). Existing backups depend on it.
4. Keep the `.part` naming (`sha1(remote)[:24]`) and the 1 MiB `BLOCK`, or old partial files won't resume.
5. The engine runs in a background thread; the dashboard reads engine fields from HTTP threads.
   Only replace whole objects or update simple values — don't add long locks around the copy loop.
6. All subprocesses use `creationflags=NO_WINDOW` (no console windows flashing under `pythonw`).
7. Dashboard binds to `127.0.0.1` only.
8. No new runtime dependencies beyond `pystray`, `pillow` and `pymobiledevice3` (pinned `==11.70.0`; its API is async and changes between versions — re-test before bumping) unless clearly necessary; if added, update `Install.bat`.
10. iPhone code must never break Android backups: `iphone` import is optional and every iPhone call is wrapped.
9. Run `python3 tests/run_tests.py` before shipping; add a test for any new behaviour.

## 6. Testing

```
python3 tests/run_tests.py        # Android (fake adb)
python3 tests/run_ios_tests.py    # iPhone (fake AFC; also needs fake_adb for the Android side)
```
Speed check: `tests/fake_ios.py` can simulate USB with `PHONE_BACKUP_FAKE_IOS_LATENCY` (s per request) and
`PHONE_BACKUP_FAKE_IOS_MBPS` (shared link speed).

Uses a temp folder, `PHONE_BACKUP_DATA` (so the real config is never touched), `PHONE_BACKUP_PORT=8799`,
and `tests/fake_adb.py` (serial `FAKE123`). Needs `sh`, `find`, `stat`, `dd`, `md5sum` → Linux/macOS/WSL/Git Bash.
Windows-only parts (drive-label lookup, tray, startup registry, Edge window) are not covered — check them on the PC.

Manual run without tray: `python phone_backup.py --console`. One pass: `python phone_backup.py --once`.

## 7. Shipping an update to the owner's PC

1. Change code, run tests, update `AGENTS.md` / `CHANGELOG.md`, commit & push.
2. Copy the changed files into the install folder (see `LOCAL_SETUP.md`) — **don't overwrite `config.json`**.
3. Owner: right-click tray icon → **Quit**, then double-click **Install.bat** (safe to re-run any time).
   An in-progress copy resumes afterwards.
4. Verify: dashboard opens and the log shows `Phone Backup started.` with no errors.

## 8. Known limitations

- iPhone: only the camera roll is reachable (Apple's rule). With iCloud Photos + "Optimize iPhone Storage",
  only small previews are on the phone. Edited photos come as the original (edits live in PhotoData).
- iPhone Wi-Fi needs Apple Mobile Device Service to see the phone on the network; phone usually must be unlocked or charging.

- Wi-Fi ADB (`tcpip 5555`) is turned off by Android on reboot → needs one USB connection afterwards.
- If the phone's IP changes while unplugged, Wi-Fi reconnect relies on `adb mdns` (only if Wireless debugging is on).
- A stalled Wi-Fi transfer waits for adb's own timeout before resuming.
- Files whose names aren't valid UTF-8 are skipped.
- Deleting files from the backup does not make them copy again (by design: "no duplicates").

## 9. Roadmap / ideas

- iPhone: optional HEIC→JPG / HEVC→H.264 conversion; files from apps with File Sharing (house_arrest);
  edited photos (`/PhotoData/Mutations`). iCloud mode (download from iCloud Photos).
- Android speed: batch small files through one `adb exec-out tar -cf -` stream instead of one `dd` per file.
- Duplicate detection by content hash across phones.
- Option to free up space on the phone after verified backup (would need explicit owner approval — see rule 1).
- Scheduled "quiet hours", bandwidth limit for Wi-Fi.
- Package as a single `.exe` (PyInstaller) so Python isn't required.
