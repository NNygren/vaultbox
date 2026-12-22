"""Main supervisor loop: battery, charge cap, vault stats, alerts, e-ink display."""
from __future__ import annotations

import json
import os
import signal
import statistics
import subprocess
import time

from . import activity, backups, charge, config as C, display, notify, pisugar, vault

TICK = 5.0
LEVEL_WINDOW = 60.0  # seconds of readings the battery % is the median of
LEVEL_SETTLE = 60.0  # seconds to ignore readings after a plug or unplug
STATS_EVERY = 60.0


def flag_path(name: str) -> str:
    return os.path.join(C.RUN_DIR, name)


def pop_flag(name: str) -> bool:
    p = flag_path(name)
    if os.path.exists(p):
        try:
            os.unlink(p)
        except OSError:
            pass
        return True
    return False


def read_net(cfg: dict) -> dict:
    try:
        with open(flag_path("net.json")) as f:
            n = json.load(f)
    except (OSError, ValueError):
        n = {"mode": "none"}
    ip = n.get("ip")
    if not ip:
        try:
            out = subprocess.run(["ip", "-4", "-o", "addr", "show", "wlan0"], capture_output=True, text=True, timeout=3).stdout
            for tok in out.split():
                if "/" in tok and tok[0].isdigit():
                    ip = tok.split("/")[0]
                    break
        except Exception:
            ip = None
    if n.get("mode") == "ap":
        ip = cfg["ap_address"]
    return {"mode": n.get("mode", "none"), "ssid": n.get("ssid"), "ip": ip,
            "fresh": bool(n.get("fresh")), "stations": int(n.get("stations") or 0)}


