"""Draw the 250x122 landscape e-ink screens with Pillow."""
from __future__ import annotations

import os
import time

from PIL import Image, ImageDraw, ImageFont

from .charge import battery_label
from .vault import human_size

W, H = 250, 122
FONT_DIRS = ("/usr/share/fonts/truetype/dejavu", "/Library/Fonts", "/System/Library/Fonts/Supplemental")
_cache = {}


def font(size: int, bold=False):
    key = (size, bold)
    if key in _cache:
        return _cache[key]
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", "Arial Bold.ttf" if bold else "Arial.ttf"]
    f = None
    for d in FONT_DIRS:
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                f = ImageFont.truetype(p, size)
                break
        if f:
            break
    _cache[key] = f or ImageFont.load_default()
    return _cache[key]


def draw_padlock(d: ImageDraw.ImageDraw, x: int, y: int, openness: float) -> None:
    """Padlock ~40px wide. openness 0 = locked/closed shackle, 1 = fully open."""
    t = max(0.0, min(1.0, openness))
    body_top = y + 24
    lift = int(round(9 * t))
    gap = int(round(11 * t))
    top = y + 12 - lift  # centre of shackle arc
    # shackle
    d.arc([x + 7, top - 12, x + 33, top + 12], 180, 360, fill=0, width=4)
    d.line([x + 8, top, x + 8, body_top], fill=0, width=4)
    d.line([x + 32, top, x + 32, body_top - gap], fill=0, width=4)
    # body
    d.rounded_rectangle([x, body_top, x + 40, body_top + 32], radius=4, fill=0)
    cx, cy = x + 20, body_top + 13
    d.ellipse([cx - 4, cy - 4, cx + 4, cy + 4], fill=255)
    d.polygon([(cx - 2, cy + 2), (cx + 2, cy + 2), (cx + 3, cy + 12), (cx - 3, cy + 12)], fill=255)


def draw_battery(d, x, y, pct, plugged=None):
    d.rectangle([x, y, x + 26, y + 13], outline=0, width=2)
    d.rectangle([x + 27, y + 4, x + 29, y + 9], fill=0)
    if pct is not None:
        w = int(round(22 * max(0, min(100, pct)) / 100.0))
        if w:
            d.rectangle([x + 2, y + 2, x + 2 + w, y + 11], fill=0)


def _fmt_age(bk):
    if bk.get("age_days") is None:
        return "never"
    a = bk["age_days"]
    return "today" if a < 1 else "%dd ago" % a


def render_main(snap: dict, cfg: dict, openness: float = None) -> Image.Image:
    img = Image.new("1", (W, H), 255)
    d = ImageDraw.Draw(img)
    unlocked = snap["unlocked"]
    if openness is None:
        openness = 1.0 if unlocked else 0.0
    draw_padlock(d, 8, 15, openness)
    label = "UNLOCKED" if unlocked else "LOCKED"
    f = font(9, True)
    tw = d.textlength(label, font=f)
    d.text((30 - tw / 2, 82), label, font=f, fill=0)

    x = 62
    b = snap["battery"]
    pct = b.get("level") if b.get("ok") else None
    draw_battery(d, x, 6, pct)
    d.text((x + 36, 4), ("%d%%" % round(pct)) if pct is not None else "--%", font=font(14, True), fill=0)
    d.text((x + 80, 7), battery_label(b, cfg), font=font(10), fill=0)

    net = snap["net"]
    d.text((x, 26), net.get("ip") or "no network", font=font(13, True), fill=0)
    d.text((x, 43), "%s.local" % cfg["hostname"], font=font(11), fill=0)

    v = snap["vault"]
    d.text((x, 60), "Vault %s \u00b7 %d items" % (human_size(v.get("size", 0)), v.get("items", 0)), font=font(11), fill=0)

    bk = snap["backup"]
    if not bk.get("off"):  # reminders off: don't show a "never backed up" line either
        line = "Backup: " + _fmt_age(bk) + ("  *unsaved" if bk.get("changed") and not bk.get("due") else "")
        d.text((x, 76), line, font=font(11), fill=0)

    # bottom status bar: alert (inverted) or quiet status
    alerts = snap.get("alerts") or []
    if alerts:
        d.rectangle([0, H - 20, W, H], fill=0)
        d.text((6, H - 18), " | ".join(alerts)[:34], font=font(12, True), fill=255)
    else:
        d.line([0, H - 20, W, H - 20], fill=0)
        wifi = net.get("ssid") or ("hotspot" if net.get("mode") == "ap" else "offline")
        d.text((6, H - 17), "%s  \u00b7  %s" % (wifi[:14], time.strftime("%H:%M", time.localtime(snap["ts"]))), font=font(10), fill=0)
        d.text((W - 6, H - 17), "VW ok" if not v.get("down") else "VW DOWN", font=font(10, True), fill=0, anchor="ra")
    return img


