"""Wi-Fi manager: join known networks, else open a hotspot (captive portal on :80).

Uses NetworkManager. The hotspot is the pre-created 'vaultbox-ap' profile (ipv4.method=shared;
NM's dnsmasq answers every DNS query with the Pi's address, see dnsmasq-shared config).
"""
from __future__ import annotations

import json
import os
import subprocess
import time

from . import config as C

AP_CON = "vaultbox-ap"
IFACE = "wlan0"
BOOT_WAIT = 45
AP_IDLE_RETRY = 300


def log(msg: str) -> None:
    """Small persistent log (journald is RAM-only here). Truncated at 64 KB."""
    try:
        os.makedirs(C.STATE_DIR, exist_ok=True)
        path = os.path.join(C.STATE_DIR, "net.log")
        if os.path.exists(path) and os.path.getsize(path) > 65536:
            os.replace(path, path + ".1")
        with open(path, "a") as f:
            f.write("%s %s\n" % (time.strftime("%F %T"), msg))
    except OSError:
        pass


def run(*args, timeout=30) -> str:
    try:
        return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def split_terse(line: str) -> list:
    """Split nmcli -t output on unescaped ':'."""
    out, cur, esc = [], "", False
    for ch in line:
        if esc:
            cur += ch
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


def current() -> tuple:
    """(mode, ssid): mode in client|ap|none."""
    for line in run("nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev").splitlines():
        f = split_terse(line)
        if len(f) >= 4 and f[0] == IFACE and f[2] == "connected":
            return ("ap", f[3]) if f[3] == AP_CON else ("client", f[3])
    return "none", None


def ssid_of(connection) -> str:
    """Real Wi-Fi network name for a saved profile (profile names like 'netplan-wlan0-X' are not SSIDs)."""
    if not connection:
        return connection
    out = run("nmcli", "-g", "802-11-wireless.ssid", "con", "show", connection).strip()
    return out or connection


def known_networks() -> list:
    found = []
    for line in run("nmcli", "-t", "-f", "NAME,TYPE,TIMESTAMP", "con", "show").splitlines():
        f = split_terse(line)
        if len(f) >= 2 and f[1] == "802-11-wireless" and f[0] != AP_CON:
            try:
                ts = int(f[2]) if len(f) > 2 else 0
            except ValueError:
                ts = 0
            found.append((ts, f[0]))
    return [n for _ts, n in sorted(found, reverse=True)]


def scan() -> list:
    nets, seen = [], set()
    for line in run("nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes", timeout=40).splitlines():
        f = split_terse(line)
        if len(f) >= 3 and f[0] and f[0] not in seen and f[0] != C.load()["ap_ssid"]:
            seen.add(f[0])
            nets.append({"ssid": f[0], "signal": int(f[1] or 0), "secure": bool(f[2].strip())})
    nets.sort(key=lambda n: -n["signal"])
    return nets


def write_state(mode, ssid, **extra) -> None:
    extra.setdefault("fresh", not known_networks())  # no saved Wi-Fi at all = first-time setup
    os.makedirs(C.RUN_DIR, exist_ok=True)
    cfg = C.load()
    data = {"mode": mode, "ssid": ssid, "ap_ssid": cfg["ap_ssid"], "ts": time.time()}
    data.update(extra)
    tmp = os.path.join(C.RUN_DIR, "net.json.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, os.path.join(C.RUN_DIR, "net.json"))


def station_count() -> int:
    return sum(1 for l in run("iw", "dev", IFACE, "station", "dump").splitlines() if l.startswith("Station "))


def start_ap() -> None:
    log("start_ap")
    nets = scan()  # cache before the radio becomes an AP
    os.makedirs(C.RUN_DIR, exist_ok=True)
    with open(os.path.join(C.RUN_DIR, "scan.json"), "w") as f:
        json.dump(nets, f)
    run("nmcli", "con", "up", AP_CON, timeout=40)


def try_client(wait=60) -> bool:
    """Leave hotspot mode and join a saved network.

    After the radio has been an access point its scan list is empty, so 'nmcli dev connect'
    fails with "no network found". Rescan first, give the scan time to finish, then bring each
    saved profile up explicitly (most recently used first), repeating until the deadline.
    """
    if current()[0] == "ap":
        run("nmcli", "con", "down", AP_CON)
    names = known_networks()
    if not names:
        log("try_client: no saved networks")
        return False
    end = time.time() + wait
    attempt = 0
    while time.time() < end:
        attempt += 1
        run("nmcli", "dev", "wifi", "rescan", "ifname", IFACE, timeout=15)
        time.sleep(6)
        for name in names:
            run("nmcli", "con", "up", name, "ifname", IFACE, timeout=30)
            if current()[0] == "client":
                log("try_client: joined %r on attempt %d" % (name, attempt))
                return True
    log("try_client: gave up after %d attempts (%s)" % (attempt, ", ".join(names)))
    return False


def ensure_ap_profile() -> None:
    cfg = C.load()
    if not cfg["ap_password"]:
        return
    if AP_CON in run("nmcli", "-t", "-f", "NAME", "con", "show").splitlines():
        run("nmcli", "con", "delete", AP_CON)
    run("nmcli", "con", "add", "type", "wifi", "ifname", IFACE, "con-name", AP_CON,
        "autoconnect", "no", "ssid", cfg["ap_ssid"], "mode", "ap",
        "ipv4.method", "shared", "ipv4.addresses", cfg["ap_address"] + "/24",
        "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", cfg["ap_password"],
        "802-11-wireless.band", "bg")


def add_network(ssid: str, password: str) -> None:
    """Create a persistent client profile (used by the portal)."""
    con = "vb-" + ssid
    if con in run("nmcli", "-t", "-f", "NAME", "con", "show").splitlines():
        run("nmcli", "con", "delete", con)
    args = ["nmcli", "con", "add", "type", "wifi", "ifname", IFACE, "con-name", con, "ssid", ssid,
            "connection.autoconnect", "yes"]
    if password:
        args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
    run(*args)


def loop() -> None:
    ensure_ap_profile()
    # Fresh device (nothing saved): there is nothing to wait for, open the hotspot right away.
    end = time.time() + (BOOT_WAIT if known_networks() else 0)
    while time.time() < end and current()[0] != "client":
        time.sleep(3)
    idle_since = None
    none_since = None
    while True:
        mode, ssid = current()
        forced = os.path.exists(os.path.join(C.RUN_DIR, "force_ap"))
        retry = os.path.exists(os.path.join(C.RUN_DIR, "net_retry"))
        if retry:
            try:
                os.unlink(os.path.join(C.RUN_DIR, "net_retry"))
            except OSError:
                pass
            if forced:
                if mode != "ap":
                    start_ap()
            elif not try_client():
                start_ap()
            mode, ssid = current()
        if forced and mode != "ap":
            start_ap()
            mode, ssid = current()
        if mode == "client":
            idle_since = none_since = None
            write_state("client", ssid_of(ssid))
        elif mode == "ap":
            none_since = None
            if station_count() > 0:
                idle_since = None
            else:
                idle_since = idle_since or time.time()
                if not forced and time.time() - idle_since >= AP_IDLE_RETRY:
                    idle_since = None
                    if not try_client():
                        start_ap()
            write_state("ap", ssid, stations=station_count())
        else:
            none_since = none_since or time.time()
            write_state("none", None)
            if time.time() - none_since >= (20 if known_networks() else 0):
                none_since = None
                if not try_client(30):
                    start_ap()
        time.sleep(10)


if __name__ == "__main__":
    loop()
