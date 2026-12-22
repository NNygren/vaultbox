#!/usr/bin/env bash
# VaultBox installer for Raspberry Pi Zero 2 W (64-bit Raspberry Pi OS Trixie Lite).
# Usage: sudo ./install.sh [hostname]      (default hostname: vaultbox)
# Safe to re-run: existing config, secrets and the vault data are preserved.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HOSTNAME_WANTED="${1:-vaultbox}"
VW_TAG="${VW_TAG:-latest}"
CFG=/etc/vaultbox/config.json

[ "$(id -u)" = 0 ] || { echo "Run as root: sudo ./install.sh"; exit 1; }
[ "$(uname -m)" = aarch64 ] || { echo "Needs a 64-bit OS (aarch64); found $(uname -m)."; exit 1; }
. /etc/os-release
[ "${VERSION_CODENAME:-}" = trixie ] || echo "WARNING: tested for Debian/RPi OS trixie, found ${VERSION_CODENAME:-unknown}."

step() { printf '\n==> %s\n' "$*"; }

step "Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq caddy avahi-daemon network-manager iw openssl sqlite3 curl ca-certificates \
  netcat-openbsd python3 python3-pil python3-spidev python3-gpiozero python3-lgpio python3-qrcode \
  fonts-dejavu-core libssl3t64 libpq5 libmariadb3 zram-tools i2c-tools

step "Hostname: $HOSTNAME_WANTED"
hostnamectl set-hostname "$HOSTNAME_WANTED"
if ! grep -q "^127.0.1.1[[:space:]]*$HOSTNAME_WANTED\$" /etc/hosts; then
  sed -i "/^127.0.1.1/d" /etc/hosts
  echo "127.0.1.1 $HOSTNAME_WANTED" >> /etc/hosts
fi

step "Hardware: SPI + I2C on, Bluetooth off, low-power tweaks"
CONF=/boot/firmware/config.txt
if [ -f "$CONF" ] && ! grep -q '# vaultbox begin' "$CONF"; then
  cat >> "$CONF" <<'CONFEOF'

# vaultbox begin
dtparam=spi=on
dtparam=i2c_arm=on
dtoverlay=disable-bt
dtparam=audio=off
gpu_mem=16
# vaultbox end
CONFEOF
  REBOOT_NEEDED=1
fi
systemctl disable --now bluetooth hciuart 2>/dev/null || true
mkdir -p /etc/systemd/journald.conf.d
install -m 644 "$HERE/deploy/journald.conf" /etc/systemd/journald.conf.d/vaultbox.conf
printf 'ALGO=zstd\nPERCENT=50\n' > /etc/default/zramswap
systemctl enable --now zramswap 2>/dev/null || true
printf 'vm.swappiness=100\n' > /etc/sysctl.d/90-vaultbox.conf

step "Wi-Fi: disable power-save (the Zero otherwise drops off the network when idle)"
mkdir -p /etc/NetworkManager/conf.d
printf '[connection]\nwifi.powersave = 2\n' > /etc/NetworkManager/conf.d/vaultbox-wifi-powersave.conf

step "PiSugar power manager"
if ! systemctl cat pisugar-server >/dev/null 2>&1; then
  echo "pisugar-server is not installed."
  if [ -t 0 ]; then
    read -r -p "Download and run PiSugar's official installer (choose PiSugar 3 when asked)? [y/N] " ans
    if [ "${ans:-n}" = y ]; then
      curl -fsSL https://cdn.pisugar.com/release/pisugar-power-manager.sh -o /tmp/pisugar-install.sh
      echo "sha256: $(sha256sum /tmp/pisugar-install.sh | cut -d' ' -f1)"
      bash /tmp/pisugar-install.sh -c release
    fi
  fi
  systemctl cat pisugar-server >/dev/null 2>&1 || { echo "Install pisugar-server (https://github.com/PiSugar/pisugar-power-manager-rs) and re-run this script."; exit 1; }
