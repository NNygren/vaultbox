"""Backup bookkeeping and passphrase-encrypted archive creation."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time

from . import config as C

INCLUDE = ("rsa_key.pem", "rsa_key.pub.pem", "config.json", "attachments", "sends")


def _rec_path(state_dir=None):
    return os.path.join(state_dir or C.STATE_DIR, "backup.json")


def load_record(state_dir=None) -> dict:
    try:
        with open(_rec_path(state_dir)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def mark_done(fingerprint: str, now=None, state_dir=None) -> None:
    d = state_dir or C.STATE_DIR
    os.makedirs(d, exist_ok=True)
    tmp = _rec_path(d) + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"ts": now or time.time(), "fingerprint": fingerprint}, f)
    os.replace(tmp, _rec_path(d))


def status(cfg: dict, vstats: dict, now: float, state_dir=None) -> dict:
    """A reminder is due only if the vault CHANGED since the last backup AND the interval has elapsed.

    The clock starts at the last backup, or, if there has never been one, when the vault account was
    created. A vault with no changes never nags, and a brand-new vault is not nagged immediately.
    """
    rec = load_record(state_dir)
    last = rec.get("ts")
    has_data = vstats.get("items", 0) > 0
    changed = bool(vstats.get("ok")) and vstats.get("fingerprint") != rec.get("fingerprint") and (has_data or last is not None)
    base = last if last is not None else vstats.get("created_ts")
    interval = float(cfg["backup_interval_days"]) * 86400
    due = bool(interval and changed and base is not None and (now - base) >= interval)
    return {"last_ts": last, "age_days": None if last is None else (now - last) / 86400.0,
            "changed": changed, "due": due, "off": not interval}


def create_archive(data_dir: str, dest_tar: str) -> None:
    """Consistent tar.gz: SQLite online-backup copy of the DB + keys, attachments, sends."""
    with tempfile.TemporaryDirectory(prefix="vbk-") as tmp:
        src_db = os.path.join(data_dir, "db.sqlite3")
        copy_db = os.path.join(tmp, "db.sqlite3")
        if os.path.exists(src_db):
            src = sqlite3.connect("file:%s?mode=ro" % src_db, uri=True, timeout=10)
            dst = sqlite3.connect(copy_db)
            with dst:
                src.backup(dst)
            dst.close()
            src.close()
        with tarfile.open(dest_tar, "w:gz") as tar:
            if os.path.exists(copy_db):
                tar.add(copy_db, arcname="db.sqlite3")
            for name in INCLUDE:
                p = os.path.join(data_dir, name)
                if os.path.exists(p):
                    tar.add(p, arcname=name)


def encrypt_file(src: str, dst: str, passphrase: str) -> None:
    env = dict(os.environ, VAULTBOX_BACKUP_PASS=passphrase)
    subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-salt",
         "-in", src, "-out", dst, "-pass", "env:VAULTBOX_BACKUP_PASS"],
        check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def decrypt_file(src: str, dst: str, passphrase: str) -> None:
    env = dict(os.environ, VAULTBOX_BACKUP_PASS=passphrase)
    subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "600000",
         "-in", src, "-out", dst, "-pass", "env:VAULTBOX_BACKUP_PASS"],
        check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_encrypted_backup(data_dir: str, passphrase: str, workdir: str | None = None) -> str:
    """Returns path to the .enc file; caller streams it then deletes it."""
    workdir = workdir or "/var/tmp"
    os.makedirs(workdir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M")
    fd, tar_path = tempfile.mkstemp(prefix="vbk-", suffix=".tar.gz", dir=workdir)
    os.close(fd)
    out = os.path.join(workdir, "vaultbox-backup-%s.tar.gz.enc" % stamp)
    try:
        create_archive(data_dir, tar_path)
        encrypt_file(tar_path, out, passphrase)
    finally:
        os.unlink(tar_path)
    os.chmod(out, 0o600)
    return out
