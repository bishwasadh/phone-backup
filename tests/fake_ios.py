"""
Fake iPhone used by the tests (selected by PHONE_BACKUP_FAKE_IOS=<folder>).

The folder acts as the iPhone's media root, so <folder>/DCIM/100APPLE/IMG_0001.HEIC
is /DCIM/100APPLE/IMG_0001.HEIC on the "phone". Mimics the async AFC calls that
iphone.py uses.

Env vars:
  PHONE_BACKUP_FAKE_IOS        media root folder (required)
  PHONE_BACKUP_FAKE_IOS_CONN   'USB' (default) or 'Network'
  A file named 'fake_ios_unplugged' next to the media root makes the phone disappear.
  PHONE_BACKUP_FAKE_IOS_SLOW   seconds per MiB read (to watch progress)
  PHONE_BACKUP_FAKE_IOS_LATENCY  seconds of round-trip delay per AFC request, plus
                                 PHONE_BACKUP_FAKE_IOS_MBPS link speed (for speed tests)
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


LAT = float(os.environ.get("PHONE_BACKUP_FAKE_IOS_LATENCY") or 0)
MBPS = float(os.environ.get("PHONE_BACKUP_FAKE_IOS_MBPS") or 0)
_link = asyncio.Lock() if False else None


async def _wire(nbytes: int):
    """Simulate USB: fixed round-trip latency (parallel requests overlap) + shared bandwidth."""
    global _link
    if LAT:
        await asyncio.sleep(LAT)
    if MBPS and nbytes:
        if _link is None:
            _link = asyncio.Lock()
        async with _link:                      # one link: transfers queue up
            await asyncio.sleep(nbytes / (MBPS * 1e6))


class FakeAfc:
    def __init__(self):
        self.handles = {}
        self.n = 0

    async def stat(self, remote):
        await _wire(0)
        p = _p(remote)
        if not p.exists():
            raise FileNotFoundError(remote)
        st = p.stat()
        return {"st_ifmt": "S_IFDIR" if p.is_dir() else "S_IFREG", "st_size": st.st_size,
                "st_mtime": datetime.fromtimestamp(int(st.st_mtime))}

    async def listdir(self, remote):
        return sorted(x.name for x in _p(remote).iterdir())

    async def fopen(self, remote, mode="r"):
        await _wire(0)
        self.n += 1
        self.handles[self.n] = open(_p(remote), "rb")
        return self.n

    async def pread(self, h, size, offset):
        if not list_devices():
            raise ConnectionError("unplugged")
        slow = float(os.environ.get("PHONE_BACKUP_FAKE_IOS_SLOW") or 0)
        if slow:
            await asyncio.sleep(slow * size / (1 << 20))   # seconds per MiB
        f = self.handles[h]
        f.seek(offset)
        data = f.read(size)
        await _wire(len(data))
        if not list_devices():                 # cable pulled while the data was on its way
            raise ConnectionError("unplugged")
        return data

    async def fclose(self, h):
        await _wire(0)
        f = self.handles.pop(h, None)
        if f:
            f.close()

    async def get_file_hash(self, remote):
        return hashlib.sha1(_p(remote).read_bytes()).digest()

    async def get_file_hash_range(self, remote, start, length):
        with open(_p(remote), "rb") as f:
            f.seek(start)
            return hashlib.sha1(f.read(length)).digest()
