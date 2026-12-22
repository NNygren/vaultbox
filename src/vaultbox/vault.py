"""Read-only stats about the Vaultwarden data directory, plus signup lockdown."""
from __future__ import annotations

import calendar
import os
import sqlite3
import time
import subprocess
import urllib.request


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        if "icon_cache" in root:
            continue
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def stats(data_dir: str) -> dict:
    out = {"size": 0, "items": 0, "users": 0, "fingerprint": "", "ok": False, "email": "", "created_ts": None}
    out["size"] = dir_size(data_dir)
    db = os.path.join(data_dir, "db.sqlite3")
    if not os.path.exists(db):
        return out
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=2)
        try:
            out["users"] = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            items, newest = con.execute("SELECT COUNT(*), COALESCE(MAX(updated_at),'') FROM ciphers").fetchone()
            out["items"] = items
            fp = "%d:%s" % (items, newest)
            try:  # folders count as vault changes too
                n, newest_f = con.execute("SELECT COUNT(*), COALESCE(MAX(updated_at),'') FROM folders").fetchone()
                fp += "|%d:%s" % (n, newest_f)
            except sqlite3.Error:
                pass
            out["fingerprint"] = fp
            try:  # the (single) vault account: its email is the default notification address
                row = con.execute("SELECT email, created_at FROM users ORDER BY created_at LIMIT 1").fetchone()
                if row:
                    out["email"] = row[0] or ""
                    out["created_ts"] = calendar.timegm(time.strptime(str(row[1])[:19], "%Y-%m-%d %H:%M:%S"))
            except (sqlite3.Error, ValueError):
                pass
            out["ok"] = True
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return out


def alive(port: int = 8000) -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/alive" % port, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def sync_signups(env_file: str, users: int, restart=None) -> bool:
    """Signups stay open only until the first account exists. Returns True if changed."""
    try:
        with open(env_file) as f:
            lines = f.read().splitlines()
    except OSError:
        return False
    want = "false" if users > 0 else "true"
    changed = False
    for i, line in enumerate(lines):
        if line.startswith("SIGNUPS_ALLOWED=") and line.split("=", 1)[1].strip() != want:
            lines[i] = "SIGNUPS_ALLOWED=" + want
            changed = True
    if changed:
        with open(env_file, "w") as f:
            f.write("\n".join(lines) + "\n")
        (restart or (lambda: subprocess.run(["systemctl", "restart", "vaultwarden"], check=False)))()
    return changed
