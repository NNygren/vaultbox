"""Panel drivers and the update scheduler (partial refresh + periodic full refresh)."""
from __future__ import annotations

import os
import sys
import time

from . import render, vault

ANIM_STEPS = (0.0, 0.25, 0.5, 0.75, 1.0)


class MockPanel:
    """Writes PNGs instead of driving hardware (dev machines / tests)."""
    def __init__(self, out_dir="/tmp/vaultbox-panel"):
        self.out_dir, self.n, self.log = out_dir, 0, []
        os.makedirs(out_dir, exist_ok=True)

    def _save(self, kind, img):
        self.n += 1
        img.save(os.path.join(self.out_dir, "%04d-%s.png" % (self.n, kind)))
        self.log.append(kind)

    def full(self, img): self._save("full", img)
    def partial(self, img): self._save("partial", img)
    def sleep(self): self.log.append("sleep")
    def close(self): pass


class WaveshareEPD:
    """Waveshare 2.13" V4 (122x250 native, used as 250x122 landscape)."""
    def __init__(self, vendor_dir="/opt/vaultbox/vendor"):
        if vendor_dir not in sys.path:
            sys.path.insert(0, vendor_dir)
        from waveshare_epd import epd2in13_V4, epdconfig  # type: ignore
        self.epd = epd2in13_V4.EPD()
        self.cfg = epdconfig
        self.awake = False
        self.last_buf = None

    def _wake(self):
        if not self.awake:
            self.epd.init()
            self.awake = True

    def full(self, img):
        self.awake = False
        self._wake()
        buf = self.epd.getbuffer(img)
        self.epd.display(buf)
        self.epd.displayPartBaseImage(buf)
        self.last_buf = buf

    def partial(self, img):
        buf = self.epd.getbuffer(img)
        if not self.awake:
            self.epd.init()
            self.awake = True
            self.epd.displayPartBaseImage(self.last_buf if self.last_buf is not None else buf)
        self.epd.displayPartial(buf)
        self.last_buf = buf

    def sleep(self):
        if self.awake:
            self.epd.sleep()
            self.awake = False

    def close(self):
        self.sleep()
        try:
            self.cfg.module_exit(cleanup=True)
        except Exception:
            pass


def make_panel():
    if os.environ.get("VAULTBOX_MOCK_DISPLAY"):
        return MockPanel(os.environ.get("VAULTBOX_MOCK_DISPLAY"))
    return WaveshareEPD(os.environ.get("VAULTBOX_VENDOR", "/opt/vaultbox/vendor"))


