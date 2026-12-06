# Phone Backup

Automatically copies everything from your Android phone (and the camera roll of your iPhone) to an external drive on a Windows PC,
sorted into folders by file type — over a USB cable (no internet needed) or over Wi-Fi.

```
D:\Phone Backups\
└── OnePlus Nord\
    ├── Pictures\    jpg, png, heic, webp, dng …
    ├── Videos\      mp4, mkv, mov, 3gp …
    ├── Audio\       mp3, m4a, opus, wav …
    ├── Documents\   pdf, docx, xlsx, txt …
    ├── Archives\    zip, rar, 7z …
    ├── Apps\        apk …
    └── Other\       everything else
```

## Features

- **Automatic** — starts copying as soon as an approved phone is plugged in, and every 10 minutes while connected.
- **USB or Wi-Fi** — USB works fully offline. Wi-Fi works when phone and PC are on the same network.
- **Resumes exactly** — unplug mid-file and it continues from the same spot later (even if it reconnects over Wi-Fi instead of USB). Resumed files are checksum-verified.
- **No duplicates** — every copied file is recorded; moved or re-saved files on the phone are not copied again.
- **One folder per phone** — only phones you approve are backed up.
- **Finds the drive by name**, so a changing drive letter doesn't matter.
- **Dashboard** — live progress, speed, time left, per-phone totals, recent files, settings and log.
- **Tray icon** — pause/resume, back up now, open folder, quit.

## Requirements

- Windows 10/11 with **Python 3.10+** (`python` on PATH)
- **ADB** on PATH (e.g. from [scrcpy](https://github.com/Genymobile/scrcpy) or Android platform-tools)
- Phone: **Developer options → USB debugging** on, and "Allow" tapped for this PC
- External drive (default name `EAGET`, change it in Settings)

## Install

1. Download this repo (Code → Download ZIP) and unzip it somewhere permanent, e.g. `Documents\My Programs\Phone Backup`.
2. Double-click **Install.bat**. It installs two helpers (`pystray`, `pillow`), adds the program to Windows startup, and opens the dashboard.
3. Plug in your phone. If it's new, the dashboard asks for a folder name → **Back up this phone**.

To remove it from startup: **Uninstall.bat** (backups are never deleted).

## Using it

| Where | What |
|---|---|
| Tray icon (double-click) | Opens the dashboard |
| Tray icon (right-click) | Open backup folder · Back up now · Pause · Add connected phone · Settings · Log · Quit |
| Dashboard | Everything above, plus live progress, per-type totals (click to open the folder), rename/remove phone, settings, log |

The dashboard is at <http://127.0.0.1:8765> and only reachable from this PC.

### Wi-Fi backups
The first time a phone is plugged in by cable, the program turns on ADB-over-Wi-Fi (port 5555) and remembers
the phone's IP. After that, it connects over Wi-Fi whenever the cable is unplugged. Android turns this off
when the phone restarts — plug it in by cable once and it's back. Only PCs you've already approved on the
phone can connect.

### iPhones
1. Install the free **Apple Devices** app from the Microsoft Store (it provides the driver), and run **Install.bat** again.
2. Plug the iPhone in by cable, unlock it and tap **Trust**.
3. It appears on the dashboard like any phone (or is added automatically if `auto_name` is set).

Only the camera roll (photos, videos, screenshots) is reachable — Apple does not allow access to anything
else. After the first cable backup the iPhone is also backed up over Wi-Fi when on the same network.
Files you already copied another way (e.g. with LocalSend) can be skipped: list their folder in
`iphone_skip_if_found_in`.

## Settings (`config.json`)

Editable from the dashboard, or by hand (the program reloads it automatically).

| Key | Default | Meaning |
|---|---|---|
| `drive_label` | `EAGET` | Name of the external drive to save to |
| `backup_folder` | `Phone Backups` | Main folder on that drive |
| `phones` | `{}` | `{ "serial": "Folder name" }` — approved phones |
| `sort_by_date` | `false` | Put Pictures/Videos into `Year\Month` subfolders |
| `wireless` | `true` | Back up over Wi-Fi when not plugged in |
| `rescan_minutes` | `10` | How often to look for new files while connected |
| `exclude_paths` | `Android/data`, `Android/obb` | Phone folders to skip (relative to internal storage) |
| `exclude_names` | `.thumbnails`, `.trashed-*` … | File/folder names to skip (`*` allowed) |
| `adb_path` | `adb` | Path to adb if it's not on PATH |

## What is and isn't copied

Copied: everything in the phone's internal storage (`/storage/emulated/0`) — camera, screenshots, downloads,
WhatsApp/Telegram media, documents, music.
Not copied: apps' private data (impossible without root), thumbnail caches, trash.

## Troubleshooting

- **Nothing happens** → open the dashboard log. Check `adb devices` shows the phone as `device` (not `unauthorized`).
- **"Waiting for drive"** → the drive's name must match `drive_label` (see it in File Explorer).
- **Wi-Fi not working** → plug in by cable once after a phone restart; make sure both are on the same Wi-Fi.
- **Dashboard won't open** → the program isn't running; run Install.bat again.

## Development

See **[AGENTS.md](AGENTS.md)** for architecture, design decisions and how to change things safely.
Run tests (Linux/macOS/WSL/Git Bash): `python3 tests/run_tests.py`