class Daemon:
    def __init__(self, ps=None, panel=None, clock=time.time, monotonic=time.monotonic):
        self.cfg = C.load()
        self.ps = ps or pisugar.PiSugar(self.cfg["pisugar_host"], self.cfg["pisugar_port"], socket_path=self.cfg["pisugar_socket"])
        self.panel = panel or display.make_panel()
        self.clock = clock
        self.monotonic = monotonic  # idle timing must survive the clock being set at boot
        self.busy_at = monotonic()
        self.busy_mode = None
        self.charger = charge.ChargeController(self.ps)
        self.alerter = notify.Alerter()
        self.dm = display.DisplayManager(self.panel, self.cfg, clock)
        self.vstats = {"size": 0, "items": 0, "users": 0, "ok": False, "fingerprint": ""}
        self.vstats_at = -1e9
        self.vw_down_ticks = 0
        self.crit_ticks = 0
        self.stop = False
        self.shutting_down = False
        self.level = None
        self.level_samples = []  # (time, raw %)
        self.settle_until = 0.0
        self.last_plugged = None
        self.last_ip = None
        self.last_mode = None
        self.view_until = 0.0

    def smooth_level(self, raw, plugged, now):
        """Median of the last minute. The % is voltage-derived: it jumps by several points with load, and
        right after plugging or unplugging, so hold the old value until that has passed."""
        if self.last_plugged is not None and plugged != self.last_plugged:
            self.level_samples = []
            self.settle_until = now + LEVEL_SETTLE
        self.last_plugged = plugged
        self.level_samples = [(t, v) for t, v in self.level_samples if now - t < LEVEL_WINDOW] + [(now, raw)]
        if self.level is None or now >= self.settle_until:
            self.level = statistics.median(v for _, v in self.level_samples)
        return self.level

    # -- data gathering -------------------------------------------------
    def snapshot(self) -> dict:
        now = self.clock()
        cfg = self.cfg
        bat = self.ps.status()
        raw_bat = dict(bat)
        if bat.get("ok") and bat.get("level") is not None:
            bat = dict(bat, level=self.smooth_level(bat["level"], bat.get("plugged"), now), raw_level=bat["level"])
        if now - self.vstats_at >= STATS_EVERY:
            self.vstats = vault.stats(cfg["vw_data_dir"])
            self.vstats_at = now
            if self.vstats["ok"]:
                vault.sync_signups(cfg["vw_env_file"], self.vstats["users"])
        alive = vault.alive()
        self.vw_down_ticks = 0 if alive else self.vw_down_ticks + 1
        ts = activity.last_activity_ts(cfg["access_log"])
        net = read_net(cfg)
        snap = {
            "ts": now,
            "mode": "ap" if (net["mode"] == "ap" or (net["mode"] == "none" and net["fresh"])) else "normal",
            "battery": bat,
            "charge_mode": None,
            "net": net,
            "vault": dict(self.vstats, down=self.vw_down_ticks >= 3),
            "backup": backups.status(cfg, self.vstats, now),
            "unlocked": activity.is_unlocked(ts, now, cfg["idle_lock_seconds"]),
            "last_activity": ts,
            "travel_mode": cfg["travel_mode"],
        }
        snap["charge_mode"] = self.charger.apply(cfg, raw_bat)
        alerts = notify.compute_alerts(snap, cfg)
        snap["alert_keys"] = sorted(alerts)
        snap["alerts"] = [t for t, _ in alerts.values()]
        snap["_alerts"] = alerts
        return snap

    def publish(self, snap: dict) -> None:
        os.makedirs(C.RUN_DIR, exist_ok=True)
        out = {k: v for k, v in snap.items() if not k.startswith("_")}
        tmp = flag_path("state.json.tmp")
        with open(tmp, "w") as f:
            json.dump(out, f)
        os.replace(tmp, flag_path("state.json"))

    # -- actions ----------------------------------------------------------
    def idle_too_long(self, snap: dict) -> bool:
        """On battery and unused for auto_off_minutes. Anything uncertain counts as in use."""
        limit = self.cfg["auto_off_minutes"] * 60
        b, mono = snap["battery"], self.monotonic()
        in_use = (not limit or not b.get("ok") or b.get("plugged") is not False
                  or snap["mode"] != self.busy_mode or snap["net"].get("stations")
                  or os.path.exists(flag_path("toggle_view")) or os.path.exists(flag_path("refresh")))
        self.busy_mode = snap["mode"]
        if in_use:
            self.busy_at = mono
            return False
        idle = mono - self.busy_at
        ts = activity.last_request_ts(self.cfg["access_log"])
        if ts is not None:
            idle = min(idle, max(0.0, snap["ts"] - ts))
        return idle >= limit

    def show_off(self, reason: str, plug_to_start: bool = False) -> None:
        start = "plug in to charge" if plug_to_start else "tap, then HOLD power button"
        self.dm.off(reason, start)

    def safe_shutdown(self, reason: str, plug_to_start: bool = False) -> None:
        if self.shutting_down:
            return
        self.shutting_down = True
        try:
            self.show_off(reason, plug_to_start)
        finally:
            subprocess.run(["systemctl", "poweroff"], check=False)

    def update_view(self, snap: dict) -> None:
        """Address QR on a new network/address (3 min) or when the button asks (5 min).

        Never auto-triggered in hotspot mode: switching to the hotspot changes the address to
        10.42.0.1, and that must not skip "step 1: join the Wi-Fi". Entering or leaving hotspot
        mode always resets to the default view.
        """
        now, ip = snap["ts"], snap["net"].get("ip")
        if snap["mode"] != self.last_mode:
            self.last_mode = snap["mode"]
            self.dm.view, self.view_until, self.last_ip = "status", 0.0, ip
            if snap["mode"] == "normal" and ip:  # (re)joined a normal network: show how to reach it
                self.dm.view, self.view_until = "connect", now + 180
        elif ip and ip != self.last_ip:
            self.last_ip = ip
            if snap["mode"] == "normal":
                self.dm.view, self.view_until = "connect", now + 180
        if pop_flag("toggle_view"):
            if self.dm.view == "status":
                self.dm.view, self.view_until = "connect", now + 300
            else:
                self.dm.view, self.view_until = "status", 0.0
        if self.dm.view == "connect" and self.view_until and now > self.view_until:
            self.dm.view = "status"

    def tick(self) -> dict:
        self.cfg = C.load()
        self.dm.cfg = self.cfg
        snap = self.snapshot()
        self.publish(snap)
        now = snap["ts"]
        eff = dict(self.cfg)  # blank notification email -> use the vault account's email
        if not eff["notify_email"]:
            eff["notify_email"] = self.vstats.get("email", "")
        self.alerter.process(snap.pop("_alerts"), eff, now)

        b = snap["battery"]
        if b.get("ok") and b.get("plugged") is not True and b.get("level", 100) <= self.cfg["critical_battery_pct"]:
            self.crit_ticks += 1
            if self.crit_ticks >= 3:
                self.safe_shutdown("Battery is empty", plug_to_start=True)
                return snap
        else:
            self.crit_ticks = 0

        if pop_flag("shutdown"):
            self.safe_shutdown("Turned off by you")
            return snap
        if self.idle_too_long(snap):
            self.safe_shutdown("Unused %d min, saving battery" % self.cfg["auto_off_minutes"])
            return snap
        self.update_view(snap)
        self.dm.update(snap, force_full=pop_flag("refresh"))
        return snap

    def run(self) -> None:
        def _term(*_):
            self.stop = True
        signal.signal(signal.SIGTERM, _term)
        signal.signal(signal.SIGINT, _term)
        while not self.stop:
            if self.shutting_down:
                time.sleep(0.5)
                continue
            try:
                self.tick()
            except Exception as e:  # never die on a transient error
                print("tick error:", repr(e), flush=True)
            for _ in range(int(TICK * 2)):
                if self.stop or any(os.path.exists(flag_path(f)) for f in ("refresh", "shutdown", "toggle_view")):
                    break
                time.sleep(0.5)
        if not self.shutting_down:
            try:
                jobs = system_jobs()
                if "reboot.target" in jobs:
                    self.dm.message("Restarting...", "Back in a minute")
                elif "poweroff.target" in jobs or "halt.target" in jobs:
                    self.show_off("The system was shut down")
                else:
                    self.dm.message("VaultBox stopped", "Vault is offline")
            except Exception as e:
                print("final screen failed:", repr(e), flush=True)
        self.panel.close()


def system_jobs() -> str:
    """Pending systemd jobs, to tell a power-off from a reboot or a service restart."""
    r = subprocess.run(["systemctl", "list-jobs", "--no-legend"], capture_output=True, text=True, timeout=5)
    return r.stdout


def main():
    Daemon().run()


if __name__ == "__main__":
    main()
