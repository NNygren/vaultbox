"""Charge-limit control for longevity: hold ~cap% while plugged in; 100% in travel mode.

Uses the PiSugar 3 hardware charging range when the firmware accepts it (verified by
read-back); otherwise falls back to software hysteresis via set_allow_charging.
"""
from __future__ import annotations

from .pisugar import PiSugarError

HYSTERESIS = 5


class ChargeController:
    def __init__(self, ps):
        self.ps = ps
        self.applied_cap = None
        self.hardware_ok = False

    @staticmethod
    def effective_cap(cfg: dict) -> int:
        return 100 if cfg.get("travel_mode") else int(cfg.get("charge_cap", 80))

    def apply(self, cfg: dict, st: dict) -> str:
        """Call every tick with current PiSugar status. Returns a short mode label."""
        if not st.get("ok"):
            return "unknown"
        cap = self.effective_cap(cfg)
        lo = max(5, cap - HYSTERESIS)
        try:
            if cap != self.applied_cap:
                self.ps.set_charging_range(lo, cap)
                rng = self.ps._try("battery_charging_range", lambda v: tuple(float(x) for x in v.replace(" ", "").split(",")[:2]))
                self.hardware_ok = rng is not None and (int(rng[0]), int(rng[1])) == (lo, cap)
                self.applied_cap = cap
            allow = st.get("allow_charging")
            level = st.get("level", 0)
            if cap >= 100:
                if allow is False:
                    self.ps.set_allow_charging(True)
                return "full"
            # Always enforce in software too: the PiSugar 3 accepts the hardware range (and reads it
            # back correctly) but was observed charging well past the stop point.
            if st.get("plugged"):
                if level >= cap and allow is not False:
                    self.ps.set_allow_charging(False)
                elif level <= cap - HYSTERESIS and allow is False:
                    self.ps.set_allow_charging(True)
            elif allow is False:
                self.ps.set_allow_charging(True)  # never leave charging disabled when unplugged
            return "cap-hw" if self.hardware_ok else "cap-sw"
        except PiSugarError:
            return "unknown"


def battery_label(st: dict, cfg: dict) -> str:
    """Human label for the display: Charging / Holding 80% / On battery."""
    if not st.get("ok"):
        return "No PiSugar"
    if st.get("plugged") is False:
        return "On battery"
    cap = ChargeController.effective_cap(cfg)
    if st.get("charging"):
        return "Charging" + (" to %d%%" % cap if cap < 100 else "")
    if st.get("plugged"):
        return "Full" if cap >= 100 else "Holding %d%%" % cap
    return ""
