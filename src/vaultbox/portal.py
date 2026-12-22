"""Setup/status portal.

Two listeners, same handler:
  * :80 plain   - captive portal while in hotspot mode. The hotspot password is shown on the screen, so only
                  status and Wi-Fi setup are open here; everything else needs the HTTPS login;
                  on a normal network only a landing page + CA certificate download.
  * 127.0.0.1:8080 - behind Caddy HTTPS at /vaultbox/ ; HTTP basic auth (user "admin").
"""
from __future__ import annotations

import base64
import hmac
import html
import json
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import backups, config as C, net, notify, vault

PREFIX = "/vaultbox"
HOTSPOT_OPEN = ("/", "/wifi")  # usable without login on the hotspot (/ca.crt is served earlier)
_backup_lock = threading.Lock()

CSS = """
body{font-family:system-ui,sans-serif;margin:0;background:#f4f4f4;color:#111}
header{background:#111;color:#fff;padding:12px 16px;font-weight:600}
main{padding:14px;max-width:560px;margin:auto}
.card{background:#fff;border-radius:10px;padding:12px 14px;margin:0 0 12px;box-shadow:0 1px 2px #0002}
h2{font-size:15px;margin:0 0 8px}label{display:block;margin:8px 0 2px;font-size:13px;color:#444}
input,select{width:100%;box-sizing:border-box;padding:9px;font-size:16px;border:1px solid #bbb;border-radius:6px}
input[type=checkbox]{width:auto}
button,a.btn{display:inline-block;margin-top:10px;padding:10px 14px;font-size:15px;border:0;border-radius:8px;background:#111;color:#fff;text-decoration:none}
.warn{background:#fff3cd}.bad{background:#f8d7da}.muted{color:#666;font-size:13px}
table{width:100%;border-collapse:collapse}td{padding:3px 0;font-size:14px}td:first-child{color:#555;width:42%}
nav a{margin-right:12px}
"""


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def page(title: str, body: str, prefix: str, nav=True) -> bytes:
    links = ""
    if nav:
        links = ('<nav class="card"><a href="%s/">Status</a><a href="%s/settings">Settings</a>'
                 '<a href="%s/wifi">Wi-Fi</a><a href="%s/backup">Backup</a></nav>') % ((prefix,) * 4)
    return ("<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>%s</title><style>%s</style></head><body><header>VaultBox &middot; %s</header><main>%s%s</main></body></html>"
            % (esc(title), CSS, esc(title), links, body)).encode()


