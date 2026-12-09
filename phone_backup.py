#!/usr/bin/env python3
"""
Phone Backup
------------
Automatically copies everything from approved Android phones to an external
drive, sorted into folders by file type (Pictures, Videos, Audio, ...).

* USB: starts as soon as the phone is plugged in (no internet needed).
* Wi-Fi: works when the phone and PC are on the same Wi-Fi network.
* Interrupted copies resume from where they stopped (even if you switch
  between cable and Wi-Fi in the middle of a file).
* Nothing is copied twice: every copied file is remembered in an index.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import string
import subprocess
import sys
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_NAME = "Phone Backup"
APP_DIR = Path(__file__).resolve().parent
# Where config/state/log live. Defaults to the program folder; tests point it elsewhere.
DATA_DIR = Path(os.environ.get("PHONE_BACKUP_DATA") or APP_DIR)
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"
STATE_PATH = DATA_DIR / "state.json"
LOG_PATH = DATA_DIR / "phone_backup.log"
IS_WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0  # CREATE_NO_WINDOW
BLOCK = 1024 * 1024                          # resume granularity (1 MiB)
RESUME_MIN = 16 * 1024 * 1024                # files above this get a resume record before copying
PHONE_ROOT = "/storage/emulated/0"           # phone's internal storage

DEFAULT_CONFIG = {
    "drive_label": "EAGET",
    "backup_folder": "Phone Backups",
    "dest_override": "",
    "adb_path": "adb",
    "phones": {},
    "sort_by_date": False,
    "wireless": True,
    "wireless_port": 5555,
    "poll_seconds": 5,
    "rescan_minutes": 10,
    "exclude_paths": ["Android/data", "Android/obb"],
    "exclude_names": [".thumbnails", ".trashed-*", ".pending-*", ".Trash", ".cache"],
    # Also keep WhatsApp (Android) in <phone>\\WhatsApp with its own folder layout and database history.
    "whatsapp_archive": True,
    # ---- iPhone (see iphone.py)
    "iphone": True,                    # look for iPhones (needs pymobiledevice3 + Apple Devices app)
    "iphone_folders": ["/DCIM"],       # camera roll; Apple exposes nothing else useful
    "iphone_skip_ext": ["aae"],        # photo-edit sidecar files
    # Folders already holding iPhone files copied some other way (e.g. LocalSend).
    # Relative paths are on the backup drive (D:\iphone -> "iphone"). Matching files are not copied again.
    "iphone_skip_if_found_in": [],
    # Name to give the first new iPhone that connects, e.g. {"iphone": "15 Pro Max"} (removed once used).
    "auto_name": {},
}

CATEGORIES = {
    "Pictures": "jpg jpeg png gif webp heic heif bmp tif tiff dng raw svg avif",
    "Videos": "mp4 mkv mov avi 3gp webm m4v wmv flv ts mts",
    "Audio": "mp3 m4a aac wav flac ogg opus amr wma mid midi",
    "Documents": "pdf doc docx xls xlsx ppt pptx txt rtf odt ods odp csv md epub json xml html htm",
    "Archives": "zip rar 7z tar gz tgz bz2 xz",
    "Apps": "apk apks xapk apkm",
}
EXT_TO_CAT = {e: cat for cat, exts in CATEGORIES.items() for e in exts.split()}

log = logging.getLogger("phone_backup")

try:
    import iphone          # optional: iPhone support
except Exception:          # pragma: no cover - never let iPhone code stop Android backups
    iphone = None


# --------------------------------------------------------------------------- helpers
def setup_logging() -> None:
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stdout is not None:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)


def load_json(path: Path, default: dict) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(default)


def save_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(load_json(CONFIG_PATH, {}))
    else:
        save_json(CONFIG_PATH, cfg)
    return cfg


def rq(s: str) -> str:
    """Quote a string for the phone's shell."""
    return "'" + s.replace("'", "'\\''") + "'"


_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_name(name: str) -> str:
    """Make a phone file name valid on Windows."""
    name = _BAD.sub("_", name).rstrip(" .") or "_"
    if name.split(".")[0].upper() in _RESERVED:
        name = "_" + name
    return name


