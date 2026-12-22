"""Detect "unlocked" = a recent *authenticated* Bitwarden client request, from Caddy's JSON access log.

Just loading the login page makes unauthenticated API calls (/api/config, prelogin), so those do not
count. Caddy records the Authorization header's presence (value redacted); a request carrying one
means a signed-in client is talking to the server (web vault, app sync).
"""
from __future__ import annotations

import json
import os

API_PREFIXES = ("/api/", "/identity/", "/notifications/")


def last_activity_ts(path: str, tail_bytes: int = 65536):
    """Timestamp (epoch seconds) of the newest client API request in the log, or None."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                f.readline()  # drop partial line
            lines = f.read().splitlines()
    except OSError:
        return None
    best = None
    for raw in reversed(lines):
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        req = rec.get("request") or {}
        uri = req.get("uri") or ""
        authed = any(str(k).lower() == "authorization" for k in (req.get("headers") or {}))
        if authed and uri.startswith(API_PREFIXES) and "/api/alive" not in uri:
            ts = rec.get("ts")
            if isinstance(ts, (int, float)) and (best is None or ts > best):
                best = float(ts)
            break  # log is chronological: first match from the end is the newest
    return best


def is_unlocked(ts, now: float, idle_seconds: int) -> bool:
    return ts is not None and (now - ts) < idle_seconds


def last_request_ts(path: str):
    """Time of the newest request of any kind (web vault, portal, app). The log is append-only, so its mtime."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime if st.st_size else None