def read_state() -> dict:
    try:
        with open(os.path.join(C.RUN_DIR, "state.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def cert_steps(ua: str, ca_href: str = "/ca.crt") -> str:
    """Step-by-step certificate install, tailored by the visiting phone's User-Agent."""
    ua = (ua or "").lower()
    ios = ("<h2>iPhone / iPad</h2><ol>"
           "<li>Tap <b>Download certificate</b> above, then tap <b>Allow</b> when asked about a configuration profile.</li>"
           "<li>Open the <b>Settings</b> app. Tap <b>Profile Downloaded</b> near the top, then <b>Install</b>, enter your passcode, and tap <b>Install</b> again.</li>"
           "<li>Go to <b>Settings &rarr; General &rarr; About &rarr; Certificate Trust Settings</b> and switch <b>on</b> the &ldquo;Caddy Local Authority&rdquo; entry. This last step is the one people miss.</li></ol>")
    android = ("<h2>Android</h2><ol>"
               "<li>Tap <b>Download certificate</b> above (it saves to Downloads).</li>"
               "<li>Open <b>Settings</b> and search for <b>CA certificate</b>. Under Encryption &amp; credentials, choose <b>Install a certificate &rarr; CA certificate &rarr; Install anyway</b> and pick <code>vaultbox-ca.crt</code>.</li>"
               "<li>Confirm with your screen lock if asked.</li></ol>")
    if "iphone" in ua or "ipad" in ua:
        body = ios
    elif "android" in ua:
        body = android
    else:
        body = ios + android
    return '<div class=card>%s<p class=muted>Done? Open the vault link; if there is no security warning, it worked.</p></div>' % body


def hotspot_help(cfg: dict, prefix: str, ua: str = "") -> str:
    a = cfg["ap_address"]
    return ('<div class="card warn"><h2>Connected directly to VaultBox</h2>'
            '<p>This works on any network, anywhere. While joined to <b>%s</b>, the vault is always at '
            '<b>https://%s/</b> (no .local needed). Install the certificate once so the app trusts it: '
            '<a href="http://%s/ca.crt">download certificate</a>.</p>'
            '<p class=muted>To use VaultBox on a Wi-Fi network instead, add it under Wi-Fi. If that network blocks '
            'device-to-device traffic (hotels, offices), use this hotspot.</p></div>') % (esc(cfg["ap_ssid"]), esc(a), esc(a))


def dashboard(cfg: dict, prefix: str, ua: str = "") -> bytes:
    s = read_state()
    b = s.get("battery", {})
    v = s.get("vault", {})
    bk = s.get("backup", {})
    n = s.get("net", {})
    rows = [
        ("Battery", ("%d%%" % b["level"]) if b.get("ok") else "unavailable"),
        ("Power", "plugged in" if b.get("plugged") else "on battery" if b.get("plugged") is False else "?"),
        ("Charge limit", "100% (travel mode)" if cfg["travel_mode"] else "%d%%" % cfg["charge_cap"]),
        ("Address", "%s / %s.local" % (n.get("ip") or "none", cfg["hostname"])),
        ("Wi-Fi", n.get("ssid") or n.get("mode") or "?"),
        ("Vault", "%s, %s items, %s user(s)" % (vault.human_size(v.get("size", 0)), v.get("items", 0), v.get("users", 0))),
        ("Client activity", "unlocked (active)" if s.get("unlocked") else "locked (idle)"),
        ("Last backup", "never" if bk.get("age_days") is None else "%.1f days ago" % bk["age_days"]),
    ]
    t = "".join("<tr><td>%s</td><td>%s</td></tr>" % (esc(k), esc(x)) for k, x in rows)
    alerts = "".join('<div class="card bad">%s</div>' % esc(a) for a in s.get("alerts", []))
    travel = ('<form method=post action="%s/travel"><button>%s</button></form>' %
              (prefix, "Travel mode OFF (back to %d%% cap)" % cfg["charge_cap"] if cfg["travel_mode"] else "Travel mode ON (charge to 100%)"))
    if n.get("mode") == "ap":
        if not prefix:  # plain HTTP, not signed in: the button could only fail
            travel = ""
        setup = ""
        if n.get("fresh", not net.known_networks()):
            setup = ('<div class="card warn"><h2>First-time setup</h2><p>VaultBox needs to join your home Wi-Fi.</p>'
                     '<a class=btn href="%s/wifi">Choose your Wi-Fi</a></div>') % prefix
        alerts = setup + hotspot_help(cfg, prefix, ua) + cert_steps(ua, "http://%s/ca.crt" % cfg["ap_address"]) + alerts
    return page("Status", alerts + '<div class="card"><table>%s</table>%s</div>' % (t, travel), prefix)


def vault_email() -> str:
    return (read_state().get("vault") or {}).get("email", "")


def settings_page(cfg: dict, prefix: str, msg="") -> bytes:
    s, n = cfg["smtp"], cfg["ntfy"]
    ve = vault_email()
    hint = ('Blank = use your vault account email (%s)' % esc(ve)) if ve else "Blank = use your vault account email once you have created one"
    chk = " checked" if s["starttls"] else ""
    body = f"""{msg}<form method=post action="{prefix}/settings">
<div class=card><h2>Alerts</h2>
<label>Warn when battery below (%)</label><input name=low_battery_pct type=number min=5 max=60 value="{esc(cfg['low_battery_pct'])}">
<label>On battery, power off after this many idle minutes (0 = never)</label><input name=auto_off_minutes type=number min=0 max=240 value="{esc(cfg['auto_off_minutes'])}">
<label>Backup reminder interval (days, 0 = no reminders)</label><input name=backup_interval_days type=number min=0 max=365 value="{esc(cfg['backup_interval_days'])}">
<label>Notification email</label><input name=notify_email type=email value="{esc(cfg['notify_email'])}" placeholder="{esc(ve)}">
<p class=muted>{hint}. Sending needs the SMTP settings below.</p>
<label>ntfy server</label><input name=ntfy_server value="{esc(n['server'])}">
<label>ntfy topic (leave blank to disable)</label><input name=ntfy_topic value="{esc(n['topic'])}"></div>
<div class=card><h2>Email (SMTP)</h2>
<label>Host</label><input name=smtp_host value="{esc(s['host'])}">
<label>Port</label><input name=smtp_port type=number value="{esc(s['port'])}">
<label>Username</label><input name=smtp_user value="{esc(s['user'])}">
<label>Password (blank = keep current)</label><input name=smtp_password type=password autocomplete=new-password>
<label>From address</label><input name=smtp_sender value="{esc(s['sender'])}">
<label><input type=checkbox name=smtp_starttls value=1{chk}> Use STARTTLS</label></div>
<div class=card><h2>Screen</h2>
<label><input type=checkbox name=display_flip value=1{" checked" if cfg["display_flip"] else ""}> Flip the screen upside down (180&deg;)</label></div>
<div class=card><h2>Battery</h2>
<label>Charge limit while plugged in (%)</label><input name=charge_cap type=number min=50 max=100 value="{esc(cfg['charge_cap'])}">
<p class=muted>~80% is gentlest on the cell. Travel mode charges to 100%.</p>
<button>Save</button></div></form>
<form method=post action="{prefix}/test-notify"><button>Send test notification</button></form>"""
    return page("Settings", body, prefix)


def wifi_page(prefix: str, msg="") -> bytes:
    try:
        with open(os.path.join(C.RUN_DIR, "scan.json")) as f:
            nets = json.load(f)
    except (OSError, ValueError):
        nets = []
    opts = "".join("<option value=\"%s\">%s (%d%%)%s</option>" % (esc(x["ssid"]), esc(x["ssid"]), x["signal"], "" if x["secure"] else " open") for x in nets)
    known = ", ".join(esc(net.ssid_of(k)) for k in net.known_networks()) or "none"
    body = f"""{msg}<form method=post action="{prefix}/wifi"><div class=card><h2>Join a Wi-Fi network</h2>
<label>Nearby networks</label><select name=ssid_pick><option value="">-- choose --</option>{opts}</select>
<label>...or type the name</label><input name=ssid_manual autocapitalize=none>
<label>Password</label><input name=password type=password autocomplete=off>
<button>Save and connect</button>
<p class=muted>Saved networks: {known}. After connecting, rejoin your normal Wi-Fi and open the address shown on the VaultBox screen. If the connection fails the hotspot returns within a minute.</p></div></form>"""
    return page("Wi-Fi", body, prefix)


def backup_page(cfg: dict, prefix: str, msg="") -> bytes:
    body = f"""{msg}<div class=card><h2>Download encrypted backup</h2>
<p class=muted>The backup is encrypted in the Pi with AES-256 using the passphrase you type here. It is never stored. Keep the passphrase safe: without it the backup cannot be opened.</p>
<form method=post action="{prefix}/backup">
<label>Passphrase (8+ characters)</label><input name=passphrase type=password autocomplete=new-password>
<label>Repeat passphrase</label><input name=passphrase2 type=password autocomplete=new-password>
<button>Create and download</button></form></div>
<div class=card><h2>Restore</h2><p class=muted><code>openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -in FILE.enc -out backup.tar.gz</code><br>
Then stop Vaultwarden and extract into the data folder.</p></div>"""
    return page("Backup", body, prefix)


class Handler(BaseHTTPRequestHandler):
    server_version = "VaultBox"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # keep journal quiet
        pass

    # -- helpers ----------------------------------------------------------
    def send(self, code, body: bytes, ctype="text/html; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, url):
        self.send(302, b"", headers={"Location": url})

    def host_only(self) -> str:
        return (self.headers.get("Host") or "").split(":")[0].lower()

    def authed(self, cfg) -> bool:
        pw = cfg["portal_password"]
        h = self.headers.get("Authorization", "")
        if not pw or not h.startswith("Basic "):
            return False
        try:
            user, _, given = base64.b64decode(h[6:]).decode().partition(":")
        except Exception:
            return False
        return hmac.compare_digest(user, "admin") and hmac.compare_digest(given, pw)

    def need_auth(self):
        self.send(401, page("Sign in", "<div class=card>Sign in as <b>admin</b> with the portal password.</div>", PREFIX, nav=False),
                  headers={"WWW-Authenticate": 'Basic realm="VaultBox"'})

    def form(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 16384:
            return {}
        raw = self.rfile.read(n).decode(errors="replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def same_origin(self) -> bool:
        src = self.headers.get("Origin") or self.headers.get("Referer")
        if not src:
            return False
        return urllib.parse.urlparse(src).netloc == self.headers.get("Host")

    # -- dispatch ----------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        cfg = C.load()
        path = urllib.parse.urlparse(self.path).path
        tls = self.server.kind == "tls"
        local_ip = self.connection.getsockname()[0]
        ap = (not tls) and local_ip == cfg["ap_address"]
        prefix = ""
        if path == PREFIX or path.startswith(PREFIX + "/"):
            prefix, path = PREFIX, (path[len(PREFIX):] or "/")
        if tls and not prefix:
            return self.send(404, b"not found", "text/plain")

        if path == "/ca.crt":
            return self.ca()
        host = self.host_only()
        own = {cfg["ap_address"], cfg["hostname"] + ".local", cfg["hostname"], "localhost", "127.0.0.1"}
        if ap:
            if host not in own and not host.startswith("10.42."):
                return self.redirect("http://%s/" % cfg["ap_address"])  # captive-portal probe
            # Anyone holding the unit can join the hotspot, so this is not proof of ownership.
            if path not in HOTSPOT_OPEN:
                secure = "https://%s%s%s" % (cfg["ap_address"], PREFIX, path)
                if method == "GET":
                    return self.redirect(secure)
                return self.send(403, b"sign in over https to do that", "text/plain")
        elif not tls:
            # normal network on plain HTTP: landing page only
            if path == "/":
                return self.send(200, self.landing(cfg, host))
            return self.redirect("https://%s%s/" % (self.headers.get("Host", host), PREFIX))
        elif not self.authed(cfg):
            return self.need_auth()

        if method == "POST" and not self.same_origin():
            return self.send(403, b"cross-origin request refused", "text/plain")
        try:
            self.dispatch(method, path, prefix, cfg)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # pragma: no cover
            self.send(500, page("Error", "<div class='card bad'>%s</div>" % esc(repr(e)), prefix))

    def landing(self, cfg, host) -> bytes:
        h = esc(self.headers.get("Host", host))
        ua = self.headers.get("User-Agent", "")
        return page("Welcome", f"""<div class=card><h2>1. Download the certificate</h2>
<p>This lets your phone trust your VaultBox. Do it once per phone.</p>
<a class=btn href="/ca.crt">Download certificate</a></div>
{cert_steps(ua)}
<div class=card><h2>2. Open your vault</h2><p><a class=btn href="https://{h}/">Open vault</a></p>
<p class=muted>Admin portal: <a href="https://{h}{PREFIX}/">{h}{PREFIX}/</a></p></div>""", "", nav=False)

    def ca(self):
        cfg = C.load()
        try:
            with open(cfg["ca_cert_path"], "rb") as f:
                data = f.read()
        except OSError:
            return self.send(404, b"certificate not generated yet", "text/plain")
        self.send(200, data, "application/x-x509-ca-cert", {"Content-Disposition": 'attachment; filename="vaultbox-ca.crt"'})

    def dispatch(self, method, path, prefix, cfg):
        if method == "GET":
            if path == "/":
                return self.send(200, dashboard(cfg, prefix, self.headers.get("User-Agent", "")))
            if path == "/settings":
                return self.send(200, settings_page(cfg, prefix))
            if path == "/wifi":
                return self.send(200, wifi_page(prefix))
            if path == "/backup":
                return self.send(200, backup_page(cfg, prefix))
            if path == "/status.json":
                return self.send(200, json.dumps(read_state()).encode(), "application/json")
            return self.send(404, page("Not found", "<div class=card>Not found</div>", prefix))
        f = self.form()
        if path == "/settings":
            new = C.apply_form(cfg, f)
            new["travel_mode"] = cfg["travel_mode"]
            C.save(new)
            return self.send(200, settings_page(new, prefix, '<div class="card">Saved.</div>'))
        if path == "/test-notify":
            res = []
            eff = dict(cfg, notify_email=cfg["notify_email"] or vault_email())
            cfg = eff
            for name, fn in notify.channels(cfg):
                try:
                    fn(cfg, "Test", "VaultBox test notification")
                    res.append("%s: sent" % name)
                except Exception as e:
                    res.append("%s: FAILED (%s)" % (name, e))
            msg = '<div class="card">%s</div>' % esc("; ".join(res) or "No channel configured (set an ntfy topic or email + SMTP host).")
            return self.send(200, settings_page(cfg, prefix, msg))
        if path == "/travel":
            cfg["travel_mode"] = not cfg["travel_mode"]
            C.save(cfg)
            return self.redirect(prefix + "/")
        if path == "/wifi":
            ssid = (f.get("ssid_manual") or f.get("ssid_pick") or "").strip()
            if not ssid or len(ssid) > 32:
                return self.send(400, wifi_page(prefix, '<div class="card bad">Enter a network name.</div>'))
            pw = f.get("password", "")
            if pw and not (8 <= len(pw) <= 63):
                return self.send(400, wifi_page(prefix, '<div class="card bad">Wi-Fi passwords are 8-63 characters.</div>'))
            net.add_network(ssid, pw)
            os.makedirs(C.RUN_DIR, exist_ok=True)
            open(os.path.join(C.RUN_DIR, "net_retry"), "w").close()
            return self.send(200, page("Connecting", '<div class=card><h2>Connecting to %s...</h2><p>The hotspot will turn off. Rejoin your normal Wi-Fi, then open the address on the VaultBox screen (or %s.local). If it fails the hotspot returns in about a minute.</p></div>' % (esc(ssid), esc(cfg["hostname"])), prefix, nav=False))
        if path == "/backup":
            return self.backup(f, cfg, prefix)
        self.send(404, page("Not found", "<div class=card>Not found</div>", prefix))

    def backup(self, f, cfg, prefix):
        p1, p2 = f.get("passphrase", ""), f.get("passphrase2", "")
        if len(p1) < 8 or p1 != p2:
            return self.send(400, backup_page(cfg, prefix, '<div class="card bad">Passphrases must match and be at least 8 characters.</div>'))
        if not _backup_lock.acquire(blocking=False):
            return self.send(429, backup_page(cfg, prefix, '<div class="card warn">A backup is already running.</div>'))
        path = None
        try:
            fp = vault.stats(cfg["vw_data_dir"])["fingerprint"]
            path = backups.make_encrypted_backup(cfg["vw_data_dir"], p1)
            size = os.path.getsize(path)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % os.path.basename(path))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(path, "rb") as src:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            self.wfile.flush()
            backups.mark_done(fp)
        finally:
            _backup_lock.release()
            if path and os.path.exists(path):
                os.unlink(path)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, kind):
        self.kind = kind
        super().__init__(addr, Handler)


def main():
    plain = Server(("0.0.0.0", int(os.environ.get("VAULTBOX_PORTAL_PLAIN", "80"))), "plain")
    tls = Server(("127.0.0.1", int(os.environ.get("VAULTBOX_PORTAL_TLS", "8080"))), "tls")
    threading.Thread(target=tls.serve_forever, daemon=True).start()
    plain.serve_forever()


if __name__ == "__main__":
    main()
