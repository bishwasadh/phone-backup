"""Turn the archived WhatsApp backup into web pages you can read offline.

Run "View WhatsApp.bat". The 64-digit key is typed into the exporter's hidden prompt and is
never saved. Output: <phone>/WhatsApp Viewer/ (readable by anyone who has the drive).
"""
from __future__ import annotations

import html
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import phone_backup as pb

INDEX = "_Chats.html"
EXPORTER = [sys.executable, "-m", "Whatsapp_Chat_Exporter"]


def backups(phone_dir: Path) -> list[Path]:
    """Archived main databases, newest first."""
    found = phone_dir.glob("WhatsApp/History/*/Databases/msgstore.db.crypt15")
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def link_media(src: Path, dst: Path):
    """Hard link the archived media into the viewer folder (no extra space on NTFS)."""
    for f in src.rglob("*"):
        if not f.is_file():
            continue
        t = dst / f.relative_to(src)
        if t.exists():
            continue
        t.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(f, t)
        except OSError:
            shutil.copy2(f, t)


def write_index(out: Path):
    pages = sorted((p for p in out.glob("*.html") if p.name != INDEX), key=lambda p: p.name.lower())
    items = "\n".join(f'<li><a href="{quote(p.name)}">{html.escape(p.stem)}</a></li>' for p in pages)
    (out / INDEX).write_text(f"""<!doctype html><meta charset="utf-8"><title>WhatsApp chats</title>
<style>body{{font:16px system-ui;max-width:40em;margin:2em auto;padding:0 1em}}input{{width:100%;padding:.6em;font:inherit}}
li{{margin:.4em 0}}</style>
<h1>{len(pages)} chats</h1><input placeholder="Search by name or number" oninput="
for(const l of document.querySelectorAll('li'))l.hidden=!l.textContent.toLowerCase().includes(this.value.toLowerCase())">
<ul>{items}</ul>""", encoding="utf-8")


def export(phone_dir: Path, db: Path, exporter=EXPORTER) -> bool:
    out = phone_dir / "WhatsApp Viewer"
    out.mkdir(exist_ok=True)
    for old in out.glob("*.html"):          # only our own generated pages
        old.unlink()
    plain = out / "msgstore.db"
    plain.unlink(missing_ok=True)
    (out / "WhatsApp").mkdir(exist_ok=True)
    print("Preparing photos and videos...")
    link_media(phone_dir / "WhatsApp" / "Media", out / "WhatsApp" / "Media")
    print("\nPaste your 64-digit key (right-click to paste). Nothing shows while you paste. Then press Enter.")
    try:
        # no -k: the exporter asks for the key itself, so it never appears on a command line
        r = subprocess.run([*exporter, "-a", "-b", str(db.resolve()), "-m", "WhatsApp", "-o", "."], cwd=out)
    finally:
        plain.unlink(missing_ok=True)       # don't leave the unlocked database behind
    if r.returncode != 0:
        return False
    write_index(out)
    return True


def main() -> int:
    root = pb.Engine().dest_root()
    phones = [p for p in root.iterdir() if p.is_dir() and backups(p)] if root and root.is_dir() else []
    if not phones:
        print("No WhatsApp archive found. Is the backup drive plugged in?")
        return 1
    phone = max(phones, key=lambda p: backups(p)[0].stat().st_mtime)
    found = backups(phone)
    print(f"{phone.name}: chat backups saved for these dates:")
    for i, db in enumerate(found, 1):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(db.stat().st_mtime))
        print(f"  {i}. {when}   {db.stat().st_size / 1e6:.1f} MB")
    pick = input("Number to open [Enter = newest]: ").strip()
    db = found[int(pick) - 1] if pick.isdigit() and 1 <= int(pick) <= len(found) else found[0]
    newer = [p for p in db.parent.glob("*increment*.crypt15") if p.stat().st_mtime > db.stat().st_mtime]
    if newer:
        print("\nNote: this date also has partial (increment) backups that the viewer can't read yet,\n"
              "so the latest messages may be missing.")
    if not export(phone, db):
        print("\nCould not open the backup. Check the key and try again.")
        return 1
    page = phone / "WhatsApp Viewer" / INDEX
    print(f"\nDone: {page}")
    pb.open_path(page)
    return 0


if __name__ == "__main__":
    sys.exit(main())