fi
# pisugar-server defaults to unauthenticated TCP/web listeners on ALL interfaces; its button
# shell commands run as root, so that would be remote root for anyone on the LAN. Use a root-only socket.
# It does not remove its old socket, so without this every restart ends in "Address in use".
mkdir -p /etc/systemd/system/pisugar-server.service.d
printf '[Service]\nExecStartPre=-/bin/rm -f /run/pisugar-server.sock\n' > /etc/systemd/system/pisugar-server.service.d/vaultbox.conf
systemctl daemon-reload
PS_OPTS="OPTS=--config config.json --model 'PiSugar 3' --uds /run/pisugar-server.sock --uds-mode 600"
if ! grep -qxF "$PS_OPTS" /etc/default/pisugar-server; then
  echo "$PS_OPTS" > /etc/default/pisugar-server
  systemctl daemon-reload
  systemctl enable pisugar-server
  systemctl restart pisugar-server
  sleep 3
fi
systemctl enable --now pisugar-server

step "Vaultwarden ($VW_TAG)"
id vaultwarden >/dev/null 2>&1 || useradd --system --home /var/lib/vaultwarden --shell /usr/sbin/nologin vaultwarden
mkdir -p /opt/vaultwarden /var/lib/vaultwarden
if [ -x "$HERE/vendor/vaultwarden/vaultwarden" ]; then
  echo "using bundled binary in vendor/vaultwarden"
  cp -a "$HERE/vendor/vaultwarden/." /opt/vaultwarden/
else
  python3 "$HERE/scripts/fetch_vaultwarden.py" /opt/vaultwarden "$VW_TAG"
fi
if ldd /opt/vaultwarden/vaultwarden | grep -q 'not found'; then
  echo "Missing libraries for vaultwarden:"; ldd /opt/vaultwarden/vaultwarden | grep 'not found'; exit 1
fi
chown -R vaultwarden:vaultwarden /var/lib/vaultwarden

step "VaultBox code"
mkdir -p /opt/vaultbox /etc/vaultbox
rm -rf /opt/vaultbox/src /opt/vaultbox/vendor
cp -a "$HERE/src" /opt/vaultbox/src
cp -a "$HERE/vendor/waveshare_epd" /opt/vaultbox/vendor_tmp && mkdir -p /opt/vaultbox/vendor && mv /opt/vaultbox/vendor_tmp /opt/vaultbox/vendor/waveshare_epd
cat > /usr/local/bin/vaultboxctl <<'CTL'
#!/bin/sh
PYTHONPATH=/opt/vaultbox/src exec /usr/bin/python3 -m vaultbox.ctl "$@"
CTL
chmod 755 /usr/local/bin/vaultboxctl

step "Configuration"
if [ ! -f "$CFG" ]; then
  AP_PASS="$(python3 -c "import secrets;a='abcdefghijkmnpqrstuvwxyz23456789';print(''.join(secrets.choice(a) for _ in range(12)))")"
  PORTAL_PASS="$(python3 -c "import secrets;a='abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789';print(''.join(secrets.choice(a) for _ in range(16)))")"
  python3 - "$CFG" "$HOSTNAME_WANTED" "$AP_PASS" "$PORTAL_PASS" <<'PY'
import json, sys, os
path, host, ap, portal = sys.argv[1:5]
cfg = {"hostname": host, "ap_password": ap, "portal_password": portal}
with open(path, "w") as f: json.dump(cfg, f, indent=2)
os.chmod(path, 0o600)
PY
  FIRST_INSTALL=1
fi
read_cfg() { python3 -c "import json,sys;print(json.load(open('$CFG')).get(sys.argv[1], ''))" "$1"; }
AP_ADDRESS="$(PYTHONPATH=/opt/vaultbox/src python3 -c 'from vaultbox import config; print(config.load()["ap_address"])')"
[ -f /etc/vaultbox/vaultwarden.env ] || sed "s/@HOSTNAME@/$HOSTNAME_WANTED/" "$HERE/deploy/vaultwarden.env" > /etc/vaultbox/vaultwarden.env
chown root:vaultwarden /etc/vaultbox/vaultwarden.env; chmod 640 /etc/vaultbox/vaultwarden.env

