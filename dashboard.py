"""Local dashboard for Phone Backup — served only to this PC (127.0.0.1)."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import phone_backup as pb

PORT = int(os.environ.get("PHONE_BACKUP_PORT") or 8765)
URL = f"http://127.0.0.1:{PORT}/"
HTML_PATH = pb.APP_DIR / "dashboard.html"


def open_dashboard():
    if pb.IS_WINDOWS:
        # Edge "app mode" = its own window without browser tabs/address bar.
        try:
            subprocess.Popen(f'start "" msedge --app={URL} --window-size=1180,860', shell=True,
                             creationflags=pb.NO_WINDOW)
            return
        except Exception:
            pass
    webbrowser.open(URL)


class Dashboard:
    def __init__(self, engine: pb.Engine):
        self.e = engine
        self.samples: deque = deque(maxlen=30)
        self.stats_cache: dict[str, tuple[float, dict]] = {}

    # ------------------------------------------------------------ data
    def phone_stats(self, name: str) -> dict:
        root = self.e.drive_root
        empty = {"files": 0, "size": 0, "last": None, "categories": {}}
        if not root:
            return empty
        key = str(root) + name
        hit = self.stats_cache.get(key)
        if hit and time.time() - hit[0] < 8:
            return hit[1]
        db = root / pb.safe_name(name) / "_backup_index.db"
        if not db.exists():
            return empty
        res = {"files": 0, "size": 0, "last": None, "categories": {}}
        try:
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
            for dest, size in con.execute("SELECT dest, size FROM files GROUP BY dest_key"):
                cat = dest.replace("\\", "/").split("/", 1)[0]
                c = res["categories"].setdefault(cat, {"count": 0, "size": 0})
                c["count"] += 1
                c["size"] += size or 0
                res["files"] += 1
                res["size"] += size or 0
            res["last"] = con.execute("SELECT MAX(copied_at) FROM files").fetchone()[0]
            try:   # files found already on the drive (e.g. sent with LocalSend); table may not exist yet
                res["elsewhere"] = con.execute("SELECT COUNT(*) FROM elsewhere").fetchone()[0]
            except sqlite3.Error:
                res["elsewhere"] = 0
            con.close()
        except sqlite3.Error:
            return empty
        self.stats_cache[key] = (time.time(), res)
        return res

    def speed(self) -> float:
        now = time.time()
        self.samples.append((now, self.e.bytes_written))
        old = [s for s in self.samples if now - s[0] >= 3]
        base = old[-1] if old else self.samples[0]
        dt = now - base[0]
        return (self.e.bytes_written - base[1]) / dt if dt > 0.5 else 0.0

    def log_tail(self, n=80) -> list[str]:
        try:
            with open(pb.LOG_PATH, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 20000))
                return f.read().decode("utf-8", "replace").splitlines()[-n:]
        except OSError:
            return []

    def status(self) -> dict:
        e = self.e
        cfg = e.cfg
        drive = {"label": cfg["drive_label"], "ok": bool(e.drive_root),
                 "path": str(e.drive_root) if e.drive_root else None}
        if e.drive_root:
            try:
                du = pb.shutil.disk_usage(e.drive_root.anchor or e.drive_root)
                drive.update(free=du.free, total=du.total)
            except OSError:
                pass
        prog = dict(e.progress) if e.progress else None
        spd = self.speed()
        if prog:
            done = prog["bytes_done"] + prog.get("file_done", 0)
            prog["done"] = done
            prog["speed"] = spd
            prog["eta"] = (prog["bytes_total"] - done) / spd if spd > 1000 else None
        phones = []
        for sn, name in cfg["phones"].items():
            info = e.present_info.get(sn)
            phones.append({"serial": sn, "name": name, "model": e.models.get(sn, ""),
                           "connected": bool(info), "via": info["via"] if info else None,
                           "kind": e.kinds.get(sn, "android"), "needs_trust": sn in e.needs_trust,
                           "stats": self.phone_stats(name)})
        return {
            "status": e.status, "paused": e.paused.is_set(), "drive": drive,
            "progress": prog, "phones": phones,
            "unknown": [{"serial": s, "model": m} for s, m in e.unknown.items()],
            "recent": list(e.recent)[:40], "errors": list(e.errors), "log": self.log_tail(),
            "ios_problem": e.ios_problem,
            "settings": {k: cfg[k] for k in ("drive_label", "backup_folder", "sort_by_date", "wireless",
                                             "rescan_minutes", "exclude_paths", "exclude_names")},
            "now": time.time(),
        }

    # ------------------------------------------------------------ actions
    def update_config(self, fn):
        cfg = pb.load_config()
        fn(cfg)
        pb.save_json(pb.CONFIG_PATH, cfg)
        self.e.cfg = cfg
        self.e.cfg_mtime = pb.CONFIG_PATH.stat().st_mtime
        self.stats_cache.clear()

    def action(self, a: dict) -> dict:
        e = self.e
        kind = a.get("action")
        if kind == "pause":
            e.paused.set()
        elif kind == "resume":
            e.paused.clear()
        elif kind == "backup_now":
            e.paused.clear()
            e.backup_now()
        elif kind == "open_folder":
            if e.drive_root:
                p = e.drive_root
                if a.get("serial") in e.cfg["phones"]:
                    p = p / pb.safe_name(e.cfg["phones"][a["serial"]])
                    if a.get("category"):
                        p = p / a["category"]
                if p.exists():
                    pb.open_path(p)
        elif kind == "open_log":
            pb.open_path(pb.LOG_PATH)
        elif kind in ("add_phone", "rename_phone"):
            name = (a.get("name") or "").strip()
            if not name or not a.get("serial"):
                return {"ok": False, "error": "Name is required"}
            self.update_config(lambda c: c["phones"].__setitem__(a["serial"], name))
            e.warned_unknown.discard(a["serial"])
            e.backup_now()
        elif kind == "remove_phone":
            self.update_config(lambda c: c["phones"].pop(a.get("serial"), None))
        elif kind == "save_settings":
            s = a.get("settings", {})

            def apply(c):
                c["drive_label"] = str(s.get("drive_label", c["drive_label"])).strip() or c["drive_label"]
                c["backup_folder"] = str(s.get("backup_folder", c["backup_folder"])).strip() or c["backup_folder"]
                c["sort_by_date"] = bool(s.get("sort_by_date"))
                c["wireless"] = bool(s.get("wireless"))
                c["rescan_minutes"] = max(1, int(s.get("rescan_minutes") or 10))
                c["exclude_paths"] = [x.strip() for x in s.get("exclude_paths", []) if x.strip()]
                c["exclude_names"] = [x.strip() for x in s.get("exclude_names", []) if x.strip()]
            try:
                self.update_config(apply)
            except (ValueError, TypeError) as ex:
                return {"ok": False, "error": str(ex)}
        else:
            return {"ok": False, "error": "unknown action"}
        return {"ok": True}

    # ------------------------------------------------------------ server
    def serve(self):
        dash = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, code, body: bytes, ctype):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path in ("/", "/index.html"):
                    self.send(200, HTML_PATH.read_bytes(), "text/html; charset=utf-8")
                elif self.path.startswith("/api/status"):
                    self.send(200, json.dumps(dash.status()).encode(), "application/json")
                else:
                    self.send(404, b"not found", "text/plain")

            def do_POST(self):
                # only accept requests from our own page
                origin = self.headers.get("Origin", "")
                if origin and not origin.startswith(f"http://127.0.0.1:{PORT}"):
                    self.send(403, b"forbidden", "text/plain")
                    return
                if self.path != "/api/action":
                    self.send(404, b"not found", "text/plain")
                    return
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    data = json.loads(self.rfile.read(n) or b"{}")
                    res = dash.action(data)
                except Exception as ex:
                    pb.log.exception("dashboard action failed")
                    res = {"ok": False, "error": str(ex)}
                self.send(200, json.dumps(res).encode(), "application/json")

        try:
            srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
        except OSError as ex:
            pb.log.error("Dashboard could not start on port %d: %s", PORT, ex)
            return
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        pb.log.info("Dashboard at %s", URL)
