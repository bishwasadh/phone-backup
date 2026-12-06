#!/usr/bin/env python3
"""
End-to-end tests for iPhone backups using a fake iPhone (tests/fake_ios.py).

Run from the repo root:   python3 tests/run_ios_tests.py
Your real config.json is never touched: everything runs in a temp folder.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FAKE_ADB = Path(__file__).resolve().parent / "fake_adb.py"
passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


def write(p: Path, data: bytes, mtime: int | None = None):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if mtime:
        os.utime(p, (mtime, mtime))


def files_in(d: Path):
    return sorted(str(p.relative_to(d)).replace("\\", "/") for p in d.rglob("*")
                  if p.is_file() and not p.name.startswith("_backup_index"))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="phonebackup-ios-"))
    ios, android, dest, data = tmp / "ios", tmp / "android", tmp / "dest", tmp / "data"
    localsend = tmp / "iphone" / "Video"            # like D:\iphone\Video
    for d in (ios, android, data):
        d.mkdir()
    (data / "config.json").write_text(json.dumps({
        "adb_path": str(FAKE_ADB), "dest_override": str(dest), "phones": {}, "wireless": True,
        "auto_name": {"iphone": "15 Pro Max"}, "iphone_skip_if_found_in": ["iphone"],
    }))
    env = dict(os.environ, PHONE_BACKUP_DATA=str(data), FAKE_PHONE_ROOT=str(android),
               PHONE_BACKUP_FAKE_IOS=str(ios), PHONE_BACKUP_PORT="8798")

    def run_once(extra=None):
        r = subprocess.run([sys.executable, str(REPO / "phone_backup.py"), "--once"],
                           env=dict(env, **(extra or {})), capture_output=True, text=True, timeout=120)
        return r.stdout + r.stderr

    cam = ios / "DCIM" / "100APPLE"
    t0 = 1_760_000_000
    same = os.urandom(2_000_000)
    renamed = os.urandom(1_500_000)
    write(cam / "IMG_0001.HEIC", os.urandom(300_000), t0)
    write(cam / "IMG_0001.AAE", b"<plist/>", t0)                      # edit sidecar: skipped
    write(ios / "DCIM" / ".MISC" / "info.plist", b"x", t0)            # hidden folder: skipped
    write(cam / "IMG_0002.MOV", os.urandom(3_000_000), t0 + 10)       # new -> copied
    write(cam / "IMG_0003.MOV", same, t0 + 20)                        # same bytes in LocalSend folder
    write(localsend / "IMG_0003.MOV", same, t0 + 999)
    write(cam / "IMG_0004.MOV", os.urandom(2_200_000), t0 + 30)       # re-encoded by LocalSend, same name+date
    write(localsend / "IMG_0004-2.mov", os.urandom(1_000_000), t0 + 30)
    write(cam / "IMG_0005.MP4", renamed, t0 + 40)                     # same bytes, LocalSend gave it another name
    write(localsend / "0E2021CB-DCEE-49AB-A0A2-FB07F6029B26.mp4", renamed, t0 + 41)
    write(cam / "IMG_0006.MOV", os.urandom(900_000), t0 + 50)         # same NAME as a LocalSend file but
    write(localsend / "IMG_0006.MOV", os.urandom(800_000), t0 - 86400 * 400)  # older, different video -> copy

    pd = dest / "15 Pro Max"
    print("1. iPhone is added automatically as '15 Pro Max' and backed up")
    out = run_once()
    cfg = json.loads((data / "config.json").read_text())
    udid = next((k for k, v in cfg["phones"].items() if v == "15 Pro Max"), None)
    check("phone added with the chosen name", udid is not None, str(cfg["phones"]))
    check("auto_name used up", "iphone" not in cfg.get("auto_name", {}))
    got = files_in(pd)
    expect = ["Pictures/IMG_0001.HEIC", "Videos/IMG_0002.MOV", "Videos/IMG_0006.MOV"]
    check("only new files copied, sorted like Android", got == expect, f"\n      got {got}\n{out[-800:]}")
    check("content identical", (pd / "Videos/IMG_0002.MOV").read_bytes() == (cam / "IMG_0002.MOV").read_bytes())
    check("file date preserved", int((pd / "Videos/IMG_0002.MOV").stat().st_mtime) == t0 + 10)
    db = sqlite3.connect(pd / "_backup_index.db")
    ew = {r[0].rsplit("/", 1)[-1]: r[1] for r in db.execute("SELECT remote, how FROM elsewhere")}
    db.close()
    check("LocalSend copy found by content", ew.get("IMG_0003.MOV") == "same content", str(ew))
    check("LocalSend re-encode found by name+date", ew.get("IMG_0004.MOV") == "same name and date", str(ew))
    check("renamed LocalSend copy found by content", ew.get("IMG_0005.MP4") == "same content", str(ew))
    check("LocalSend folder untouched", len(files_in(tmp / "iphone")) == 4)

    print("2. Second run copies nothing")
    out = run_once()
    check("nothing copied again", "files to copy" not in out, out[-400:])

    print("3. Interrupted copy resumes and is verified")
    big = cam / "IMG_0007.MOV"
    write(big, os.urandom(5_500_000), t0 + 60)
    remote = "/DCIM/100APPLE/IMG_0007.MOV"
    part_dir = pd / "_incomplete"
    part_dir.mkdir(exist_ok=True)
    (part_dir / (hashlib.sha1(remote.encode()).hexdigest()[:24] + ".part")).write_bytes(big.read_bytes()[:2_600_000])
    db = sqlite3.connect(pd / "_backup_index.db")
    db.execute("INSERT OR REPLACE INTO partial VALUES(?,?,?)", (remote, big.stat().st_size, t0 + 60))
    db.commit()
    db.close()
    out = run_once()
    check("resume used", "Resuming" in out, out[-400:])
    check("resumed file identical", (pd / "Videos/IMG_0007.MOV").read_bytes() == big.read_bytes())
    check("no leftover .part files", not any(part_dir.iterdir()))

    print("4. Unplugged mid-copy, finishes later")
    write(cam / "IMG_0008.MOV", os.urandom(6_000_000), t0 + 70)
    proc = subprocess.Popen([sys.executable, str(REPO / "phone_backup.py"), "--console"],
                            env=dict(env, PHONE_BACKUP_FAKE_IOS_SLOW="0.8"),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(2.0)
    (tmp / "fake_ios_unplugged").write_text("")
    time.sleep(2.0)
    proc.terminate()
    log = proc.communicate(timeout=20)[0]
    check("disconnect noticed", "disconnected" in log, log[-500:])
    check("file not finished while unplugged", not (pd / "Videos/IMG_0008.MOV").exists())
    (tmp / "fake_ios_unplugged").unlink()
    run_once()
    check("finished after reconnect", (pd / "Videos/IMG_0008.MOV").read_bytes() == (cam / "IMG_0008.MOV").read_bytes())

    print("5. Wi-Fi connection works the same")
    write(cam / "IMG_0009.HEIC", os.urandom(100_000), t0 + 80)
    out = run_once({"PHONE_BACKUP_FAKE_IOS_CONN": "Network"})
    check("copied over Wi-Fi", "via Wi-Fi" in out and (pd / "Pictures/IMG_0009.HEIC").exists(), out[-400:])

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
