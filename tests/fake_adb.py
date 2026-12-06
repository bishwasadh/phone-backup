#!/usr/bin/env python3
"""
Fake `adb` used by the tests. It pretends one phone (serial FAKE123) is plugged
in over USB and serves files from the folder in the FAKE_PHONE_ROOT env var as
if it were the phone's /storage/emulated/0.

Shell commands sent by phone_backup.py (find / stat / dd / md5sum) are run with
the local `sh`, so this needs Linux, macOS, WSL or Git Bash.

Env vars:
  FAKE_PHONE_ROOT   folder that acts as the phone's internal storage (required)
  FAKE_ADB_SLOW     seconds to sleep per MiB on exec-out (to watch progress)
"""
import os
import subprocess
import sys
import time

ROOT = os.environ["FAKE_PHONE_ROOT"]
PHONE = "/storage/emulated/0"
args = sys.argv[1:]
if args[:1] == ["-s"]:
    args = args[2:]
cmd = args[0] if args else ""

if cmd == "devices":
    print("List of devices attached\nFAKE123\tdevice\n")
    sys.exit(0)
if cmd in ("connect", "mdns", "disconnect", "tcpip"):
    print("failed: not supported by fake adb")
    sys.exit(1)
if cmd not in ("shell", "exec-out"):
    sys.exit(1)

remote = args[1]
canned = {
    "getprop ro.serialno": "FAKE123",
    "getprop ro.product.model": "FakePhone",
    "getprop service.adb.tcp.port": "5555",
}
for k, v in canned.items():
    if k in remote:
        print(v)
        sys.exit(0)
if "ip -f inet" in remote:
    print("    inet 192.168.1.50/24 brd 192.168.1.255 scope global wlan0")
    sys.exit(0)

out = subprocess.run(["sh", "-c", remote.replace(PHONE, ROOT)], stdout=subprocess.PIPE).stdout
out = out.replace(ROOT.encode(), PHONE.encode())
slow = float(os.environ.get("FAKE_ADB_SLOW") or 0)
if cmd == "exec-out" and slow:
    for i in range(0, len(out), 1 << 20):
        sys.stdout.buffer.write(out[i:i + (1 << 20)])
        sys.stdout.buffer.flush()
        time.sleep(slow)
else:
    sys.stdout.buffer.write(out)