class DisplayManager:
    """Decides WHEN to touch the panel. E-ink flickers on every refresh, so: redraw immediately only
    for real events, batch minor changes (battery %, sizes, ages) into one redraw per few minutes,
    ignore 1-point battery wobble, and keep the controller awake between updates so each redraw
    is one partial refresh instead of init + base image + update + sleep."""

    URGENT_GAP = 5.0          # min seconds between event-driven redraws
    IDLE_SLEEP = 600.0        # put the panel controller to sleep after this long without a redraw

    def __init__(self, panel, cfg, clock=time.time, sleeper=time.sleep):
        self.panel, self.cfg, self.clock, self.sleeper = panel, cfg, clock, sleeper
        self.last_urgent = self.last_minor = None
        self.last_unlocked = None
        self.last_update = 0.0
        self.last_full = 0.0
        self.dirty_since_full = False
        self.first = True
        self.view = "status"  # or "connect" (QR of the address)
        self.last_view = "status"
        self.shown_level = None
        self.asleep = True
        self.last_flip = None

    # -- battery: ignore 1-point wobble. No coarse steps: the charge cap keeps the level in a narrow
    # band (75-80), where 5% steps made the screen read "75%" indefinitely.
    def stabilize_level(self, level):
        if level is None:
            return None
        if self.shown_level is None or abs(level - self.shown_level) >= 1.5:
            self.shown_level = max(0, min(100, int(round(level))))
        return self.shown_level

    def _stabilized(self, snap: dict) -> dict:
        b = snap["battery"]
        if b.get("ok") and b.get("level") is not None:
            snap = dict(snap, battery=dict(b, level=self.stabilize_level(b["level"])))
        return snap

    @staticmethod
    def urgent_key(view, snap: dict) -> tuple:
        n = snap["net"]
        return (view, snap["mode"], n.get("stations", 0) > 0, snap["battery"].get("plugged"), snap["unlocked"],
                n.get("ip"), n.get("ssid"), snap["vault"].get("down"), tuple(snap["alerts"]))

    @staticmethod
    def minor_key(snap: dict) -> tuple:
        b, v, bk = snap["battery"], snap["vault"], snap["backup"]
        return (b.get("level"), b.get("charging"), vault.human_size(v.get("size", 0)), v.get("items"),
                bk.get("changed"), int(bk.get("age_days") or -1))

    def ap_step(self, snap) -> int:
        """Step 1 (join Wi-Fi) until a phone is connected, then step 2. The button flips it."""
        step = 2 if snap["net"].get("stations", 0) > 0 else 1
        if self.view == "connect":
            step = 3 - step
        return step

    def _oriented(self, img):
        return img.rotate(180) if self.cfg.get("display_flip") else img

    def _image(self, snap, openness=None):
        return self._oriented(self._upright(snap, openness))

    def _upright(self, snap, openness=None):
        ip = snap["net"].get("ip")
        if snap["mode"] == "ap":
            return render.render_ap(self.cfg, ip or self.cfg["ap_address"], self.ap_step(snap), snap["net"].get("fresh", True))
        if self.view == "connect":
            name = "%s.local" % self.cfg["hostname"]
            return render.render_connect(self.cfg, "https://%s/" % (ip or name), "OPEN VAULT",
                                         "Scan, or type the name.\nSame Wi-Fi as this unit.", name=name, alt=ip)
        return render.render_main(snap, self.cfg, openness)

    def _maybe_sleep(self, now):
        if not self.asleep and now - self.last_update >= self.IDLE_SLEEP:
            self.panel.sleep()
            self.asleep = True

    def update(self, snap: dict, force_full=False) -> bool:
        """Returns True if the panel was touched."""
        now = self.clock()
        flip = bool(self.cfg.get("display_flip"))
        if self.last_flip is not None and flip != self.last_flip:
            force_full = True  # a partial refresh would leave the old picture ghosted upside down
        self.last_flip = flip
        snap = self._stabilized(snap)
        urgent, minor = self.urgent_key(self.view, snap), self.minor_key(snap)
        view_changed = self.view != self.last_view
        transition = (not view_changed) and (self.last_unlocked is not None and snap["unlocked"] != self.last_unlocked and snap["mode"] == "normal")
        urgent_changed = urgent != self.last_urgent and now - self.last_update >= self.URGENT_GAP
        minor_changed = minor != self.last_minor and now - self.last_update >= self.cfg.get("minor_update_seconds", 300)
        full_due = self.dirty_since_full and (now - self.last_full) >= self.cfg["full_refresh_minutes"] * 60 and now - self.last_update >= 60
        if not (self.first or force_full or transition or full_due or view_changed or urgent_changed or minor_changed):
            self._maybe_sleep(now)
            return False
        if self.first or force_full or full_due:
            self.panel.full(self._image(snap))
            self.last_full, self.dirty_since_full = now, False
        else:
            if transition:
                steps = ANIM_STEPS if snap["unlocked"] else tuple(reversed(ANIM_STEPS))
                for o in steps:
                    self.panel.partial(self._image(snap, o))
            else:
                self.panel.partial(self._image(snap))
            self.dirty_since_full = True
        self.asleep = False
        self.first = False
        print("display: %s refresh (%s)" % ("full" if (full_due or force_full or not self.last_urgent) else ("animated" if transition else "partial"),
              "event" if (urgent_changed or transition or view_changed) else "batched"), flush=True)
        self.last_urgent, self.last_minor, self.last_unlocked = urgent, minor, snap["unlocked"]
        self.last_update, self.last_view = now, self.view
        return True

    def off(self, reason: str, start: str):
        self.panel.full(self._oriented(render.render_off(reason, start)))
        self.panel.sleep()
        self.asleep = True

    def message(self, title: str, line: str = ""):
        self.panel.full(self._oriented(render.render_message(title, line)))
        self.panel.sleep()
        self.asleep = True