def qr_image(data: str, max_px: int):
    """Black/white QR scaled to an integer module size that fits max_px (None if qrcode missing)."""
    try:
        import qrcode
        qr = qrcode.QRCode(border=2, box_size=1, error_correction=qrcode.constants.ERROR_CORRECT_L)
        qr.add_data(data)
        qr.make(fit=True)
        n = len(qr.get_matrix())
        scale = max(1, max_px // n)
        return qr.make_image(fill_color="black", back_color="white").convert("1").resize((n * scale, n * scale), Image.NEAREST)
    except Exception:
        return None


def render_connect(cfg: dict, url: str, heading: str, hint: str, name: str = None, alt: str = None) -> Image.Image:
    """Big QR of the full HTTPS address: scan with the phone camera, nothing to type."""
    img = Image.new("1", (W, H), 255)
    d = ImageDraw.Draw(img)
    qi = qr_image(url, H - 4)
    qx = 8
    if qi:
        img.paste(qi, (2, (H - qi.size[1]) // 2))
        qx = qi.size[0] + 8
    d.text((qx, 8), heading, font=font(13, True), fill=0)
    scheme, _, rest = url.partition("//")
    d.text((qx, 30), scheme + "//", font=font(10), fill=0)
    # Show the memorable name as the main line; the QR encodes `url` (IP), which works everywhere.
    d.text((qx, 42), name or rest.rstrip("/"), font=font(12, True), fill=0)
    y = 60
    if alt:
        d.text((qx, y), "or " + alt, font=font(10), fill=0)
        y += 15
    for i, line in enumerate(hint.split("\n")):
        d.text((qx, y + 2 + i * 12), line, font=font(10), fill=0)
    return img


def render_ap(cfg: dict, ip: str, step: int = 1, fresh: bool = True) -> Image.Image:
    """Hotspot screens. Step 1 (default, until a phone joins): join the Wi-Fi, with the password.
    Step 2 (shown automatically once a phone is connected): first-time setup -> pick your home Wi-Fi;
    travel hotspot -> open the vault."""
    if step == 2:
        if fresh:
            return render_connect(cfg, "http://%s/wifi" % ip, "STEP 2: PICK WI-FI", "Choose your home Wi-Fi\nand enter its password\n(page may open itself)")
        return render_connect(cfg, "https://%s/" % ip, "OPEN VAULT", "Camera on this code\nOr type the address")
    img = Image.new("1", (W, H), 255)
    d = ImageDraw.Draw(img)
    qi = qr_image("WIFI:T:WPA;S:%s;P:%s;;" % (cfg["ap_ssid"], cfg["ap_password"]), H - 4)
    qx = 8
    if qi:
        img.paste(qi, (2, (H - qi.size[1]) // 2))
        qx = qi.size[0] + 8
    d.text((qx, 4), "STEP 1: JOIN WI-FI", font=font(12, True), fill=0)
    d.text((qx, 22), "On your phone, join:", font=font(10), fill=0)
    d.text((qx, 35), cfg["ap_ssid"], font=font(14, True), fill=0)
    d.text((qx, 54), "Password:", font=font(10), fill=0)
    d.text((qx, 66), cfg["ap_password"], font=font(13, True), fill=0)
    d.text((qx, 90), "or scan the code to join", font=font(9), fill=0)
    return img


def render_message(title: str, line: str = "") -> Image.Image:
    img = Image.new("1", (W, H), 255)
    d = ImageDraw.Draw(img)
    draw_padlock(d, 105, 14, 0.0)
    d.text((W // 2, 82), title, font=font(14, True), fill=0, anchor="ma")
    if line:
        d.text((W // 2, 102), line, font=font(10), fill=0, anchor="ma")
    return img


def render_off(reason: str, start: str) -> Image.Image:
    """Stays on the panel with no power, so it must not look like a running device: white on solid black."""
    img = Image.new("1", (W, H), 0)
    d = ImageDraw.Draw(img)
    d.text((W // 2, 6), "POWERED OFF", font=font(28, True), fill=255, anchor="ma")
    d.line((12, 44, W - 12, 44), fill=255, width=2)
    d.text((W // 2, 52), "Vault server is NOT running", font=font(13, True), fill=255, anchor="ma")
    d.text((W // 2, 72), reason, font=font(11), fill=255, anchor="ma")
    d.text((W // 2, 92), "To start:", font=font(11), fill=255, anchor="ma")
    d.text((W // 2, 106), start, font=font(11, True), fill=255, anchor="ma")
    return img
