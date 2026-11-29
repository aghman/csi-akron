"""Configure nodes over USB serial or UDP, and discover nodes on the LAN."""

from __future__ import annotations

import json
import socket
import time

from .ingest import _reuse
from .wire import HOST_PORT, MAGIC_CMD, MAGIC_HELLO, MAGIC_REPLY, NODE_PORT

# Order matters for provisioning: identity first, Wi-Fi last, then save + reboot.
SETTABLE = ["id", "name", "mode", "band", "ch", "bw", "phy", "sound_hz", "ping_hz", "txpwr", "serial", "udp",
            "host", "port", "promisc", "force_lltf", "accept_other", "led", "bssid", "ssid", "pass"]


def serial_command(port: str, line: str, timeout: float = 3.0, baud: int = 921600) -> dict:
    """Send one command line and wait for its ``RES {json}`` reply."""
    import serial

    with serial.Serial(port, baud, timeout=0.2) as ser:
        ser.reset_input_buffer()
        ser.write((line.strip() + "\n").encode())
        deadline = time.time() + timeout
        buf = b""
        while time.time() < deadline:
            buf += ser.read(ser.in_waiting or 1)
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                txt = raw.decode("ascii", "replace").strip()
                if txt.startswith("RES "):
                    return json.loads(txt[4:])
    raise TimeoutError(f"no reply from {port} to {line!r}")


def udp_command(ip: str, line: str, timeout: float = 2.0) -> dict:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(MAGIC_CMD + line.encode(), (ip, NODE_PORT))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, (src, _) = s.recvfrom(4096)
            except socket.timeout:
                break
            if src == ip and data[:4] == MAGIC_REPLY:
                return json.loads(data[4:])
    raise TimeoutError(f"no reply from {ip} to {line!r}")


def command(target: str, line: str) -> dict:
    """``target`` is a serial port path (/dev/...) or an IPv4 address."""
    if target.startswith("/dev/") or target.upper().startswith("COM"):
        return serial_command(target, line)
    return udp_command(target, line)


def provision(target: str, settings: dict[str, str], reboot: bool = True) -> list[tuple[str, dict]]:
    """Apply settings in a safe order, save to NVS, optionally reboot."""
    unknown = set(settings) - set(SETTABLE)
    if unknown:
        raise ValueError(f"unknown setting(s): {sorted(unknown)}; valid: {SETTABLE}")
    out = []
    for key in SETTABLE:
        if key in settings:
            line = f"set {key} {settings[key]}"
            res = command(target, line)
            out.append((f"set {key} ***" if key == "pass" else line, res))
            if not res.get("ok"):
                raise RuntimeError(f"{line.split()[1]}: {res.get('error')}")
    out.append(("save", command(target, "save")))
    if reboot:
        out.append(("reboot", command(target, "reboot")))
    return out


def discover(timeout: float = 5.0, port: int = HOST_PORT) -> dict[str, dict]:
    """Listen for node announces (CSIH broadcasts) for ``timeout`` seconds."""
    found: dict[str, dict] = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        _reuse(s)
        s.bind(("0.0.0.0", port))
        s.settimeout(0.5)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, (ip, _) = s.recvfrom(65535)
            except socket.timeout:
                continue
            if data[:4] == MAGIC_HELLO:
                try:
                    found[ip] = json.loads(data[4:])
                except json.JSONDecodeError:
                    pass
    return found
