#!/usr/bin/env python3
"""Tests for whatsapp_viewer.py with a stand-in exporter (no real key or database needed)."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("PHONE_BACKUP_DATA", tempfile.mkdtemp())
import whatsapp_viewer as wv  # noqa: E402

passed = failed = 0


def check(name, cond):
    global passed, failed
    passed, failed = passed + bool(cond), failed + (not cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")


phone = Path(tempfile.mkdtemp()) / "Phone"
db = phone / "WhatsApp/History/2026-01-01/Databases/msgstore.db.crypt15"
pic = phone / "WhatsApp/Media/WhatsApp Images/a.jpg"
for p in (db, pic):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(os.urandom(100))
fake = [sys.executable, "-c",
        "import pathlib; pathlib.Path('msgstore.db').write_text('x'); pathlib.Path('Mum & Dad.html').write_text('hi')"]
out = phone / "WhatsApp Viewer"
check("finds the archived database", wv.backups(phone) == [db])
check("export succeeds", wv.export(phone, db, fake))
check("media available to the pages", (out / "WhatsApp/Media/WhatsApp Images/a.jpg").is_file())
check("unlocked database removed", not (out / "msgstore.db").exists())
check("chat list written", "Mum &amp; Dad" in (out / wv.INDEX).read_text(encoding="utf-8"))
check("archive untouched", db.is_file() and pic.is_file())
bad = [sys.executable, "-c", "import pathlib,sys; pathlib.Path('msgstore.db').write_text('x'); sys.exit(5)"]
check("wrong key reported", not wv.export(phone, db, bad))
check("no database left after failure", not (out / "msgstore.db").exists())
print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
