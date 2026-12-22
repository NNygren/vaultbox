import os
import base64, json, os, sqlite3, threading, time, http.client, tarfile, shutil
import pytest

from vaultbox import activity, backups, charge, config as C, ctl, display, net, notify, pisugar, portal, render, vault


@pytest.fixture(autouse=True)
def dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(C, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(C, "CONFIG_PATH", str(tmp_path / "config.json"))
    os.makedirs(C.RUN_DIR); os.makedirs(C.STATE_DIR)
    return tmp_path


def make_db(d, items=3):
    os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(os.path.join(d, "db.sqlite3"))
    con.execute("CREATE TABLE users(uuid text, email text, created_at text)"); con.execute("CREATE TABLE ciphers(uuid text, updated_at text)")
    con.execute("CREATE TABLE folders(uuid text, updated_at text)")
    con.execute("INSERT INTO users VALUES('u','me@example.com','2026-01-01 00:00:00.000000')")
    for i in range(items):
        con.execute("INSERT INTO ciphers VALUES(?,?)", (str(i), "2026-01-0%d" % (i + 1)))
    con.commit(); con.close()
    open(os.path.join(d, "rsa_key.pem"), "w").write("KEY")


# ---- activity ------------------------------------------------------------
def test_activity_requires_authenticated_api_requests(tmp_path):
    log = tmp_path / "a.log"
    def rec(ts, uri, auth):
        return {"ts": ts, "request": {"uri": uri, "headers": ({"Authorization": []} if auth else {"Accept": ["*/*"]})}}
    log.write_text("\n".join(json.dumps(r) for r in [
        rec(100.0, "/api/sync", True),
        rec(200.0, "/api/config", False),                 # login page load: not "unlocked"
        rec(210.0, "/identity/accounts/prelogin", False),
        rec(300.0, "/vaultbox/status.json", True)]) + "\n")
    assert activity.last_activity_ts(str(log)) == 100.0
    assert activity.is_unlocked(100.0, 130.0, 60) and not activity.is_unlocked(100.0, 161.0, 60)
    log.write_text(json.dumps(rec(400.0, "/api/config", False)) + "\n")
    assert activity.last_activity_ts(str(log)) is None
    assert activity.last_activity_ts(str(tmp_path / "missing")) is None


# ---- config ----------------------------------------------------------------
def test_config_roundtrip_and_form_validation():
    cfg = C.load()
    new = C.apply_form(cfg, {"low_battery_pct": "35", "backup_interval_days": "9999", "notify_email": "a b@x",
                             "smtp_password": "", "ntfy_topic": "my topic!/x", "charge_cap": "10"})
    assert new["low_battery_pct"] == 35 and new["backup_interval_days"] == 365
    assert new["notify_email"] == "" and new["ntfy"]["topic"] == "mytopicx" and new["charge_cap"] == 50
    new["smtp"]["password"] = "pw"
    C.save(new)
    assert oct(os.stat(C.CONFIG_PATH).st_mode)[-3:] == "600"
    assert C.apply_form(C.load(), {"smtp_password": ""})["smtp"]["password"] == "pw"  # blank keeps secret


# ---- vault + backups -----------------------------------------------------------
def test_vault_stats_and_signup_lock(tmp_path):
    d = str(tmp_path / "vw"); make_db(d)
    s = vault.stats(d)
    assert s["ok"] and s["items"] == 3 and s["users"] == 1 and s["size"] > 0
    assert s["email"] == "me@example.com" and s["created_ts"] == 1767225600 and "|0:" in s["fingerprint"]
    env = tmp_path / "vw.env"; env.write_text("A=1\nSIGNUPS_ALLOWED=true\n")
    calls = []
    assert vault.sync_signups(str(env), 1, restart=lambda: calls.append(1)) and "SIGNUPS_ALLOWED=false" in env.read_text() and calls
    assert not vault.sync_signups(str(env), 1, restart=lambda: calls.append(1))
    assert vault.human_size(1536) == "1.5 KB"


def test_backup_due_logic(tmp_path):
    cfg = C.load(); now = 1_000_000_000.0; day = 86400
    v = {"ok": True, "items": 3, "fingerprint": "3:x", "created_ts": now - 5 * day}
    assert not backups.status(cfg, v, now)["due"]                                   # new vault: not nagged yet
    assert backups.status(cfg, dict(v, created_ts=now - 40 * day), now)["due"]      # never backed up, 40 days of use
    empty = backups.status(cfg, {"ok": True, "items": 0, "fingerprint": "0:", "created_ts": now - 90 * day}, now)
    assert not empty["due"] and not empty["changed"]                                # nothing in it: never nag
    backups.mark_done("3:x", now - 40 * day)
    assert not backups.status(cfg, v, now)["due"]                                   # old backup but NO changes: silent
    v2 = dict(v, fingerprint="4:y")
    assert backups.status(cfg, v2, now)["due"]                                      # changed + 40 days: remind
    backups.mark_done("3:x", now - 5 * day)
    st = backups.status(cfg, v2, now)
    assert not st["due"] and st["changed"]                                          # changed but backed up recently


def test_encrypted_backup_roundtrip(tmp_path):
    d = str(tmp_path / "vw"); make_db(d)
    os.makedirs(d + "/attachments"); open(d + "/attachments/f", "w").write("x")
    out = backups.make_encrypted_backup(d, "correct horse", workdir=str(tmp_path / "w"))
    assert open(out, "rb").read(8) == b"Salted__"
    dec = str(tmp_path / "dec.tar.gz")
    backups.decrypt_file(out, dec, "correct horse")
    with tarfile.open(dec) as t:
        names = t.getnames()
    assert {"db.sqlite3", "rsa_key.pem", "attachments"} <= set(names)
    with pytest.raises(Exception):
        backups.decrypt_file(out, str(tmp_path / "bad"), "wrong")


# ---- pisugar + charge ------------------------------------------------------------
class FakePiSugarServer:
    def __init__(self, hw_range_works=True):
        import socketserver
        self.state = {"battery": "55.0", "battery_power_plugged": "true", "battery_charging": "false",
                      "battery_allow_charging": "true", "battery_charging_range": "60,80", "model": "PiSugar 3"}
        self.sent, outer = [], self
        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline().decode().strip(); outer.sent.append(line)
                if line.startswith("get "):
                    k = line[4:]; self.wfile.write(("%s: %s\n" % (k, outer.state[k])).encode() if k in outer.state else b"error\n")
                else:
                    if line.startswith("set_battery_charging_range") and hw_range_works:
                        outer.state["battery_charging_range"] = line.split()[1]
                    if line.startswith("set_allow_charging"):
                        outer.state["battery_allow_charging"] = line.split()[1]
                    self.wfile.write(b"ok\n")
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def test_pisugar_status_and_hw_cap():
    f = FakePiSugarServer(); ps = pisugar.PiSugar("127.0.0.1", f.port)
    st = ps.status(); assert st["ok"] and st["level"] == 55.0 and st["plugged"] is True and st["range"] == (60.0, 80.0)
    cc = charge.ChargeController(ps)
    assert cc.apply({"charge_cap": 80, "travel_mode": False}, st) == "cap-hw" and cc.hardware_ok
    assert "set_battery_charging_range 75,80" in f.sent
    assert cc.apply({"charge_cap": 80, "travel_mode": True}, ps.status()) == "full"
    assert "set_battery_charging_range 95,100" in f.sent
    f.srv.shutdown()


def test_charge_software_fallback():
    f = FakePiSugarServer(hw_range_works=False); ps = pisugar.PiSugar("127.0.0.1", f.port)
    cc = charge.ChargeController(ps); cfg = {"charge_cap": 80, "travel_mode": False}
    f.state["battery"] = "81.0"
    assert cc.apply(cfg, ps.status()) == "cap-sw" and f.state["battery_allow_charging"] == "false"
    f.state["battery"] = "74.0"
    cc.apply(cfg, ps.status()); assert f.state["battery_allow_charging"] == "true"
    assert not pisugar.PiSugar("127.0.0.1", 1).status()["ok"]
    f.srv.shutdown()


def test_battery_label():
    cfg = {"charge_cap": 80, "travel_mode": False}
    assert charge.battery_label({"ok": True, "plugged": False}, cfg) == "On battery"
    assert charge.battery_label({"ok": True, "plugged": True, "charging": True}, cfg) == "Charging to 80%"
    assert charge.battery_label({"ok": True, "plugged": True, "charging": False}, cfg) == "Holding 80%"


# ---- notifications ------------------------------------------------------------------
def snap(level=50, plugged=False, due=False, down=False):
    return {"battery": {"ok": True, "level": level, "plugged": plugged}, "backup": {"due": due, "age_days": 31},
            "vault": {"down": down}, "net": {"ip": "192.168.1.50"}}


def test_alert_dedupe_and_retry(tmp_path):
    cfg = C.load(); cfg["ntfy"]["topic"] = "t"
    sent, fail = [], [False]
    def hook(c, t, b):
        if fail[0]: raise OSError("offline")
        sent.append(t)
    al = notify.Alerter(str(tmp_path / "s"), {"ntfy": hook})
    a = notify.compute_alerts(snap(15), cfg); assert list(a) == ["low_battery"]
    assert al.process(a, cfg, 1000) == ["low_battery"] and al.process(a, cfg, 1100) == []   # once
    assert notify.compute_alerts(snap(15, plugged=True), cfg) == {}
    al.process({}, cfg, 1200)                                                                  # cleared
    assert al.process(a, cfg, 1300) == ["low_battery"]                                         # re-arms
    fail[0] = True
    b = notify.compute_alerts(snap(80, due=True), cfg)
    assert al.process(b, cfg, 2000) == [] and al.process(b, cfg, 2100) == []                  # offline: throttled
    fail[0] = False
    assert al.process(b, cfg, 2700) == ["backup_due"]                                          # retried later
    assert al.process(b, cfg, 2700 + 8 * 86400) == []                                          # no weekly pestering
    assert al.process(b, cfg, 2700 + 31 * 86400) == ["backup_due"]                             # once per interval
    cfg["portal_password"] = "hunter2-portal"
    body = notify.compute_alerts(snap(80, due=True), cfg)["backup_due"][1]
    assert "hunter2-portal" not in body                                                        # the password is never emailed
    assert "https://192.168.1.50/vaultbox/" in body and "admin" in body and "portal_password" in body
    assert "30 days" in body
    assert "critical_battery" in notify.compute_alerts(snap(3), cfg)


# ---- display ------------------------------------------------------------------------
def dsnap(unlocked=False, level=80, ip="192.168.1.5", mode="normal", ts=0):
    return {"ts": ts, "mode": mode, "unlocked": unlocked, "alerts": [], "battery": {"ok": True, "level": level, "plugged": True, "charging": False},
            "net": {"ip": ip, "ssid": "Home", "mode": "client"}, "vault": {"size": 2048, "items": 3, "down": False},
            "backup": {"age_days": 2.0, "changed": False, "due": False}}


def test_display_scheduler(tmp_path):
    cfg = C.load(); t = [1000.0]; p = display.MockPanel(str(tmp_path / "png"))
    dm = display.DisplayManager(p, cfg, clock=lambda: t[0])
    assert dm.update(dsnap(ts=t[0], level=80)) and p.log == ["full"]                       # no sleep between updates
    for lvl in (79, 81, 79, 80, 81):                                                       # battery jitter: never redraws
        t[0] += 30; assert not dm.update(dsnap(level=lvl, ts=t[0]))
    t[0] += 400; assert dm.update(dsnap(level=60, ts=t[0])) and p.log[-1] == "partial"     # real change, batched (>=300 s)
    n = len(p.log); t[0] += 20
    assert dm.update(dsnap(unlocked=True, level=60, ts=t[0]))                              # event: immediate + animated
    assert p.log[n:].count("partial") == len(display.ANIM_STEPS)
    t[0] += 61 * 60; assert dm.update(dsnap(unlocked=True, level=60, ts=t[0])) and p.log[-1] == "full"   # periodic full
    assert p.log.count("sleep") == 0
    t[0] += 700; assert not dm.update(dsnap(unlocked=True, level=60, ts=t[0])) and p.log[-1] == "sleep"   # idle -> controller sleeps
    dm.view = "connect"; t[0] += 1; n = len(p.log)
    assert dm.update(dsnap(unlocked=True, level=60, ts=t[0])) and p.log[n] == "partial"
    assert dm.update(dsnap(mode="ap", ip="10.42.0.1", ts=t[0] + 100)) is not None


def test_battery_display_follows_real_level_and_ignores_wobble():
    dm = display.DisplayManager(None, C.load())
    assert [dm.stabilize_level(x) for x in (75.2, 76.0, 74.3, 77.4, 78.3, 79.5)] == [75, 75, 75, 77, 77, 80]
    assert dm.stabilize_level(None) is None


def test_render_sizes_and_padlock_differs():
    cfg = C.load(); cfg["ap_password"] = "pw123456789"
    a = render.render_main(dsnap(False), cfg); b = render.render_main(dsnap(True), cfg)
    assert a.size == b.size == (250, 122) and a.tobytes() != b.tobytes()
    for step in (1, 2):
        for fresh in (True, False):
            assert render.render_ap(cfg, "10.42.0.1", step, fresh).size == (250, 122)
    assert render.render_connect(cfg, "https://10.42.0.1/", "x", "y").size == (250, 122)
    assert render.render_message("Safe to unplug").size == (250, 122)


# ---- net + ctl --------------------------------------------------------------------------
def test_nmcli_split_and_ctl_flags():
    assert net.split_terse(r"My\:Net:80:WPA2") == ["My:Net", "80", "WPA2"]
    ctl.main(["x", "button", "single"]); assert os.path.exists(C.RUN_DIR + "/toggle_view")
    ctl.main(["x", "button", "double"]); assert os.path.exists(C.RUN_DIR + "/force_ap") and os.path.exists(C.RUN_DIR + "/net_retry")
    ctl.main(["x", "button", "double"]); assert not os.path.exists(C.RUN_DIR + "/force_ap")
    ctl.main(["x", "button", "long"]); assert os.path.exists(C.RUN_DIR + "/shutdown")
    ctl.main(["x", "travel", "on"]); assert C.load()["travel_mode"] is True


# ---- portal -------------------------------------------------------------------------------
@pytest.fixture
def servers(tmp_path):
    cfg = C.load(); cfg.update(portal_password="s3cret", vw_data_dir=str(tmp_path / "vw"), ca_cert_path=str(tmp_path / "ca.crt"))
    C.save(cfg); make_db(cfg["vw_data_dir"]); open(cfg["ca_cert_path"], "w").write("CERT")
    plain, tls = portal.Server(("127.0.0.1", 0), "plain"), portal.Server(("127.0.0.1", 0), "tls")
    for s in (plain, tls):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    yield plain.server_address[1], tls.server_address[1]
    plain.shutdown(); tls.shutdown()


def req(port, method, path, body=None, auth=True, origin=True):
    c = http.client.HTTPConnection("127.0.0.1", port); h = {"Host": "vaultbox.local"}
    if auth: h["Authorization"] = "Basic " + base64.b64encode(b"admin:s3cret").decode()
    if body is not None:
        h["Content-Type"] = "application/x-www-form-urlencoded"
        if origin: h["Origin"] = "https://vaultbox.local"
    c.request(method, path, body=body, headers=h); r = c.getresponse(); return r.status, r.read(), dict(r.getheaders())


def test_portal_auth_csrf_and_routes(servers):
    plain, tls = servers
    assert req(tls, "GET", "/vaultbox/", auth=False)[0] == 401
    assert req(tls, "GET", "/vaultbox/")[0] == 200
    assert req(tls, "GET", "/")[0] == 404
    code, body, _ = req(tls, "GET", "/vaultbox/settings"); assert code == 200 and b"low_battery_pct" in body
    assert req(tls, "POST", "/vaultbox/settings", "low_battery_pct=33&backup_interval_days=14&notify_email=a%40b.co", origin=False)[0] == 403
    assert req(tls, "POST", "/vaultbox/settings", "low_battery_pct=33&backup_interval_days=14&notify_email=a%40b.co")[0] == 200
    c = C.load(); assert c["low_battery_pct"] == 33 and c["backup_interval_days"] == 14 and c["notify_email"] == "a@b.co"
    # plain HTTP on a normal network: landing + CA only, everything else bounces to https
    assert req(plain, "GET", "/", auth=False)[0] == 200
    assert req(plain, "GET", "/ca.crt", auth=False)[1] == b"CERT"
    code, _, h = req(plain, "GET", "/vaultbox/settings", auth=False); assert code == 302 and h["Location"].startswith("https://")


def test_portal_backup_download(servers):
    _, tls = servers
    assert req(tls, "POST", "/vaultbox/backup", "passphrase=short&passphrase2=short")[0] == 400
    code, body, h = req(tls, "POST", "/vaultbox/backup", "passphrase=longenough1&passphrase2=longenough1")
    assert code == 200 and body[:8] == b"Salted__" and "attachment" in h["Content-Disposition"]
    for _ in range(50):
        if backups.load_record().get("fingerprint"): break
        time.sleep(0.05)
    assert backups.load_record().get("fingerprint")          # recorded as backed up


def test_try_client_rescans_and_retries(monkeypatch):
    calls, state = [], {"mode": "ap", "ups": 0}
    def fake_run(*a, timeout=30):
        calls.append(a)
        if a[:3] == ("nmcli", "-t", "-f") and "NAME,TYPE,TIMESTAMP" in a:
            return "old:802-11-wireless:5\nvaultbox-ap:802-11-wireless:9\nhome:802-11-wireless:50\n"
        if a[:3] == ("nmcli", "con", "down"):
            state["mode"] = "none"
        if a[:3] == ("nmcli", "con", "up"):
            state["ups"] += 1
            if state["ups"] >= 3:  # first attempt fails (scan not ready), later one works
                state["mode"] = "client"
        return ""
    monkeypatch.setattr(net, "run", fake_run)
    monkeypatch.setattr(net, "current", lambda: (state["mode"], "home" if state["mode"] == "client" else None))
    monkeypatch.setattr(net.time, "sleep", lambda s: None)
    assert net.known_networks() == ["home", "old"]          # newest first, AP profile excluded
    state["mode"] = "ap"
    assert net.try_client(wait=60)
    assert any(c[:4] == ("nmcli", "dev", "wifi", "rescan") for c in calls)
    assert ("nmcli", "con", "up", "home", "ifname", "wlan0") in calls and state["ups"] == 3


def test_landing_is_phone_specific_and_has_no_cant_reach_text(servers):
    plain, _ = servers
    def landing(ua):
        c = http.client.HTTPConnection("127.0.0.1", plain)
        c.request("GET", "/", headers={"Host": "vaultbox.local", "User-Agent": ua})
        return c.getresponse().read().decode()
    ios = landing("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)")
    assert "Certificate Trust Settings" in ios and "Install a certificate" not in ios
    andr = landing("Mozilla/5.0 (Linux; Android 15; Pixel 9)")
    assert "Install a certificate" in andr and "Certificate Trust Settings" not in andr
    desk = landing("Mozilla/5.0 (Macintosh)")
    assert "Certificate Trust Settings" in desk and "Install a certificate" in desk
    assert "reach it" not in ios.lower()


def test_ssid_of_uses_real_network_name(monkeypatch):
    monkeypatch.setattr(net, "run", lambda *a, timeout=30: "HomeNet\n" if "802-11-wireless.ssid" in a else "")
    assert net.ssid_of("netplan-wlan0-HomeNet") == "HomeNet"
    monkeypatch.setattr(net, "run", lambda *a, timeout=30: "")
    assert net.ssid_of("odd-profile") == "odd-profile"     # fall back to profile name
    assert net.ssid_of(None) is None


def test_cap_enforced_in_software_even_when_hardware_range_accepted():
    f = FakePiSugarServer(); ps = pisugar.PiSugar("127.0.0.1", f.port)
    cc = charge.ChargeController(ps); cfg = {"charge_cap": 80, "travel_mode": False}
    f.state["battery"] = "87.5"
    assert cc.apply(cfg, ps.status()) == "cap-hw" and cc.hardware_ok
    assert f.state["battery_allow_charging"] == "false"      # stopped despite hw range accepted
    f.state["battery"] = "79.0"; cc.apply(cfg, ps.status()); assert f.state["battery_allow_charging"] == "false"  # holds (hysteresis)
    f.state["battery"] = "74.0"; cc.apply(cfg, ps.status()); assert f.state["battery_allow_charging"] == "true"
    f.state["battery_power_plugged"] = "false"; f.state["battery_allow_charging"] = "false"; f.state["battery"] = "90"
    cc.apply(cfg, ps.status()); assert f.state["battery_allow_charging"] == "true"   # unplugged: re-enable
    f.srv.shutdown()


def test_blank_notify_email_uses_vault_account(tmp_path):
    cfg = C.load(); cfg["ntfy"]["topic"] = ""; cfg["smtp"]["host"] = "smtp.example.com"
    assert notify.channels(cfg) == []                                   # no address anywhere -> no email channel
    cfg["notify_email"] = "me@example.com"
    assert [n for n, _ in notify.channels(cfg)] == ["email"]


def test_hotspot_screens_start_at_join_and_follow_the_phone(tmp_path):
    cfg = C.load(); cfg["ap_password"] = "pw123456789"; t = [0.0]
    p = display.MockPanel(str(tmp_path / "png")); dm = display.DisplayManager(p, cfg, clock=lambda: t[0])
    s = dsnap(mode="ap", ip="10.42.0.1"); s["net"].update(mode="ap", stations=0, fresh=True)
    assert dm.ap_step(s) == 1                                   # nobody connected: tell them to join, with password
    s["net"]["stations"] = 1
    assert dm.ap_step(s) == 2                                   # phone joined: move on by itself
    dm.view = "connect"; assert dm.ap_step(s) == 1             # button still flips it
    dm.view = "status"; k1 = dm.urgent_key(dm.view, s); s["net"]["stations"] = 0; assert dm.urgent_key(dm.view, s) != k1   # change triggers redraw
    # step 2 on a first-time setup is the Wi-Fi picker, not the vault
    assert render.render_ap(cfg, "10.42.0.1", 2, True).tobytes() != render.render_ap(cfg, "10.42.0.1", 2, False).tobytes()


def test_switching_to_hotspot_does_not_skip_step_one(tmp_path):
    from vaultbox import daemon
    d = daemon.Daemon(ps=pisugar.PiSugar("127.0.0.1", 1), panel=display.MockPanel(str(tmp_path / "png")))
    normal = dsnap(ip="192.168.1.5"); d.update_view(normal)
    assert d.dm.view == "connect"                                   # first address on a normal network: show the QR
    ap = dsnap(mode="ap", ip="10.42.0.1"); ap["net"].update(mode="ap", stations=0, fresh=True)
    d.update_view(ap)                                               # address changed to 10.42.0.1 ...
    assert d.dm.view == "status" and d.dm.ap_step(ap) == 1          # ... but the hotspot starts at STEP 1
    ap2 = dict(ap, ts=ap["ts"] + 1); d.update_view(ap2)
    assert d.dm.ap_step(ap2) == 1
    ap["net"]["stations"] = 1; assert d.dm.ap_step(ap) == 2         # a phone joined: step 2
    back = dsnap(ip="192.168.1.9", ts=50); d.update_view(back)
    assert d.dm.view == "connect"                                   # back on Wi-Fi with a new address: QR shown


def test_connect_screen_shows_name_but_qr_uses_ip(tmp_path):
    cfg = C.load(); seen = {}
    real = render.render_connect
    def spy(c, url, heading, hint, name=None, alt=None):
        seen.update(url=url, name=name, alt=alt); return real(c, url, heading, hint, name, alt)
    import unittest.mock as m
    with m.patch.object(render, "render_connect", spy):
        dm = display.DisplayManager(display.MockPanel(str(tmp_path / "p")), cfg); dm.view = "connect"
        img = dm._image(dsnap(ip="192.168.1.50"))
    assert img.size == (250, 122)
    assert seen == {"url": "https://192.168.1.50/", "name": "vaultbox.local", "alt": "192.168.1.50"}


def test_battery_level_ignores_spike_after_unplug():
    from vaultbox import daemon
    d = daemon.Daemon.__new__(daemon.Daemon)
    d.level, d.level_samples, d.settle_until, d.last_plugged = None, [], 0.0, None
    for t in range(0, 30, 5):
        assert d.smooth_level(76, True, t) == 76
    assert d.smooth_level(81, False, 30) == 76  # first reading after unplugging is not trusted
    for t, raw in zip(range(35, 90, 5), [80, 76, 74, 75, 74, 73, 75, 74, 74, 75, 74]):
        assert d.smooth_level(raw, False, t) == 76
    assert d.smooth_level(74, False, 90) == 74


def test_auto_off_only_when_idle_on_battery(tmp_path):
    from vaultbox import daemon
    mono = [0.0]
    d = daemon.Daemon.__new__(daemon.Daemon)
    log = tmp_path / "access.log"
    d.cfg = {"auto_off_minutes": 20, "access_log": str(log)}
    d.monotonic, d.busy_at, d.busy_mode = (lambda: mono[0]), 0.0, None

    def idle(at, plugged=False, ts=1e9, **net):
        mono[0] = at
        return d.idle_too_long({"ts": ts, "mode": "normal", "net": net, "battery": {"ok": True, "plugged": plugged}})

    assert not idle(0)
    assert not idle(1199) and idle(1200)
    assert not idle(5000, plugged=True) and not idle(5001, plugged=None)
    assert not idle(6100) and idle(6201)
    assert not idle(9000, stations=1)
    log.write_text("{}\n")  # someone used it just now
    now = os.path.getmtime(log)
    assert not idle(20000, ts=now + 60) and idle(20001, ts=now + 1300)
    d.cfg["auto_off_minutes"] = 0
    assert not idle(10 ** 6, ts=now + 10 ** 6)


def test_off_screen_is_mostly_black():
    img = render.render_off("Unused 20 min, saving battery", "tap, then HOLD power button")
    assert img.size == (250, 122)
    assert sum(1 for px in img.getdata() if px == 0) > 250 * 122 * 0.7


def test_backup_reminders_can_be_turned_off(tmp_path):
    cfg = C.load()
    cfg["backup_interval_days"] = 0
    v = {"ok": True, "items": 5, "fingerprint": "x", "created_ts": 0}
    st = backups.status(cfg, v, 10 ** 9, state_dir=str(tmp_path))
    assert st["off"] and not st["due"]
    assert C.apply_form(C.load(), {"backup_interval_days": "0"})["backup_interval_days"] == 0


def test_hotspot_needs_login_for_backup_and_settings(servers):
    plain, _ = servers
    cfg = C.load(); cfg["ap_address"] = "127.0.0.1"; C.save(cfg)  # makes the plain server act as the hotspot
    assert req(plain, "GET", "/", auth=False)[0] == 200
    assert req(plain, "GET", "/wifi", auth=False)[0] == 200
    assert req(plain, "GET", "/ca.crt", auth=False)[0] == 200
    for path in ("/backup", "/settings", "/status.json", "/vaultbox/backup"):
        code, _, h = req(plain, "GET", path, auth=False)
        assert code == 302 and h["Location"].startswith("https://127.0.0.1/vaultbox/"), path
    before = C.load()
    for path in ("/backup", "/settings", "/travel", "/test-notify", "/vaultbox/settings"):
        assert req(plain, "POST", path, "passphrase=longenough1&passphrase2=longenough1&low_battery_pct=50")[0] == 403, path
    assert C.load() == before and not backups.load_record()


def test_screen_can_be_flipped():
    class Keep:
        def __init__(self): self.shown = []
        def full(self, img): self.shown.append(("full", img.tobytes(), img))
        def partial(self, img): self.shown.append(("partial", img.tobytes(), img))
        def sleep(self): pass
    cfg, p = C.load(), Keep()
    dm = display.DisplayManager(p, cfg)
    dm.off("x", "y"); upright = p.shown[-1][2]
    cfg["display_flip"] = True
    dm.off("x", "y")
    assert p.shown[-1][1] == upright.rotate(180).tobytes() != upright.tobytes()
    assert C.apply_form(C.load(), {"display_flip": "1"})["display_flip"] is True
    assert C.apply_form(cfg, {})["display_flip"] is False
