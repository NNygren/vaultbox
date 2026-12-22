"""ntfy + SMTP notifications with de-duplication and retry when offline."""
from __future__ import annotations

import json
import os
import smtplib
import ssl
import urllib.request
from email.message import EmailMessage

from . import config as C

RETRY_SECONDS = 600
# alert key -> repeat interval in seconds (None = once per occurrence)
REPEAT = {"low_battery": None, "critical_battery": None, "backup_due": None, "vault_down": 6 * 3600}  # backup_due repeats once per configured interval


def send_ntfy(cfg: dict, title: str, body: str) -> None:
    n = cfg["ntfy"]
    req = urllib.request.Request(
        "%s/%s" % (n["server"].rstrip("/"), n["topic"]),
        data=body.encode(),
        headers={"Title": title, "Tags": "lock", "Priority": "high"},
        method="POST")
    with urllib.request.urlopen(req, timeout=15):
        pass


def send_email(cfg: dict, title: str, body: str) -> None:
    s = cfg["smtp"]
    msg = EmailMessage()
    msg["Subject"] = "[VaultBox] " + title
    msg["From"] = s["sender"] or s["user"] or ("vaultbox@%s.local" % cfg["hostname"])
    msg["To"] = cfg["notify_email"]
    msg.set_content(body)
    if int(s["port"]) == 465:
        smtp = smtplib.SMTP_SSL(s["host"], 465, timeout=20, context=ssl.create_default_context())
    else:
        smtp = smtplib.SMTP(s["host"], int(s["port"]), timeout=20)
    with smtp:
        if s["starttls"] and int(s["port"]) != 465:
            smtp.starttls(context=ssl.create_default_context())
        if s["user"]:
            smtp.login(s["user"], s["password"])
        smtp.send_message(msg)


def channels(cfg: dict) -> list:
    out = []
    if cfg["ntfy"]["topic"]:
        out.append(("ntfy", send_ntfy))
    if cfg["notify_email"] and cfg["smtp"]["host"]:
        out.append(("email", send_email))
    return out


def backup_instructions(snap: dict, cfg: dict) -> str:
    """Email/ntfy body for the backup reminder: what changed and exactly how to back up.
    The portal password is deliberately NOT included (email is not a safe place for it)."""
    ip = (snap.get("net") or {}).get("ip") or "<address shown on the VaultBox screen>"
    host = cfg["hostname"]
    age = snap["backup"].get("age_days")
    since = "has never been backed up" if age is None else "was last backed up %d days ago" % age
    return (
        "Your VaultBox vault has changed and %s.\n\n"
        "To back it up:\n"
        "  1. Join the same Wi-Fi as VaultBox. If that is not possible, press the VaultBox button twice, join\n"
        "     its \"%s\" Wi-Fi, and use https://%s/vaultbox/ below.\n"
        "  2. Open https://%s/vaultbox/   (or https://%s.local/vaultbox/)\n"
        "  3. Sign in. Username: admin. The password was shown when VaultBox was installed; to look it up,\n"
        "     run:  ssh pi@%s \"sudo grep portal_password /etc/vaultbox/config.json\"\n"
        "  4. Open Backup, choose a passphrase (keep it safe, it cannot be recovered), and tap\n"
        "     Create and download.\n\n"
        "You only get this reminder when the vault has changed. If you do not back up, the next reminder\n"
        "comes in %d days." % (since, cfg["ap_ssid"], cfg["ap_address"], ip, host, ip, cfg["backup_interval_days"]))


def compute_alerts(snap: dict, cfg: dict) -> dict:
    """Active alerts: key -> (title, message). Pure function of the snapshot."""
    alerts = {}
    b = snap["battery"]
    if b.get("ok") and b.get("plugged") is not True and b.get("level") is not None:
        lvl = b["level"]
        if lvl <= cfg["critical_battery_pct"]:
            alerts["critical_battery"] = ("Battery critical", "Battery at %d%%. Shutting down soon; plug in power." % lvl)
        elif lvl <= cfg["low_battery_pct"]:
            alerts["low_battery"] = ("Battery low", "Battery at %d%% and not charging. Plug in power." % lvl)
    bk = snap["backup"]
    if bk.get("due"):
        alerts["backup_due"] = ("Vault backup due", backup_instructions(snap, cfg))
    if snap["vault"].get("down"):
        alerts["vault_down"] = ("Vaultwarden is down", "The Vaultwarden service is not responding.")
    return alerts


class Alerter:
    def __init__(self, state_dir=None, send_hooks=None):
        self.path = os.path.join(state_dir or C.STATE_DIR, "notify.json")
        self.hooks = send_hooks  # name -> callable, for tests
        try:
            with open(self.path) as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.path)

    def process(self, alerts: dict, cfg: dict, now: float) -> list:
        """Send due notifications. Returns keys sent this call."""
        sent_now = []
        changed = False
        for key in list(self.state):
            if key not in alerts:
                del self.state[key]
                changed = True
        # low battery clears only with hysteresis
        for key, (title, body) in alerts.items():
            st = self.state.get(key, {})
            repeat = REPEAT.get(key)
            if key == "backup_due":
                repeat = cfg["backup_interval_days"] * 86400
            due = not st.get("sent") or (repeat is not None and now - st["sent"] >= repeat)
            if not due or now - st.get("attempt", 0) < RETRY_SECONDS:
                continue
            chans = channels(cfg)
            ok = True
            for name, fn in chans:
                fn = (self.hooks or {}).get(name, fn)
                try:
                    fn(cfg, title, body)
                except Exception:
                    ok = False
            st["attempt"] = now
            if ok:  # no channels configured counts as delivered (display still shows it)
                st["sent"] = now
                sent_now.append(key)
            self.state[key] = st
            changed = True
        if changed:
            self._save()
        return sent_now
