"""
Fake iPhone used by the tests (selected by PHONE_BACKUP_FAKE_IOS=<folder>).

The folder acts as the iPhone's media root, so <folder>/DCIM/100APPLE/IMG_0001.HEIC
is /DCIM/100APPLE/IMG_0001.HEIC on the "phone". Mimics the async AFC calls that
iphone.py uses.

Env vars:
  PHONE_BACKUP_FAKE_IOS        media root folder (required)
  PHONE_BACKUP_FAKE_IOS_CONN   'USB' (default) or 'Network'
  A file named 'fake_ios_unplugged' next to the media root makes the phone disappear.
  PHONE_BACKUP_FAKE_IOS_SLOW   seconds to sleep per read (to watch progress)
"""
import asyncio
import hashlib
import os
from datetime import datetime
from pathlib import Path

ROOT = Path(os.environ["PHONE_BACKUP_FAKE_IOS"])
UDID = "00008130-FAKEUDID0001"


def list_devices():
    if (ROOT.parent / "fake_ios_unplugged").exists():
        return {}
    return {UDID: os.environ.get("PHONE_BACKUP_FAKE_IOS_CONN") or "USB"}


def _p(remote: str) -> Path:
    return ROOT / remote.lstrip("/")


class FakeAfc:
    def __init__(self):
        self.handles = {}
        self.n = 0

    async def stat(self, remote):
        p = _p(remote)
        if not p.exists():
            raise FileNotFoundError(remote)
        st = p.stat()
        return {"st_ifmt": "S_IFDIR" if p.is_dir() else "S_IFREG", "st_size": st.st_size,
                "st_mtime": datetime.fromtimestamp(int(st.st_mtime))}

    async def listdir(self, remote):
        return sorted(x.name for x in _p(remote).iterdir())

    async def fopen(self, remote, mode="r"):
        self.n += 1
        self.handles[self.n] = open(_p(remote), "rb")
        return self.n

    async def pread(self, h, size, offset):
        if not list_devices():
            raise ConnectionError("unplugged")
        slow = float(os.environ.get("PHONE_BACKUP_FAKE_IOS_SLOW") or 0)
        if slow:
            await asyncio.sleep(slow)
        f = self.handles[h]
        f.seek(offset)
        return f.read(size)

    async def fclose(self, h):
        f = self.handles.pop(h, None)
        if f:
            f.close()

    async def get_file_hash(self, remote):
        return hashlib.sha1(_p(remote).read_bytes()).digest()

    async def get_file_hash_range(self, remote, start, length):
        with open(_p(remote), "rb") as f:
            f.seek(start)
            return hashlib.sha1(f.read(length)).digest()