def category(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return EXT_TO_CAT.get(ext, "Other")


def find_drive(label: str) -> str | None:
    """Return 'D:\\' for the volume with this label (Windows)."""
    if not IS_WINDOWS:
        return None
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.SetErrorMode(1)  # no "insert disk" popups
    mask = k32.GetLogicalDrives()
    for i, letter in enumerate(string.ascii_uppercase):
        if not mask & (1 << i):
            continue
        root = f"{letter}:\\"
        buf = ctypes.create_unicode_buffer(261)
        if k32.GetVolumeInformationW(ctypes.c_wchar_p(root), buf, 261, None, None, None, None, 0):
            if buf.value.strip().lower() == label.strip().lower():
                return root
    return None


def file_md5(path: Path, algo: str = "md5") -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


QUICK = BLOCK  # bytes hashed at each end of a file for a quick "same content?" check


def quick_hash_local(path: Path, size: int) -> str:
    n = min(size, QUICK)
    with open(path, "rb") as f:
        head = f.read(n)
        f.seek(size - n)
        tail = f.read(n)
    return hashlib.sha1(head).hexdigest() + ":" + hashlib.sha1(tail).hexdigest()


_DUP_SUFFIX = re.compile(r"(-\d+| \(\d+\))$")


def name_key(name: str) -> tuple[str, str]:
    """'IMG_2207-2.mov' and 'IMG_2207.MOV' -> ('img_2207', 'Videos')."""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return _DUP_SUFFIX.sub("", stem).lower(), category(name)


class KnownCopies:
    """Files already on the drive outside the backup folder (e.g. sent earlier with LocalSend).
    A phone file counts as already there if it has the same size and the same first and last
    1 MiB, or the same name (ignoring '-2' / ' (2)' copies) and the same date to within 2 s."""

    def __init__(self, folders: list[Path]):
        self.by_size: dict[int, list[Path]] = {}
        self.by_name: dict[tuple[str, str], list[tuple[Path, int]]] = {}
        self.qcache: dict[Path, str] = {}
        self.count = 0
        for folder in folders:
            for dirpath, _, names in os.walk(folder):
                for n in names:
                    p = Path(dirpath) / n
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    self.count += 1
                    self.by_size.setdefault(st.st_size, []).append(p)
                    self.by_name.setdefault(name_key(n), []).append((p, int(st.st_mtime)))

    def match(self, dev, remote: str, name: str, size: int, mtime: int) -> tuple[str, str] | None:
        cands = self.by_size.get(size) if size > 0 else None
        if cands:
            try:
                qh = dev.quick_hash(remote, size)
            except Exception:
                qh = None
            if qh:
                for p in cands:
                    if p not in self.qcache:
                        try:
                            self.qcache[p] = quick_hash_local(p, size)
                        except OSError:
                            self.qcache[p] = ""
                    if self.qcache[p] == qh:
                        return str(p), "same content"
        for p, mt in self.by_name.get(name_key(name), []):
            if abs(mt - mtime) <= 2:
                return str(p), "same name and date"
        return None


# --------------------------------------------------------------------------- adb
class Adb:
    def __init__(self, path: str):
        self.path = path

    def run(self, args: list[str], serial: str | None = None, timeout: float = 60) -> tuple[int, bytes]:
        cmd = [self.path] + (["-s", serial] if serial else []) + args
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               stdin=subprocess.DEVNULL, timeout=timeout, creationflags=NO_WINDOW)
            return p.returncode, p.stdout + p.stderr
        except subprocess.TimeoutExpired:
            return -1, b"timeout"
        except FileNotFoundError:
            log.error("adb not found (%s). Set adb_path in config.json.", self.path)
            return -2, b"adb not found"

    def shell(self, serial: str, cmd: str, timeout: float = 60) -> str:
        _, out = self.run(["shell", cmd], serial, timeout)
        return out.decode("utf-8", "replace").strip()

    def transports(self) -> dict[str, str]:
        """{transport_id: state} e.g. {'abc12345': 'device', '192.168.1.5:5555': 'offline'}"""
        _, out = self.run(["devices"], timeout=15)
        res = {}
        for line in out.decode("utf-8", "replace").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and not line.startswith("*"):
                res[parts[0]] = parts[1]
        return res

    def exec_out(self, serial: str, cmd: str) -> subprocess.Popen:
        return subprocess.Popen([self.path, "-s", serial, "exec-out", cmd],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def is_wireless(transport: str) -> bool:
    return ":" in transport or "._adb" in transport


def looks_like_udid(serial: str) -> bool:
    """iPhone UDIDs: 00008130-001A2B3C4D5E001E (newer) or 40 hex characters (older)."""
    return bool(re.fullmatch(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9a-f]{40}", serial))


# --------------------------------------------------------------------------- WhatsApp archive
WHATSAPP_ROOT = PHONE_ROOT + "/Android/media/com.whatsapp/WhatsApp/"
WHATSAPP_VERSIONED = ("Databases", "Backups")   # rewritten by WhatsApp: keep every version


def archive_whatsapp(idx, phone_dir: Path, files) -> int:
    """Arrange already backed-up WhatsApp files as <phone>/WhatsApp/. Works only on the drive.

    Media keeps WhatsApp's own layout. Databases go into History/<date of that version>/, so a newer
    (possibly emptier) backup never replaces an older one. Files are hard links to the sorted copy
    (no extra space); drives that can't hard link get a real copy. Nothing is ever removed.
    """
    added = 0
    for remote, size, mtime in files:
        if not remote.startswith(WHATSAPP_ROOT):
            continue
        rec = idx.get(remote)
        if not rec or rec[0] != size or rec[1] != mtime:
            continue                                  # not copied yet: next pass
        src = phone_dir / rec[2]
        try:
            if src.stat().st_size != size:
                continue
        except OSError:
            continue
        parts = [safe_name(x) for x in remote[len(WHATSAPP_ROOT):].split("/")]
        versioned = parts[0] in WHATSAPP_VERSIONED
        day = time.strftime("%Y-%m-%d", time.localtime(mtime))
        n = 1
        while True:
            tag = "" if n == 1 else f" ({n})"
            if versioned:
                dest = phone_dir.joinpath("WhatsApp", "History", day + tag, *parts)
            else:
                name = Path(parts[-1])
                dest = phone_dir.joinpath("WhatsApp", *parts[:-1], name.stem + tag + name.suffix)
            try:
                st = dest.stat()
            except FileNotFoundError:
                break
            if st.st_size == size and abs(st.st_mtime - mtime) <= 2:
                dest = None                           # this version is already archived
                break
            n += 1
        if dest is None:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(src, dest)
        except OSError:
            tmp = dest.with_name(dest.name + ".tmp")
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
        added += 1
    return added


# --------------------------------------------------------------------------- devices
# backup() and copy_one() talk to a phone only through these small classes, so the
# same copy/resume/index logic serves Android (adb) and iPhone (AFC, see iphone.py).
class AdbReader:
    chunk = 256 * 1024

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc

    def read(self, n: int) -> bytes:
        return self.proc.stdout.read(n)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()


class AndroidDevice:
    kind = "android"

    def __init__(self, engine: "Engine", serial: str, t: str, wifi: bool):
        self.e, self.serial, self.t, self.wifi = engine, serial, t, wifi

    @property
    def via(self) -> str:
        return "Wi-Fi" if self.wifi else "USB"

    def open(self):
        pass

    def close(self):
        pass

    def hint(self, upcoming):
        pass

    def scan(self):
        return self.e.scan(self.t)

    def reader(self, remote: str, k: int, size: int):
        return AdbReader(self.e.adb.exec_out(self.t, f"dd if={rq(remote)} bs={BLOCK} skip={k} 2>/dev/null"))

    def alive(self) -> bool:
        return self.e.adb.transports().get(self.t) == "device"

    def verify(self, remote: str, part: Path) -> bool:
        remote_md5 = self.e.adb.shell(self.t, f"md5sum {rq(remote)}", timeout=1800).split(" ")[0]
        return not remote_md5 or remote_md5 == file_md5(part)

    def quick_hash(self, remote: str, size: int) -> str | None:
        n = min(size, QUICK)
        out = self.e.adb.shell(self.t, f"head -c {n} {rq(remote)} | sha1sum; tail -c {n} {rq(remote)} | sha1sum",
                               timeout=120)
        hs = re.findall(r"\b[0-9a-f]{40}\b", out)
        return ":".join(hs) if len(hs) == 2 else None


class IOSStream:
    """Big iPhone file: read in 16 MiB windows, several windows in flight, so USB never idles
    while the previous window is written to the drive."""
    WINDOW = 16 * 1024 * 1024
    AHEAD = 3
    chunk = WINDOW

    def __init__(self, sess, remote: str, offset: int, size: int):
        self.sess, self.remote, self.next, self.size = sess, remote, offset, size
        self.q: deque = deque()
        self.fill()

    def fill(self):
        while len(self.q) < self.AHEAD and self.next < self.size:
            n = min(self.WINDOW, self.size - self.next)
            self.q.append(self.sess.fetch(self.remote, self.next, n))
            self.next += n

    def read(self, n: int) -> bytes:
        if not self.q:
            return b""
        try:
            data = self.q.popleft().result(timeout=300)
        except Exception:
            return b""          # disconnected: copy_one sees a short file and checks alive()
        self.fill()
        return data

    def close(self):
        for f in self.q:
            f.cancel()
        self.q.clear()
        self.sess.release(self.remote)


class IOSPrefetched:
    """Small iPhone file that was already requested in the background."""
    chunk = 0

    def __init__(self, sess, remote: str, fut):
        self.sess, self.remote, self.fut = sess, remote, fut

    def read(self, n: int) -> bytes:
        if self.fut is None:
            return b""
        try:
            data = self.fut.result(timeout=300)
        except Exception:
            data = b""
        self.fut = None
        return data

    def close(self):
        if self.fut is not None:
            self.fut.cancel()
        self.sess.release(self.remote)


class IOSDevice:
    kind = "ios"

    SMALL = 16 * 1024 * 1024          # files up to this size are prefetched whole
    PREFETCH_FILES = 24
    PREFETCH_BYTES = 160 * 1024 * 1024

    def __init__(self, engine: "Engine", serial: str, conn: str):
        self.e, self.serial, self.conn = engine, serial, conn
        self.wifi = conn != "USB"
        self.sess = None
        self.pref: dict[str, tuple] = {}  # remote -> (Future, size)

    def hint(self, upcoming: list[tuple[str, int]]):
        """Start fetching the next small files in the background while the current one is written."""
        keep = {r for r, _ in upcoming}
        for r in [r for r in self.pref if r not in keep]:   # passed or skipped: drop
            fut, _ = self.pref.pop(r)
            fut.cancel()
            self.sess.release(r)
        inflight = sum(s for _, s in self.pref.values())
        for r, s in upcoming:
            if s > self.SMALL or r in self.pref:
                continue
            if len(self.pref) >= self.PREFETCH_FILES or inflight + s > self.PREFETCH_BYTES:
                break
            self.pref[r] = (self.sess.fetch(r, 0, s), s)
            inflight += s

    @property
    def via(self) -> str:
        return "Wi-Fi" if self.wifi else "USB"

    def open(self):
        self.sess = iphone.Session(self.serial, self.conn).open()

    def close(self):
        if self.sess:
            for fut, _ in self.pref.values():
                fut.cancel()
            self.pref.clear()
            self.sess.close()
            self.sess = None

    def scan(self):
        skip = {x.lower().lstrip(".") for x in self.e.cfg.get("iphone_skip_ext", [])}
        return self.sess.scan(self.e.cfg.get("iphone_folders") or ["/DCIM"], skip)

    def reader(self, remote: str, k: int, size: int):
        hit = self.pref.pop(remote, None)
        if hit and k == 0:
            return IOSPrefetched(self.sess, remote, hit[0])
        if hit:
            hit[0].cancel()
        return IOSStream(self.sess, remote, k * BLOCK, size)

    def alive(self) -> bool:
        return self.sess.alive()

    def verify(self, remote: str, part: Path) -> bool:
        return self.sess.sha1(remote) == file_md5(part, "sha1")

    def quick_hash(self, remote: str, size: int) -> str:
        n = min(size, QUICK)
        return self.sess.sha1_range(remote, 0, n) + ":" + self.sess.sha1_range(remote, size - n, n)


# --------------------------------------------------------------------------- index
class Index:
    """Per-phone record of what has been copied (lives next to the backup)."""

    FLUSH_EVERY = 50      # files
    FLUSH_SECONDS = 3.0

    def __init__(self, path: Path):
        self.db = sqlite3.connect(str(path))
        # Fewer disk syncs: a crash can lose at most the last few uncommitted rows, and those files
        # are re-adopted (same name + size already at the destination), never copied twice.
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.pending = 0
        self.last_flush = time.time()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS files(
                remote TEXT PRIMARY KEY, name TEXT, size INTEGER, mtime INTEGER,
                dest TEXT, dest_key TEXT, copied_at INTEGER);
            CREATE INDEX IF NOT EXISTS idx_same ON files(name, size, mtime);
            CREATE INDEX IF NOT EXISTS idx_dest ON files(dest_key);
            CREATE TABLE IF NOT EXISTS partial(
                remote TEXT PRIMARY KEY, size INTEGER, mtime INTEGER);
            CREATE TABLE IF NOT EXISTS elsewhere(
                remote TEXT PRIMARY KEY, size INTEGER, mtime INTEGER,
                path TEXT, how TEXT, found_at INTEGER);
        """)

    def get_elsewhere(self, remote):
        return self.db.execute("SELECT size, mtime FROM elsewhere WHERE remote=?", (remote,)).fetchone()

    def set_elsewhere(self, remote, size, mtime, path, how):
        self.db.execute("INSERT OR REPLACE INTO elsewhere VALUES(?,?,?,?,?,?)",
                        (remote, size, mtime, path, how, int(time.time())))
        self.pending += 1

    def get(self, remote):
        return self.db.execute("SELECT size, mtime, dest FROM files WHERE remote=?", (remote,)).fetchone()

    def same_file(self, name, size, mtime):
        r = self.db.execute("SELECT dest FROM files WHERE name=? AND size=? AND mtime=? LIMIT 1",
                            (name, size, mtime)).fetchone()
        return r[0] if r else None

    def dest_used(self, dest_key) -> bool:
        return self.db.execute("SELECT 1 FROM files WHERE dest_key=? LIMIT 1", (dest_key,)).fetchone() is not None

    def done(self, remote, name, size, mtime, dest):
        self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?)",
                        (remote, name, size, mtime, dest, dest.lower(), int(time.time())))
        self.db.execute("DELETE FROM partial WHERE remote=?", (remote,))
        self.pending += 1
        if self.pending >= self.FLUSH_EVERY or time.time() - self.last_flush > self.FLUSH_SECONDS:
            self.flush()

    def flush(self):
        self.db.commit()
        self.pending = 0
        self.last_flush = time.time()

    def get_partial(self, remote):
        return self.db.execute("SELECT size, mtime FROM partial WHERE remote=?", (remote,)).fetchone()

    def set_partial(self, remote, size, mtime):
        self.db.execute("INSERT OR REPLACE INTO partial VALUES(?,?,?)", (remote, size, mtime))
        self.flush()

    def close(self):
        try:
            self.flush()
        finally:
            self.db.close()


# --------------------------------------------------------------------------- engine
class Engine:
    def __init__(self):
        self.cfg = load_config()
        self.cfg_mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else 0
        self.state = load_json(STATE_PATH, {})
        self.adb = Adb(self.cfg["adb_path"])
        self.stop = threading.Event()
        self.paused = threading.Event()
        self.status = "Starting"
        self.notify = lambda msg: None
        self.serial_of: dict[str, str] = {}   # transport -> real serial
        self.last_pass: dict[str, float] = {}  # serial -> time of last complete pass
        self.wifi_ready: set[str] = set()      # serials prepared during this USB session
        self.last_try: dict[str, float] = {}
        self.warned_unknown: set[str] = set()
        self.present_before: set[str] = set()
        self.failures: dict[str, int] = {}
        # ---- live info for the dashboard
        self.progress: dict | None = None
        self.recent: deque = deque(maxlen=60)
        self.bytes_written = 0
        self.present_info: dict[str, dict] = {}   # serial -> {via, model}
        self.unknown: dict[str, str] = {}          # serial -> model (connected, not approved)
        self.models: dict[str, str] = {}
        self.drive_root: Path | None = None
        self.errors: deque = deque(maxlen=20)
        # ---- iPhone
        self.kinds: dict[str, str] = {}          # serial -> 'android' | 'ios'
        self.ios_problem: str | None = None      # shown on the dashboard
        self.ios_logged: set[str] = set()
        self.ios_model_try: dict[str, float] = {}
        self.needs_trust: set[str] = set()

    # ---- config / paths
    def reload_config(self):
        try:
            m = CONFIG_PATH.stat().st_mtime
        except OSError:
            return
        if m != self.cfg_mtime:
            self.cfg_mtime = m
            self.cfg = load_config()
            self.adb = Adb(self.cfg["adb_path"])
            log.info("Settings reloaded.")

    def dest_root(self) -> Path | None:
        if self.cfg.get("dest_override"):
            return Path(self.cfg["dest_override"])
        drive = find_drive(self.cfg["drive_label"])
        return Path(drive) / self.cfg["backup_folder"] if drive else None

    def set_status(self, s: str):
        if s != self.status:
            self.status = s

    def backup_now(self):
        self.last_pass.clear()

    # ---- phone discovery
    def present_phones(self) -> dict[str, tuple[str, bool]]:
        """{real_serial: (transport, wireless)} — USB preferred over Wi-Fi."""
        trans = self.adb.transports()
        for t in list(self.serial_of):
            if trans.get(t) != "device":
                del self.serial_of[t]
        found: dict[str, tuple[str, bool]] = {}
        for t, st in trans.items():
            if st == "offline" and is_wireless(t):
                self.adb.run(["disconnect", t], timeout=10)
                continue
            if st != "device":
                continue
            if t not in self.serial_of:
                sn = self.adb.shell(t, "getprop ro.serialno", timeout=15)
                if not sn or " " in sn:
                    continue
                self.serial_of[t] = sn
            sn = self.serial_of[t]
            wifi = is_wireless(t)
            if sn not in found or (found[sn][1] and not wifi):
                found[sn] = (t, wifi)
        return found

    def prepare_wireless(self, serial: str, t: str):
        """While on USB: remember the phone's Wi-Fi IP and switch on ADB-over-Wi-Fi."""
        if serial in self.wifi_ready:
            return
        self.wifi_ready.add(serial)
        out = self.adb.shell(t, "ip -f inet addr show wlan0", timeout=15)
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", out)
        if m:
            self.state.setdefault(serial, {})["ip"] = m.group(1)
            save_json(STATE_PATH, self.state)
        port = str(self.cfg["wireless_port"])
        if self.adb.shell(t, "getprop service.adb.tcp.port", timeout=15) != port:
            log.info("Enabling Wi-Fi backups for %s (port %s).", serial, port)
            self.adb.run(["tcpip", port], t, timeout=20)
            time.sleep(4)  # adb restarts on the phone; USB reconnects by itself

    def try_wireless(self, serial: str):
        now = time.time()
        if now - self.last_try.get(serial, 0) < 30:
            return
        self.last_try[serial] = now
        ip = self.state.get(serial, {}).get("ip")
        if ip:
            self.adb.run(["connect", f"{ip}:{self.cfg['wireless_port']}"], timeout=8)
        # Also look for phones with "Wireless debugging" switched on (Android 11+).
        _, out = self.adb.run(["mdns", "services"], timeout=8)
        for line in out.decode("utf-8", "replace").splitlines():
            if serial in line and "_adb-tls-connect" in line:
                addr = line.split()[-1]
                self.adb.run(["connect", addr], timeout=8)

    # ---- main loop
    def run(self):
        log.info("%s started.", APP_NAME)
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("Unexpected error")
            self.stop.wait(self.cfg["poll_seconds"])

    def tick(self):
        self.reload_config()
        if self.paused.is_set():
            self.set_status("Paused")
            return
        root = self.dest_root()
        self.drive_root = root if root and root.parent.exists() else None
        if not self.drive_root:
            self.set_status(f"Waiting for drive '{self.cfg['drive_label']}'")
            return
        devs: dict[str, AndroidDevice | IOSDevice] = {}
        for sn, (t, wifi) in self.present_phones().items():
            devs[sn] = AndroidDevice(self, sn, t, wifi)
            if sn not in self.models:
                self.models[sn] = self.adb.shell(t, "getprop ro.product.model", timeout=15) or sn
        for udid, conn in self.ios_present().items():
            devs[udid] = IOSDevice(self, udid, conn)
            self.ios_model(udid, conn)
        for sn, d in devs.items():
            self.kinds[sn] = d.kind
        self.auto_name(devs)
        phones = self.cfg["phones"]
        self.present_info = {sn: {"via": d.via, "model": self.models.get(sn, sn), "kind": d.kind}
                             for sn, d in devs.items()}
        self.unknown = {sn: self.models.get(sn, sn) for sn in devs if sn not in phones}

        for sn in list(self.wifi_ready):
            if sn not in devs or devs[sn].wifi:
                self.wifi_ready.discard(sn)  # USB session ended
        for sn in devs:
            if sn not in self.present_before:
                self.last_pass.pop(sn, None)  # newly connected -> scan now
        self.present_before = set(devs)

        for sn in devs:
            if sn not in phones and sn not in self.warned_unknown:
                self.warned_unknown.add(sn)
                model = self.models.get(sn, sn)
                log.info("Unknown phone connected: %s (%s) — not backed up.", model, sn)
                self.notify(f"New phone found: {model}. Open the dashboard to back it up.")

        active = False
        for sn, name in phones.items():
            if sn in devs:
                d = devs[sn]
                active = True
                if d.kind == "android" and not d.wifi and self.cfg["wireless"]:
                    self.prepare_wireless(sn, d.t)
                    present2 = self.present_phones()
                    if sn not in present2:
                        continue
                    d = AndroidDevice(self, sn, *present2[sn])
                self.backup(sn, name, d, root)
            elif self.cfg["wireless"] and self.kinds.get(sn) != "ios" and not looks_like_udid(sn):
                self.try_wireless(sn)   # iPhones come back over Wi-Fi by themselves
        if not active:
            self.set_status("Waiting for phone")

    # ---- iPhone discovery
    def ios_present(self) -> dict[str, str]:
        if not self.cfg.get("iphone", True):
            return {}
        if iphone is None or not iphone.AVAILABLE:
            if "lib" not in self.ios_logged:
                self.ios_logged.add("lib")
                log.info("iPhone support is off: pymobiledevice3 is not installed (run Install.bat).")
            self.ios_problem = "iPhone support needs one more install step: run Install.bat."
            return {}
        try:
            devs = iphone.list_devices()
            self.ios_problem = None
            return devs
        except iphone.NoAppleService:
            if "svc" not in self.ios_logged:
                self.ios_logged.add("svc")
                log.info("iPhone support: Apple Mobile Device Service not found — install the "
                         "'Apple Devices' app from the Microsoft Store.")
            self.ios_problem = "To back up iPhones, install the free Apple Devices app from the Microsoft Store."
            return {}
        except Exception as ex:
            if "other" not in self.ios_logged:
                self.ios_logged.add("other")
                log.warning("Could not look for iPhones: %s", ex)
            return {}

    def ios_model(self, udid: str, conn: str):
        """Learn an iPhone's model once (also triggers the 'Trust This Computer' prompt)."""
        if udid in self.models and udid not in self.needs_trust:
            return
        now = time.time()
        if now - self.ios_model_try.get(udid, 0) < 15:
            return
        self.ios_model_try[udid] = now
        sess = iphone.Session(udid, conn)
        try:
            sess.open(with_afc=False)
            self.models[udid] = sess.model
            self.needs_trust.discard(udid)
        except iphone.NeedsTrust:
            self.models.setdefault(udid, "iPhone")
            if udid not in self.needs_trust:
                self.needs_trust.add(udid)
                log.info("iPhone %s: waiting for 'Trust This Computer' on the phone.", udid)
                self.notify("iPhone connected: unlock it and tap Trust.")
        except Exception as ex:
            self.models.setdefault(udid, "iPhone")
            log.info("iPhone %s: could not connect yet (%s).", udid, ex)
        finally:
            sess.close()

    def auto_name(self, devs: dict):
        """Approve the first new iPhone with a name chosen in advance (config 'auto_name')."""
        wanted = (self.cfg.get("auto_name") or {}).get("iphone")
        if not wanted:
            return
        for sn, d in devs.items():
            if d.kind == "ios" and sn not in self.cfg["phones"] and sn not in self.needs_trust:
                cfg = load_config()
                cfg["phones"][sn] = wanted
                cfg.setdefault("auto_name", {}).pop("iphone", None)
                save_json(CONFIG_PATH, cfg)
                self.cfg = cfg
                self.cfg_mtime = CONFIG_PATH.stat().st_mtime
                log.info("iPhone %s (%s) added as '%s'.", self.models.get(sn, ""), sn, wanted)
                self.notify(f"iPhone added as '{wanted}' — backup starting.")
                return

    # ---- backup
    def scan(self, t: str) -> list[tuple[str, int, int]]:
        conds = [f"-path {rq(PHONE_ROOT + '/' + p.strip('/'))}" for p in self.cfg["exclude_paths"]]
        conds += [f"-name {rq(n)}" for n in self.cfg["exclude_names"]]
        prune = ("\\( " + " -o ".join(conds) + " \\) -prune -o ") if conds else ""
        cmd = f"find {rq(PHONE_ROOT)} {prune}-type f -exec stat -c '%s|%Y|%n' {{}} + 2>/dev/null"
        rc, out = self.adb.run(["shell", cmd], t, timeout=900)
        if rc < 0:
            raise ConnectionError("scan failed")
        files = []
        for line in out.decode("utf-8", "replace").splitlines():
            parts = line.split("|", 2)
            if len(parts) != 3 or not parts[0].isdigit() or "\ufffd" in parts[2]:
                continue
            files.append((parts[2], int(parts[0]), int(parts[1].split(".")[0])))
        return files

    def choose_dest(self, idx: Index, phone_dir: Path, name: str, size: int, mtime: int):
        """Return (relative destination, already_there)."""
        cat = category(name)
        sub = Path(cat)
        if self.cfg["sort_by_date"] and cat in ("Pictures", "Videos"):
            lt = time.localtime(mtime)
            sub = sub / f"{lt.tm_year}" / f"{lt.tm_mon:02d}"
        base = safe_name(name)
        stem, dot, ext = base.rpartition(".")
        if not dot:
            stem, ext = base, ""
        n = 1
        while True:
            fname = base if n == 1 else (f"{stem} ({n}).{ext}" if ext else f"{stem} ({n})")
            rel = str(sub / fname)
            full = phone_dir / rel
            if not idx.dest_used(rel.lower()):
                if not full.exists():
                    return rel, False
                if full.stat().st_size == size:   # copied before (e.g. index was lost)
                    return rel, True
            n += 1

    def known_copies(self, root: Path) -> KnownCopies | None:
        folders = []
        for f in self.cfg.get("iphone_skip_if_found_in") or []:
            p = Path(f)
            p = p if p.is_absolute() else root.parent / f
            if p.is_dir():
                folders.append(p)
        return KnownCopies(folders) if folders else None

    def backup(self, sn: str, name: str, dev, root: Path):
        rescan = self.cfg["rescan_minutes"] * 60
        if time.time() - self.last_pass.get(sn, 0) < rescan:
            self.set_status(f"{name}: up to date")
            return
        phone_dir = root / safe_name(name)
        phone_dir.mkdir(parents=True, exist_ok=True)
        via = dev.via
        self.set_status(f"{name}: checking files ({via})")
        try:
            dev.open()
        except Exception as ex:
            if iphone is not None and isinstance(ex, iphone.NeedsTrust):
                self.set_status(f"{name}: unlock the iPhone and tap Trust")
            else:
                self.set_status(f"{name}: could not connect — retrying")
                log.info("%s: could not connect (%s).", name, ex)
            return
        if dev.kind == "ios" and not dev.wifi and self.cfg["wireless"] and sn not in self.wifi_ready:
            self.wifi_ready.add(sn)
            if dev.sess.enable_wifi():
                log.info("%s: Wi-Fi backups switched on (phone shows up when on the same Wi-Fi).", name)
        idx = Index(phone_dir / "_backup_index.db")
        files = []
        try:
            files = dev.scan()
            todo = []
            for remote, size, mtime in files:
                rec = idx.get(remote)
                if rec and rec[0] == size and rec[1] == mtime:
                    continue
                ew = idx.get_elsewhere(remote)
                if not rec and ew and ew[0] == size and ew[1] == mtime:
                    continue                              # already on the drive (e.g. LocalSend)
                todo.append((remote, size, mtime, rec))
            known = self.known_copies(root) if (todo and dev.kind == "ios") else None
            elsewhere = 0
            if not todo:
                self.last_pass[sn] = time.time()
                self.set_status(f"{name}: up to date")
                return
            total = len(todo)
            total_bytes = sum(x[1] for x in todo)
            log.info("%s via %s: %d files to copy (%.1f GB).", name, via, total, total_bytes / 1e9)
            self.notify(f"{name}: backing up {total} files over {via}…")
            copied = skipped = 0
            self.progress = {"serial": sn, "phone": name, "via": via, "index": 0, "total": total,
                             "bytes_done": 0, "bytes_total": total_bytes, "file": "",
                             "file_size": 0, "file_done": 0, "started": time.time()}
            for i, (remote, size, mtime, rec) in enumerate(todo, 1):
                if self.stop.is_set() or self.paused.is_set():
                    return
                fname = remote.rsplit("/", 1)[-1]
                dev.hint([(x[0], x[1]) for x in todo[i - 1:i + 31]])
                pr = self.progress
                if i > 1:
                    pr["bytes_done"] += todo[i - 2][1]
                pr.update(index=i, file=fname, file_size=size, file_done=0, category=category(fname))
                if rec:
                    rel, already = rec[2], False         # file changed on phone: update it
                else:
                    dup = idx.same_file(fname, size, mtime)
                    if dup:                               # moved/duplicated on phone
                        idx.done(remote, fname, size, mtime, dup)
                        skipped += 1
                        continue
                    hit = known.match(dev, remote, fname, size, mtime) if known else None
                    if hit:                               # already on the drive, copied another way
                        idx.set_elsewhere(remote, size, mtime, hit[0], hit[1])
                        log.info("%s: %s already on drive (%s: %s) — not copied.", name, fname, hit[1], hit[0])
                        elsewhere += 1
                        continue
                    rel, already = self.choose_dest(idx, phone_dir, fname, size, mtime)
                if already:
                    idx.done(remote, fname, size, mtime, rel)
                    skipped += 1
                    continue
                if shutil.disk_usage(phone_dir).free < size + 200 * 1024 * 1024:
                    log.error("Drive is full.")
                    self.notify("Backup drive is full — backup paused.")
                    self.set_status("Drive full")
                    return
                self.set_status(f"{name}: {i}/{total} via {via} — {fname}")
                result = self.copy_one(dev, idx, phone_dir, remote, size, mtime, rel)
                if result == "ok":
                    copied += 1
                    self.recent.appendleft({"time": time.time(), "phone": name, "name": fname,
                                            "category": category(fname), "size": size, "via": via})
                elif result == "gone":
                    log.info("%s disconnected — will resume.", name)
                    return
                elif result == "stopped":
                    return
                else:
                    self.failures[remote] = self.failures.get(remote, 0) + 1
                    log.warning("Could not copy %s (attempt %d).", remote, self.failures[remote])
                    self.errors.appendleft({"time": time.time(), "msg": f"Could not copy {fname}"})
            self.last_pass[sn] = time.time()
            log.info("%s: pass complete — %d copied, %d already backed up%s.", name, copied, skipped,
                     f", {elsewhere} already on drive elsewhere" if elsewhere else "")
            if copied:
                self.notify(f"{name}: {copied} new files backed up.")
            self.set_status(f"{name}: up to date")
        except ConnectionError:
            log.info("%s: connection lost during scan.", name)
        finally:
            self.progress = None
            if dev.kind == "android" and self.cfg.get("whatsapp_archive", True):
                try:                                      # also after a disconnect or pause
                    n = archive_whatsapp(idx, phone_dir, files)
                    if n:
                        log.info("%s: %d files added to the WhatsApp archive.", name, n)
                except Exception as ex:
                    log.warning("%s: WhatsApp archive not updated (%s).", name, ex)
            idx.close()
            dev.close()

    def copy_one(self, dev, idx: Index, phone_dir: Path, remote, size, mtime, rel) -> str:
        part_dir = phone_dir / "_incomplete"
        part_dir.mkdir(exist_ok=True)
        part = part_dir / (hashlib.sha1(remote.encode("utf-8")).hexdigest()[:24] + ".part")
        p = idx.get_partial(remote)
        if part.exists() and (not p or p[0] != size or p[1] != mtime):
            part.unlink()                                 # file changed since last attempt
        if size > RESUME_MIN and (not p or p[0] != size or p[1] != mtime):
            idx.set_partial(remote, size, mtime)          # small files just restart: no disk sync needed

        offset = part.stat().st_size if part.exists() else 0
        if offset > size:
            part.unlink()
            offset = 0
        k = offset // BLOCK
        offset = k * BLOCK
        if part.exists():
            with open(part, "r+b") as f:
                f.truncate(offset)
        resumed = offset > 0
        if resumed:
            log.info("Resuming %s at %.1f MB", remote, offset / 1e6)

        if offset < size:
            rd = dev.reader(remote, k, size)
            try:
                with open(part, "ab", buffering=8 * 1024 * 1024) as f:
                    while True:
                        if self.stop.is_set() or self.paused.is_set():
                            return "stopped"
                        chunk = rd.read(rd.chunk)
                        if not chunk:
                            break
                        f.write(chunk)
                        self.bytes_written += len(chunk)
                        if self.progress:
                            self.progress["file_done"] = f.tell()  # 'ab' mode: position = bytes written
            finally:
                rd.close()
        else:
            part.touch()

        got = part.stat().st_size
        if got != size:
            if got > size:
                part.unlink()
            return "failed" if dev.alive() else "gone"
        if resumed and not dev.verify(remote, part):
            log.warning("Checksum mismatch after resume, recopying %s", remote)
            part.unlink()
            return "failed"
        dest = phone_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, dest)
        try:
            os.utime(dest, (mtime, mtime))
        except OSError:
            pass
        idx.done(remote, remote.rsplit("/", 1)[-1], size, mtime, rel)
        return "ok"


# --------------------------------------------------------------------------- add phone
def connected_unknown_phones(engine: Engine) -> list[tuple[str, str]]:
    res = []
    for sn, (t, _) in engine.present_phones().items():
        if sn not in engine.cfg["phones"]:
            res.append((sn, engine.adb.shell(t, "getprop ro.product.model", timeout=15) or sn))
    return res


def add_phone(gui: bool):
    engine = Engine()
    phones = connected_unknown_phones(engine)
    if gui:
        import tkinter as tk
        from tkinter import messagebox, simpledialog
        r = tk.Tk()
        r.withdraw()
        if not phones:
            messagebox.showinfo(APP_NAME, "No new phone found.\n\nPlug the phone in with USB debugging "
                                          "on, and tap 'Allow' on the phone if asked.")
        for sn, model in phones:
            name = simpledialog.askstring(APP_NAME, f"Back up {model} ({sn})?\n\n"
                                                    "Folder name for this phone:", initialvalue=model)
            if name:
                engine.cfg["phones"][sn] = name.strip()
        r.destroy()
    else:
        if not phones:
            print("No new phone found. Plug it in with USB debugging on.")
        for sn, model in phones:
            name = input(f"Folder name for {model} ({sn}) [Enter = skip]: ").strip()
            if name:
                engine.cfg["phones"][sn] = name
    save_json(CONFIG_PATH, engine.cfg)


# --------------------------------------------------------------------------- startup / tray
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def set_startup(enable: bool):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            pyw = Path(sys.executable).with_name("pythonw.exe")
            exe = pyw if pyw.exists() else Path(sys.executable)
            winreg.SetValueEx(key, "PhoneBackup", 0, winreg.REG_SZ, f'"{exe}" "{Path(__file__).resolve()}" --no-window')
            print("Phone Backup will start automatically with Windows.")
        else:
            try:
                winreg.DeleteValue(key, "PhoneBackup")
            except FileNotFoundError:
                pass
            print("Removed from Windows startup.")


_mutex = None


def single_instance() -> bool:
    global _mutex
    if not IS_WINDOWS:
        return True
    import ctypes
    _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "PhoneBackupSingleInstance")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def open_path(p: Path):
    if IS_WINDOWS:
        os.startfile(str(p))


