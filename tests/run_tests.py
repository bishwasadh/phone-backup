#!/usr/bin/env python3
"""
End-to-end tests for Phone Backup using a fake phone (tests/fake_adb.py).

Run from the repo root:   python3 tests/run_tests.py
Needs Linux, macOS, WSL or Git Bash (the fake phone uses sh/find/stat/dd).
Your real config.json is never touched: everything runs in a temp folder.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FAKE_ADB = Path(__file__).resolve().parent / "fake_adb.py"
PHONE_PATH = "/storage/emulated/0"
passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


def write(p: Path, size: int | None = None, text: str | None = None):
    p.parent.mkdir(parents=True, exist_ok=True)
    if text is not None:
        p.write_text(text)
    else:
        p.write_bytes(os.urandom(size))


def files_in(d: Path):
    return sorted(str(p.relative_to(d)).replace("\\", "/") for p in d.rglob("*")
                  if p.is_file() and not p.name.startswith("_backup_index"))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="phonebackup-test-"))
    phone, dest, data = tmp / "phone", tmp / "dest", tmp / "data"
    data.mkdir()
    os.chmod(FAKE_ADB, os.stat(FAKE_ADB).st_mode | stat.S_IEXEC)
    (data / "config.json").write_text(json.dumps({
        "adb_path": str(FAKE_ADB), "dest_override": str(dest),
        "phones": {"FAKE123": "Test Phone"}, "wireless": True,
    }))
    env = dict(os.environ, PHONE_BACKUP_DATA=str(data), FAKE_PHONE_ROOT=str(phone),
               PHONE_BACKUP_PORT="8799")

    def run_once():
        r = subprocess.run([sys.executable, str(REPO / "phone_backup.py"), "--once"],
                           env=env, capture_output=True, text=True, timeout=120)
        return r.stdout + r.stderr

    pd = dest / "Test Phone"

    # ---- fake phone contents
    write(phone / "DCIM/Camera/IMG_001.jpg", 300_000)
    write(phone / "DCIM/Camera/VID_001.mp4", 5_000_000)
    write(phone / "Android/media/com.whatsapp/Images/IMG_001.jpg", 3_000)  # same name, other file
    write(phone / "DCIM/.thumbnails/thumb.jpg", 1_000)                      # excluded name
    write(phone / "Android/data/com.app/cache.bin", 2_000)                  # excluded path
    write(phone / "Download/.trashed-1700000000-old.jpg", 500)              # excluded (trash)
    write(phone / "Download/My report: final?.pdf", text="hello")           # Windows-unsafe name
    write(phone / "Download/empty.txt", text="")
    write(phone / "Music/song.mp3", 4_000)
    write(phone / "Download/notes.weird", 10)

    print("1. First backup")
    run_once()
    got = files_in(pd)
    expect = ["Audio/song.mp3", "Documents/My report_ final_.pdf", "Documents/empty.txt",
              "Other/notes.weird", "Pictures/IMG_001 (2).jpg", "Pictures/IMG_001.jpg", "Videos/VID_001.mp4"]
    check("files sorted into type folders", got == expect, f"\n      got {got}")
    check("excluded folders/names not copied", not any("thumb" in g or "cache" in g or "trashed" in g for g in got))
    same = (pd / "Videos/VID_001.mp4").read_bytes() == (phone / "DCIM/Camera/VID_001.mp4").read_bytes()
    check("copied content identical", same)
    mt_src = int((phone / "Music/song.mp3").stat().st_mtime)
    check("file date preserved", int((pd / "Audio/song.mp3").stat().st_mtime) == mt_src)

    print("2. Second run copies nothing")
    out = run_once()
    check("no files copied again", "files to copy" not in out, out[-300:])

    print("3. File moved on the phone is not duplicated")
    (phone / "Pictures").mkdir()
    shutil.move(phone / "DCIM/Camera/IMG_001.jpg", phone / "Pictures/IMG_001.jpg")
    run_once()
    check("no duplicate after move", files_in(pd) == expect, str(files_in(pd)))

    print("4. Interrupted copy resumes and is identical")
    big = phone / "DCIM/Camera/VID_002.mp4"
    write(big, 7_000_000)
    remote = f"{PHONE_PATH}/DCIM/Camera/VID_002.mp4"
    part_dir = pd / "_incomplete"
    part_dir.mkdir(exist_ok=True)
    part = part_dir / (hashlib.sha1(remote.encode()).hexdigest()[:24] + ".part")
    part.write_bytes(big.read_bytes()[:2_500_000])
    st = big.stat()
    db = sqlite3.connect(pd / "_backup_index.db")
    db.execute("INSERT OR REPLACE INTO partial VALUES(?,?,?)", (remote, st.st_size, int(st.st_mtime)))
    db.commit()
    db.close()
    out = run_once()
    check("resume used", "Resuming" in out, out[-300:])
    check("resumed file identical", (pd / "Videos/VID_002.mp4").read_bytes() == big.read_bytes())
    check("no leftover .part files", not any(part_dir.iterdir()))

    print("5. File changed on phone is updated in place")
    time.sleep(1.1)
    with open(phone / "Music/song.mp3", "ab") as f:
        f.write(b"more")
    run_once()
    check("updated content", (pd / "Audio/song.mp3").read_bytes() == (phone / "Music/song.mp3").read_bytes())
    check("no second copy", [p.name for p in (pd / "Audio").iterdir()] == ["song.mp3"])

    print("6. Index lost: existing files are adopted, not duplicated")
    (pd / "_backup_index.db").unlink()
    run_once()
    check("no '(2)' copies created", not any(" (3)" in g for g in files_in(pd)), str(files_in(pd)))

    print("7. WhatsApp archive")
    wa = phone / "Android/media/com.whatsapp/WhatsApp"
    db1 = wa / "Databases/msgstore.db.crypt15"
    pic = wa / "Media/WhatsApp Images/IMG-WA0001.jpg"
    write(db1, 40_000)
    write(pic, 2_000)
    os.utime(db1, (1_700_000_000, 1_700_000_000))
    first = db1.read_bytes()
    run_once()
    arch = pd / "WhatsApp"
    apic = arch / "Media/WhatsApp Images/IMG-WA0001.jpg"
    check("media keeps WhatsApp layout", apic.is_file() and apic.read_bytes() == pic.read_bytes())
    check("no extra space used (hard link)", apic.is_file() and apic.stat().st_nlink >= 2)
    write(db1, 900)                                    # newer, much smaller backup
    pic.unlink()                                       # deleted on the phone
    run_once()
    versions = sorted(arch.glob("History/*/Databases/msgstore.db.crypt15"))
    contents = [v.read_bytes() for v in versions]
    check("old database kept next to new one", len(versions) == 2 and first in contents
          and db1.read_bytes() in contents, str(versions))
    check("deleted media stays in archive", apic.is_file())
    before = files_in(arch)
    run_once()
    check("re-run adds nothing", files_in(arch) == before)

    print("8. Dashboard API")
    write(phone / "DCIM/Camera/VID_slow.mp4", 6_000_000)
    env2 = dict(env, FAKE_ADB_SLOW="0.3")
    proc = subprocess.Popen([sys.executable, str(REPO / "phone_backup.py"), "--console"],
                            env=env2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = "http://127.0.0.1:8799"
        st = None
        for _ in range(40):
            time.sleep(0.5)
            try:
                st = json.load(urllib.request.urlopen(base + "/api/status", timeout=3))
                if st.get("progress"):
                    break
            except OSError:
                pass
        check("status endpoint works", st is not None)
        check("progress reported while copying", bool(st and st.get("progress")), str(st and st.get("status")))
        check("phone shown as connected", bool(st and st["phones"] and st["phones"][0]["connected"]))
        html = urllib.request.urlopen(base + "/", timeout=3).read()
        check("dashboard page served", b"Phone Backup" in html)

        def post(body):
            req = urllib.request.Request(base + "/api/action", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            return json.load(urllib.request.urlopen(req, timeout=5))
        check("pause action", post({"action": "pause"})["ok"])
        time.sleep(1)
        check("paused state", json.load(urllib.request.urlopen(base + "/api/status"))["paused"])
        post({"action": "resume"})
        check("settings save", post({"action": "save_settings", "settings": {
            "drive_label": "EAGET", "backup_folder": "Phone Backups", "sort_by_date": True,
            "wireless": True, "rescan_minutes": 5, "exclude_paths": ["Android/data"],
            "exclude_names": [".thumbnails"]}})["ok"])
        cfg = json.loads((data / "config.json").read_text())
        check("settings written to config.json", cfg["sort_by_date"] is True and cfg["rescan_minutes"] == 5)
        req = urllib.request.Request(base + "/api/action", data=b'{"action":"pause"}',
                                     headers={"Origin": "http://evil.example"})
        try:
            urllib.request.urlopen(req, timeout=5)
            check("foreign websites blocked", False)
        except urllib.error.HTTPError as e:
            check("foreign websites blocked", e.code == 403)
    finally:
        proc.terminate()
        proc.wait()

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
