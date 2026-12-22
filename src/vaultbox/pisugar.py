"""Client for pisugar-server's TCP text protocol (default 127.0.0.1:8423)."""
from __future__ import annotations

import socket


class PiSugarError(Exception):
    pass


def _bool(s):
    return str(s).strip().lower() == "true"


class PiSugar:
    def __init__(self, host="127.0.0.1", port=8423, timeout=3.0, socket_path=None):
        self.host, self.port, self.timeout, self.socket_path = host, port, timeout, socket_path

    def _connect(self):
        if self.socket_path:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            try:
                s.connect(self.socket_path)
            except OSError:
                s.close()
                raise
            return s
        return socket.create_connection((self.host, self.port), timeout=self.timeout)

    def command(self, line: str) -> str:
        try:
            with self._connect() as s:
                s.settimeout(self.timeout)
                s.sendall(line.encode() + b"\n")
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = s.recv(1024)
                    if not chunk:
                        break
                    buf += chunk
        except OSError as e:
            raise PiSugarError(str(e)) from e
        return buf.decode(errors="replace").strip()

    def get(self, name: str):
        """Returns the value part of 'name: value'."""
        reply = self.command("get " + name)
        if ":" not in reply:
            raise PiSugarError("bad reply for %s: %r" % (name, reply))
        return reply.split(":", 1)[1].strip()

    def _try(self, name, conv):
        try:
            return conv(self.get(name))
        except (PiSugarError, ValueError):
            return None

    def status(self) -> dict:
        """Best-effort battery status. 'ok' False if the server is unreachable."""
        level = self._try("battery", float)
        if level is None:
            return {"ok": False}

        def rng(v):
            a, b = [float(x) for x in v.replace(" ", "").split(",")[:2]]
            return (a, b)

        return {
            "ok": True,
            "level": level,
            "voltage": self._try("battery_v", float),
            "plugged": self._try("battery_power_plugged", _bool),
            "charging": self._try("battery_charging", _bool),
            "allow_charging": self._try("battery_allow_charging", _bool),
            "range": self._try("battery_charging_range", rng),
            "model": self._try("model", str),
        }

    def set_charging_range(self, lo: int, hi: int) -> None:
        self.command("set_battery_charging_range %d,%d" % (lo, hi))

    def set_allow_charging(self, allow: bool) -> None:
        self.command("set_allow_charging " + ("true" if allow else "false"))

    def set_button_shell(self, kind: str, shell: str) -> None:
        self.command("set_button_shell %s %s" % (kind, shell))
        self.command("set_button_enable %s 1" % kind)

    def set_safe_shutdown(self, level: int, delay: int) -> None:
        self.command("set_safe_shutdown_level %d" % level)
        self.command("set_safe_shutdown_delay %d" % delay)