def get_dashboard():
    import dashboard
    dashboard.pb = sys.modules[__name__]  # share this module (and its Engine) with the dashboard
    return dashboard


def start_dashboard(engine: Engine):
    try:
        get_dashboard().Dashboard(engine).serve()
    except Exception:
        log.exception("Dashboard failed to start")


def run_tray(engine: Engine):
    import pystray
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((16, 2, 48, 62), radius=8, fill=(37, 99, 235))
    d.rectangle((21, 9, 43, 49), fill=(255, 255, 255))
    d.polygon([(32, 40), (25, 31), (29, 31), (29, 18), (35, 18), (35, 31), (39, 31)], fill=(37, 99, 235))

    def toggle_pause(icon, item):
        if engine.paused.is_set():
            engine.paused.clear()
        else:
            engine.paused.set()

    def open_backup(icon, item):
        root = engine.dest_root()
        if root and root.exists():
            open_path(root)

    def add(icon, item):
        exe = Path(sys.executable).with_name("pythonw.exe")
        subprocess.Popen([str(exe if exe.exists() else sys.executable), str(Path(__file__).resolve()), "--add-gui"])

    def quit_app(icon, item):
        engine.stop.set()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(lambda item: engine.status[:100], None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open dashboard", lambda i, it: get_dashboard().open_dashboard(), default=True),
        pystray.MenuItem("Open backup folder", open_backup),
        pystray.MenuItem("Back up now", lambda i, it: engine.backup_now()),
        pystray.MenuItem("Pause", toggle_pause, checked=lambda item: engine.paused.is_set()),
        pystray.MenuItem("Add connected phone…", add),
        pystray.MenuItem("Settings (config.json)", lambda i, it: open_path(CONFIG_PATH)),
        pystray.MenuItem("Open log", lambda i, it: open_path(LOG_PATH)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", quit_app),
    )
    icon = pystray.Icon("PhoneBackup", img, APP_NAME, menu)

    def notify(msg):
        try:
            icon.notify(msg, APP_NAME)
        except Exception:
            pass
    engine.notify = notify

    def updater():
        last = None
        while not engine.stop.is_set():
            if engine.status != last:
                last = engine.status
                icon.title = f"{APP_NAME} — {last}"[:127]
                try:
                    icon.update_menu()
                except Exception:
                    pass
            time.sleep(1)

    threading.Thread(target=engine.run, daemon=True).start()
    threading.Thread(target=updater, daemon=True).start()
    icon.run()


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--add", action="store_true", help="add a connected phone (console)")
    ap.add_argument("--add-gui", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--console", action="store_true", help="run without tray icon")
    ap.add_argument("--no-window", action="store_true", help="don't open the dashboard on start")
    ap.add_argument("--once", action="store_true", help="run one backup pass and exit")
    ap.add_argument("--install-startup", action="store_true")
    ap.add_argument("--remove-startup", action="store_true")
    a = ap.parse_args()

    setup_logging()
    if a.install_startup or a.remove_startup:
        set_startup(a.install_startup)
        return
    if a.add or a.add_gui:
        add_phone(gui=a.add_gui)
        return
    engine = Engine()
    if a.once:
        engine.tick()
        print("Status:", engine.status)
        return
    if not single_instance():
        get_dashboard().open_dashboard()   # already running: just show the window
        return
    start_dashboard(engine)
    if a.console:
        engine.notify = lambda m: log.info("NOTICE: %s", m)
        try:
            engine.run()
        except KeyboardInterrupt:
            pass
        return
    if not a.no_window:
        threading.Timer(1.5, get_dashboard().open_dashboard).start()
    try:
        run_tray(engine)
    except ImportError:
        log.warning("pystray/pillow not installed — running without tray icon.")
        engine.run()


if __name__ == "__main__":
    main()
