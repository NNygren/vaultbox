"""vaultboxctl: PiSugar button actions and manual controls."""
from __future__ import annotations

import json
import os
import sys

from . import config as C


def touch(name: str) -> None:
    os.makedirs(C.RUN_DIR, exist_ok=True)
    open(os.path.join(C.RUN_DIR, name), "w").close()


def set_travel(on: bool) -> None:
    cfg = C.load()
    cfg["travel_mode"] = on
    C.save(cfg)


def main(argv=None) -> int:
    a = (argv if argv is not None else sys.argv)[1:]
    if not a:
        print("usage: vaultboxctl status|refresh|view|hotspot|shutdown|travel on|off|toggle|button single|double|long")
        return 2
    cmd = a[0]
    if cmd == "button" and len(a) > 1:
        # single = show/hide address QR, double = force hotspot on/off, long = safe shutdown
        return main(["vaultboxctl", {"single": "view", "double": "hotspot", "long": "shutdown"}.get(a[1], "status")])
    if cmd == "view":
        touch("toggle_view")
    elif cmd == "hotspot":
        forced = os.path.join(C.RUN_DIR, "force_ap")
        if os.path.exists(forced):
            os.unlink(forced)
        else:
            touch("force_ap")
        touch("net_retry")
        touch("refresh")
    elif cmd == "refresh":
        touch("refresh")
    elif cmd == "shutdown":
        touch("shutdown")
    elif cmd == "travel" and len(a) > 1 and a[1] in ("on", "off"):
        set_travel(a[1] == "on")
    elif cmd in ("travel-toggle", "toggle"):
        set_travel(not C.load()["travel_mode"])
        touch("refresh")
    elif cmd == "status":
        try:
            print(open(os.path.join(C.RUN_DIR, "state.json")).read())
        except OSError:
            print("{}")
    else:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
