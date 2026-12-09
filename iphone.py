"""
iPhone support for Phone Backup.

Talks to iPhones through Apple's AFC file service (the same one Windows Photos
uses) with the `pymobiledevice3` library. Only the camera roll (/DCIM) and
apps with file sharing are reachable — Apple does not expose anything else.

Needs on Windows: the "Apple Devices" app (or iTunes), which installs the Apple
Mobile Device Service that lists iPhones over USB and Wi-Fi.

pymobiledevice3 is async; the Engine is plain threads. A private event loop runs
in a daemon thread and `call()` runs one coroutine on it and waits.

Tests: set PHONE_BACKUP_FAKE_IOS=<folder> to use tests/fake_ios.py instead of a
real phone (the folder acts as the iPhone's media root).
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import posixpath
import sys
import threading
from pathlib import Path

FAKE_ROOT = os.environ.get("PHONE_BACKUP_FAKE_IOS")
AVAILABLE = False
IMPORT_ERROR = ""

if FAKE_ROOT:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
    import fake_ios as _backend          # noqa: E402
    AVAILABLE = True
else:
    try:
        from pymobiledevice3 import usbmux as _usbmux
        from pymobiledevice3 import exceptions as _exc
        from pymobiledevice3.lockdown import create_using_usbmux as _create_lockdown
        from pymobiledevice3.services.afc import AfcService as _Afc
        AVAILABLE = True
    except Exception as ex:  # not installed / broken install
        IMPORT_ERROR = f"{type(ex).__name__}: {ex}"


class NeedsTrust(Exception):
    """Phone is locked or the 'Trust This Computer' prompt has not been accepted yet."""


class NoAppleService(Exception):
    """Apple Mobile Device Service is not installed or not running."""


# --------------------------------------------------------------------------- loop
_loop: asyncio.AbstractEventLoop | None = None
_loop_lock = threading.Lock()


def _get_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True, name="iphone-loop").start()
    return _loop


def call(coro, timeout: float = 120):
    return asyncio.run_coroutine_threadsafe(coro, _get_loop()).result(timeout)


def submit(coro):
    """Start a coroutine on the iPhone loop and return a concurrent.futures.Future at once."""
    return asyncio.run_coroutine_threadsafe(coro, _get_loop())


PIECE = 4 * 1024 * 1024   # one AFC read request (library maximum)


def _translate(ex: BaseException) -> BaseException:
    """Turn library errors into the few cases the engine cares about."""
    if FAKE_ROOT:
        return ex
    if isinstance(ex, (_exc.PairingDialogResponsePendingError, _exc.PasswordRequiredError,
                       _exc.NotTrustedError, _exc.UserDeniedPairingError, _exc.NotPairedError)):
        return NeedsTrust(type(ex).__name__)
    if isinstance(ex, _exc.ConnectionFailedToUsbmuxdError):
        return NoAppleService(str(ex))
    return ex


# --------------------------------------------------------------------------- discovery
async def _list():
    if FAKE_ROOT:
        return _backend.list_devices()
    res: dict[str, str] = {}
    for d in await _usbmux.list_devices():
        kind = "USB" if d.is_usb else "Network"
        if d.serial not in res or kind == "USB":
            res[d.serial] = kind
    return res


def list_devices() -> dict[str, str]:
    """{udid: 'USB' | 'Network'} — USB preferred when a phone shows up both ways."""
    try:
        return call(_list(), timeout=15)
    except Exception as ex:
        raise _translate(ex) from ex


# --------------------------------------------------------------------------- session
class Session:
    """One connection to one iPhone (lockdown + AFC). Not thread-safe; use from the engine thread."""

    def __init__(self, udid: str, conn: str):
        self.udid, self.conn = udid, conn
        self.lockdown = None
        self.afc = None
        self.info: dict = {}
        self._open_handles: dict[str, int] = {}
        self._handle_locks: dict[str, asyncio.Lock] = {}

    # ---- open / close
    async def _open(self, with_afc: bool):
        if FAKE_ROOT:
            self.afc = _backend.FakeAfc()
            self.info = {"DeviceName": "Fake iPhone", "ProductType": "iPhone16,2", "Model": "iPhone 15 Pro Max"}
            return
        self.lockdown = await _create_lockdown(serial=self.udid, connection_type=self.conn, autopair=True)
        self.info = dict(self.lockdown.short_info)
        try:
            self.info["Model"] = self.lockdown.display_name
        except Exception:
            self.info["Model"] = self.info.get("ProductType") or "iPhone"
        if with_afc:
            self.afc = _Afc(self.lockdown)
            await self.afc.__aenter__()

    def open(self, with_afc: bool = True):
        try:
            call(self._open(with_afc), timeout=60)
        except Exception as ex:
            self.close()
            raise _translate(ex) from ex
        return self

    async def _close(self):
        for h in list(self._open_handles.values()):
            try:
                await self.afc.fclose(h)
            except Exception:
                pass
        self._open_handles.clear()
        if self.afc is not None and not FAKE_ROOT:
            try:
                await self.afc.aclose()
            except Exception:
                pass
        if self.lockdown is not None:
            try:
                await self.lockdown.close()
            except Exception:
                pass
        self.afc = self.lockdown = None

    def close(self):
        try:
            call(self._close(), timeout=20)
        except Exception:
            pass

    @property
    def model(self) -> str:
        return self.info.get("Model") or self.info.get("DeviceName") or "iPhone"

    # ---- Wi-Fi
    def enable_wifi(self) -> bool:
        """Ask the phone to also show up over Wi-Fi (same as Apple Devices' 'Show when on Wi-Fi')."""
        if FAKE_ROOT or self.lockdown is None:
            return True
        try:
            call(self.lockdown.set_enable_wifi_connections(True), timeout=20)
            return True
        except Exception:
            return False

    # ---- scan
    async def _scan(self, roots: list[str], skip_ext: set[str]):
        afc = self.afc
        out: list[tuple[str, int, int]] = []
        stack = []
        for r in roots:
            try:
                st = await afc.stat(r)
                if st.get("st_ifmt") == "S_IFDIR":
                    stack.append(r)
            except Exception:
                continue
        while stack:
            d = stack.pop()
            try:
                names = [n for n in await afc.listdir(d) if n not in ("", ".", "..")]
            except Exception:
                continue
            names = [n for n in names if not n.startswith(".")]
            for i in range(0, len(names), 128):  # stat in parallel batches (AFC multiplexes requests)
                batch = names[i:i + 128]
                paths = [posixpath.join(d, n) for n in batch]
                stats = await asyncio.gather(*(afc.stat(p) for p in paths), return_exceptions=True)
                for p, n, st in zip(paths, batch, stats):
                    if isinstance(st, BaseException):
                        continue
                    if st.get("st_ifmt") == "S_IFDIR":
                        stack.append(p)
                    elif st.get("st_ifmt") == "S_IFREG":
                        ext = n.rsplit(".", 1)[-1].lower() if "." in n else ""
                        if ext in skip_ext:
                            continue
                        mt = st["st_mtime"]
                        mtime = int(mt.timestamp()) if hasattr(mt, "timestamp") else int(mt)
                        out.append((p, int(st["st_size"]), mtime))
        return out

    def scan(self, roots: list[str], skip_ext: set[str]) -> list[tuple[str, int, int]]:
        try:
            return call(self._scan(roots, skip_ext), timeout=1800)
        except Exception as ex:
            raise ConnectionError(str(ex)) from ex

    # ---- parallel reads (used by the engine)
    async def _handle(self, remote: str) -> int:
        h = self._open_handles.get(remote)
        if h is not None:
            return h
        lock = self._handle_locks.setdefault(remote, asyncio.Lock())
        async with lock:
            h = self._open_handles.get(remote)
            if h is None:
                h = await self.afc.fopen(remote, "r")
                self._open_handles[remote] = h
            return h

    async def _fetch(self, remote: str, offset: int, length: int) -> bytes:
        """Read [offset, offset+length) with all 4 MiB pieces requested at once."""
        h = await self._handle(remote)
        end = offset + length
        parts = await asyncio.gather(*(self.afc.pread(h, min(PIECE, end - o), o)
                                       for o in range(offset, end, PIECE)))
        return b"".join(parts)

    def fetch(self, remote: str, offset: int, length: int):
        """Non-blocking: returns a Future with the bytes."""
        return submit(self._fetch(remote, offset, length))

    async def _release(self, remote: str):
        self._handle_locks.pop(remote, None)
        h = self._open_handles.pop(remote, None)
        if h is not None:
            try:
                await self.afc.fclose(h)
            except Exception:
                pass

    def release(self, remote: str):
        """Close the file's handle (non-blocking)."""
        submit(self._release(remote))

    # ---- simple sequential read (kept for tools/tests)
    async def _read(self, remote: str, offset: int, size: int) -> bytes:
        h = self._open_handles.get(remote)
        if h is None:
            for old in list(self._open_handles):          # keep one file open at a time
                try:
                    await self.afc.fclose(self._open_handles.pop(old))
                except Exception:
                    pass
            h = await self.afc.fopen(remote, "r")
            self._open_handles[remote] = h
        return await self.afc.pread(h, size, offset)

    def read(self, remote: str, offset: int, size: int) -> bytes:
        return call(self._read(remote, offset, size), timeout=120)

    def done_with(self, remote: str):
        h = self._open_handles.pop(remote, None)
        if h is not None:
            try:
                call(self.afc.fclose(h), timeout=20)
            except Exception:
                pass

    # ---- hashes (computed on the phone)
    def sha1(self, remote: str) -> str:
        return call(self.afc.get_file_hash(remote), timeout=1800).hex()

    def sha1_range(self, remote: str, start: int, length: int) -> str:
        if length <= 0:
            return hashlib.sha1(b"").hexdigest()
        return call(self.afc.get_file_hash_range(remote, start, length), timeout=300).hex()

    def alive(self) -> bool:
        try:
            return self.udid in list_devices()
        except Exception:
            return False