step "Caddy (HTTPS with a private CA)"
install -m 644 "$HERE/deploy/Caddyfile" /etc/caddy/Caddyfile
mkdir -p /etc/systemd/system/caddy.service.d
install -m 644 "$HERE/deploy/caddy-override.conf" /etc/systemd/system/caddy.service.d/vaultbox.conf
install -m 644 "$HERE/deploy/tmpfiles.conf" /etc/tmpfiles.d/vaultbox.conf
systemd-tmpfiles --create

step "Hotspot captive-portal DNS"
mkdir -p /etc/NetworkManager/dnsmasq-shared.d
sed "s/@AP_ADDRESS@/$AP_ADDRESS/" "$HERE/deploy/dnsmasq-captive.conf" > /etc/NetworkManager/dnsmasq-shared.d/vaultbox-captive.conf
systemctl enable --now NetworkManager
systemctl disable --now dhcpcd 2>/dev/null || true

step "Services"
for u in vaultwarden vaultbox-daemon vaultbox-portal vaultbox-net; do
  install -m 644 "$HERE/deploy/systemd/$u.service" /etc/systemd/system/$u.service
done
systemctl daemon-reload
systemctl restart systemd-journald
systemctl enable vaultwarden caddy vaultbox-daemon vaultbox-portal vaultbox-net avahi-daemon
systemctl restart vaultwarden caddy
# Force Caddy to create its local CA, then record where the root cert lives.
sleep 3; curl -sk --resolve "$HOSTNAME_WANTED.local:443:127.0.0.1" "https://$HOSTNAME_WANTED.local/alive" >/dev/null || true
CA="$(find /var/lib/caddy -name root.crt 2>/dev/null | head -1 || true)"
if [ -n "$CA" ]; then
  python3 - "$CFG" "$CA" <<'PY'
import json, sys
c = json.load(open(sys.argv[1])); c["ca_cert_path"] = sys.argv[2]
json.dump(c, open(sys.argv[1], "w"), indent=2)
PY
else
  echo "WARNING: Caddy root certificate not found yet; set ca_cert_path in $CFG once it exists."
fi

step "PiSugar button + safe shutdown"
# Measured voltage table, so the percentage means share of run time left.
systemctl stop pisugar-server
python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts/apply_battery_curve.py"
systemctl start pisugar-server
sleep 3
pisugar() { echo "$1" | nc -U -q 1 /run/pisugar-server.sock >/dev/null 2>&1 || echo "  (could not send: $1)"; }
# Holding the power button asks for a clean shutdown (so the screen says so) instead of cutting power.
pisugar "set_soft_poweroff_shell /usr/local/bin/vaultboxctl shutdown"
pisugar "set_soft_poweroff true"
pisugar "set_auto_power_on true"   # boot when USB power returns, e.g. after running flat
pisugar "set_button_shell single /usr/local/bin/vaultboxctl button single"
pisugar "set_button_shell double /usr/local/bin/vaultboxctl button double"
pisugar "set_button_shell long /usr/local/bin/vaultboxctl button long"
for k in single double long; do pisugar "set_button_enable $k 1"; done
pisugar "set_safe_shutdown_level 1"
pisugar "set_safe_shutdown_delay 30"

systemctl restart vaultbox-daemon vaultbox-portal vaultbox-net

step "Done"
cat <<MSG

  Vault:   https://$HOSTNAME_WANTED.local/        (or https://<ip shown on the screen>/)
  Portal:  https://$HOSTNAME_WANTED.local/vaultbox/   user: admin   password: $(read_cfg portal_password)
  Hotspot: Wi-Fi "$(PYTHONPATH=/opt/vaultbox/src python3 -c 'from vaultbox import config; print(config.load()["ap_ssid"])')"  password: $(read_cfg ap_password)   address: https://$AP_ADDRESS/

  Phones must trust the VaultBox certificate once: open http://$HOSTNAME_WANTED.local/ (or http://$AP_ADDRESS/
  on the hotspot) and download the certificate.
  Create your account first at the Vault address; signups close automatically afterwards.

  PiSugar button:  single = show address QR   double = hotspot on/off   long = safe shutdown
  Battery: charge held at ~80% (change in the portal; 'travel mode' charges to 100%).

MSG
[ "${REBOOT_NEEDED:-0}" = 1 ] && echo "  >>> Reboot now to enable SPI/I2C:  sudo reboot" || true
