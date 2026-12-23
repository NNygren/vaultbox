# VaultBox

A portable, battery-backed [Vaultwarden](https://github.com/dani-garcia/vaultwarden) password server for a
**Raspberry Pi Zero 2 W + PiSugar 3 + Waveshare 2.13" V4 e-ink display**. It shows its state on the e-ink screen
(an animated padlock, battery, address, vault size, backup age), sets itself up from a phone with no keyboard or
monitor, and keeps the battery healthy.

There are many Pwnagotchi case styles available, I like this one https://makerworld.com/en/models/558564-pwnagotchi-case?from=search#profileId-477719

| Status | Address QR | First-time setup |
|---|---|---|
| ![status](previews/screens.png) | ![address](previews/connect_name.png) | ![setup](previews/setup_flow.png) |

(Renderings from the same drawing code that drives the panel, upscaled 3x. The first image is a sheet of all screens.)

## Features
- **Vaultwarden, tuned for 512 MB:** native arm64 binary + SQLite (no Docker), memory-limited under systemd,
  sign-ups close automatically after the first account, admin panel off.
- **HTTPS that works offline:** Caddy with a private CA; certificates are issued on demand for any name or IP.
  The setup page walks each phone through trusting it once (iPhone and Android steps).
- **Finds you anywhere:** joins saved Wi-Fi; if there is none (or you double-press the button) it opens its own
  hotspot with a captive portal at a fixed address, `10.42.0.1`. The screen shows a join-Wi-Fi QR with the password,
  then moves on by itself when a phone connects. A QR of the vault address is one button press away.
- **Padlock = a signed-in client is active** (any API request carrying a login token in the last 60 s, read from
  Caddy's access log). Merely loading the login page does not count.
- **Battery longevity:** holds charge at ~80% while plugged in (enforced in software; the PiSugar's hardware range
  is set but was observed not to stop charging), "travel mode" charges to 100%, safe shutdown on critical battery.
- **Honest percentage:** a voltage table measured on this hardware replaces PiSugar's built-in one, so the
  number tracks run time left (`scripts/apply_battery_curve.py`; about 6 h idle on a full charge).
- **Flip the screen** 180° from Settings, for cases that mount it the other way up.
- **Alerts** on the e-ink screen, ntfy and email: low battery, vault service down, and **backup due** (0 days turns it off), which only
  fires when the vault has *changed* since the last backup and the interval (default 30 days) has passed. The email
  includes step-by-step instructions (never the portal password).
- **Encrypted backups:** download from the portal; AES-256 with a passphrase you type each time, never stored.
- **Calm display:** 1-point battery wobble ignored, minor changes batched into one redraw per 5 minutes, panel kept
  awake between updates; only real events redraw immediately.

- **Saves power when travelling:** on battery it powers off after 20 unused minutes (adjustable, 0 = never).
  Bitwarden apps keep their own copy of the vault, so saved passwords stay readable; start VaultBox to add,
  change or sync. The panel then shows a white-on-black **POWERED OFF** screen. It starts again from the
  power button (tap, then hold) or when USB power returns.

PiSugar button: **single** = address QR on/off, **double** = hotspot on/off, **long** = safe shutdown.

## Install
Start from a fresh 64-bit Raspberry Pi OS **Trixie** Lite with SSH enabled and an internet connection.
Use either option.

### Option A: on the Pi (you're already SSH'd in)
```
sudo apt update && sudo apt install -y git
git clone https://github.com/NNygren/vaultbox.git
cd vaultbox
sudo ./install.sh                  # or: sudo ./install.sh <hostname>
sudo reboot
```

### Option B: copy from another computer
On that computer, in the folder that contains your copy of `vaultbox`:
```
scp -r vaultbox pi@<pi-address>:~
ssh -t pi@<pi-address>
```
Then, on the Pi:
```
cd vaultbox
sudo ./install.sh                  # or: sudo ./install.sh <hostname>
sudo reboot
```

The default hostname is `vaultbox`. If your SSH session drops during the install, reconnect and run
`sudo ./install.sh` again (with the same hostname, if you gave one).

The installer prints the portal password and hotspot password once (they live in the root-only
`/etc/vaultbox/config.json`). If PiSugar's software is missing it offers to run PiSugar's official installer.
Re-running is safe. For an offline install, put an arm64 build in `vendor/vaultwarden/`.

Then open `https://vaultbox.local/` (or the IP shown on the screen), trust the certificate from
`http://vaultbox.local/`, and create your account. Admin portal: `https://vaultbox.local/vaultbox/` (user `admin`).

## Security notes
- `pisugar-server` ships listening on all interfaces with no authentication, and its button commands run as root.
  The installer switches it to a root-only Unix socket and disables its TCP/web listeners.
- Portal: HTTPS + basic auth, same-origin checks on every POST. The hotspot password is shown on the screen, so there only the status page and Wi-Fi setup are
  open; backup and settings need the portal login. The hotspot itself is protected by the
  WPA password (change `ap_password` if the device is shared). Wi-Fi and SMTP secrets sit in a 0600 file.
- Backups are encrypted before they leave the device; restore steps are in the portal's Backup page.

## Layout
`src/vaultbox/` (daemon, display, render, portal, net, charge, notify, backups, vault) · `deploy/` Caddyfile and
systemd units · `scripts/fetch_vaultwarden.py` (pulls the arm64 binary from the official image, verifying digests)
· `vendor/waveshare_epd/` (Waveshare's driver, unmodified, under its own license) · `tests/`.

## Tests
`pip install pillow qrcode pytest && PYTHONPATH=src pytest tests` (hardware is faked: PiSugar server, panel, nmcli).

## Status
Built and exercised on a real Pi Zero 2 W (Trixie): install, HTTPS, hotspot and captive page, Wi-Fi hand-off,
charge cap, padlock detection, button actions. **Not yet verified:** an actual vault login end to end, backup
restore, SMTP/ntfy delivery, how the QR codes scan off the physical e-ink, and long-term panel ghosting.
The Bitwarden Android app may ignore user-installed CA certificates on some versions (the web vault works).

## License
MIT (see [LICENSE](LICENSE)). The driver in `vendor/waveshare_epd/` is Waveshare's and keeps the license in its file headers.
