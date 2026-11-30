"""Wire format shared with ``firmware/csi_node/wire.h``. See ``docs/PROTOCOL.md``.

Everything is little-endian. A CSIB datagram (or serial line ``CSIB <base64>``) is a
20-byte batch header followed by frames; each frame is a 36-byte header followed by
``csi_len`` bytes of int8 (imaginary, real) pairs.
"""

from __future__ import annotations

import base64
import json
import struct
from dataclasses import dataclass, field

WIRE_VERSION = 1
HOST_PORT = 5566
NODE_PORT = 5567

MAGIC_BATCH = b"CSIB"
MAGIC_HELLO = b"CSIH"
MAGIC_REPLY = b"CSIR"
MAGIC_SUB = b"CSUB"
MAGIC_CMD = b"CCMD"
MAGIC_SOUND = b"SND1"

SRC_OTHER = 0
SRC_AP = 1
SRC_PEER = 2

FLAG_FIRST_WORD_INVALID = 1 << 0
FLAG_RAW_12BIT = 1 << 1
FLAG_GROUP_ADDR = 1 << 2

# rx_ctrl.cur_bb_format values (ESP32-C5)
RX_FORMATS = {0: "11b", 1: "11g", 2: "HT", 3: "VHT", 4: "HE-SU", 5: "HE-MU", 6: "HE-ERSU", 7: "HE-TB", 11: "VHT-MU"}

#                        ver hdr_len csi_len rx src tx flags mac rssi nf ch 2nd fmt rate sig_len rsv tx_seq rx_ts frame_no
FRAME_HDR = struct.Struct("<BBHBBBB6sbbBBBBHHIII")
BATCH_HDR = struct.Struct("<4sBBHIII")
SOUNDING = struct.Struct("<4sBBHII")
assert FRAME_HDR.size == 36 and BATCH_HDR.size == 20 and SOUNDING.size == 16


class WireError(ValueError):
    """Malformed datagram or frame."""


@dataclass(slots=True)
class Frame:
    rx_node: int
    src_kind: int
    tx_node: int
    flags: int
    src_mac: bytes
    rssi: int
    noise_floor: int
    channel: int
    second: int
    rx_format: int
    rate: int
    sig_len: int
    tx_seq: int
    rx_ts_us: int
    frame_no: int
    csi: bytes
    host_ts: float = 0.0
    ver: int = WIRE_VERSION
    # Not part of the wire format. Set by clock.ClockRecovery, which replaces host_ts (the arrival
    # time as received or recorded) with the time recovered from rx_ts_us and keeps the arrival here.
    arrival_ts: float | None = field(default=None, compare=False, repr=False)
    clock_fit: bool = field(default=False, compare=False, repr=False)

    @property
    def mac_str(self) -> str:
        return ":".join(f"{b:02x}" for b in self.src_mac)

    @property
    def first_word_invalid(self) -> bool:
        return bool(self.flags & FLAG_FIRST_WORD_INVALID)

    def encode(self) -> bytes:
        hdr = FRAME_HDR.pack(
            self.ver, FRAME_HDR.size, len(self.csi), self.rx_node, self.src_kind, self.tx_node, self.flags,
            bytes(self.src_mac).ljust(6, b"\0")[:6], self.rssi, self.noise_floor, self.channel, self.second,
            self.rx_format, self.rate, self.sig_len, 0, self.tx_seq & 0xFFFFFFFF, self.rx_ts_us & 0xFFFFFFFF,
            self.frame_no & 0xFFFFFFFF,
        )
        return hdr + bytes(self.csi)

    @classmethod
    def decode(cls, buf: bytes | memoryview, offset: int = 0, host_ts: float = 0.0) -> tuple["Frame", int]:
        if len(buf) - offset < FRAME_HDR.size:
            raise WireError("truncated frame header")
        (ver, hdr_len, csi_len, rx, src, tx, flags, mac, rssi, nf, ch, second, fmt, rate, sig_len, _rsv,
         tx_seq, rx_ts, frame_no) = FRAME_HDR.unpack_from(buf, offset)
        if ver != WIRE_VERSION:
            raise WireError(f"unsupported frame version {ver}")
        if hdr_len < FRAME_HDR.size:
            raise WireError(f"bad hdr_len {hdr_len}")
        start = offset + hdr_len
        end = start + csi_len
        if end > len(buf):
            raise WireError("truncated CSI payload")
        frame = cls(rx, src, tx, flags, bytes(mac), rssi, nf, ch, second, fmt, rate, sig_len, tx_seq, rx_ts,
                    frame_no, bytes(buf[start:end]), host_ts, ver)
        return frame, end


@dataclass(slots=True)
class Batch:
    node_id: int
    batch_no: int
    uptime_ms: int
    dropped: int
    frames: list[Frame] = field(default_factory=list)


def encode_batch(node_id: int, batch_no: int, uptime_ms: int, dropped: int, frames: list[Frame]) -> bytes:
    body = b"".join(f.encode() for f in frames)
    return BATCH_HDR.pack(MAGIC_BATCH, WIRE_VERSION, node_id, len(frames), batch_no & 0xFFFFFFFF,
                          uptime_ms & 0xFFFFFFFF, dropped & 0xFFFFFFFF) + body


def decode_batch(data: bytes | memoryview, host_ts: float = 0.0) -> Batch:
    if len(data) < BATCH_HDR.size:
        raise WireError("truncated batch header")
    magic, ver, node_id, n, batch_no, uptime, dropped = BATCH_HDR.unpack_from(data, 0)
    if magic != MAGIC_BATCH:
        raise WireError(f"bad magic {magic!r}")
    if ver != WIRE_VERSION:
        raise WireError(f"unsupported batch version {ver}")
    off = BATCH_HDR.size
    frames = []
    for _ in range(n):
        f, off = Frame.decode(data, off, host_ts)
        frames.append(f)
    return Batch(node_id, batch_no, uptime, dropped, frames)


def encode_sounding(tx_node: int, seq: int, rate_hz: int, uptime_ms: int) -> bytes:
    return SOUNDING.pack(MAGIC_SOUND, tx_node, WIRE_VERSION, rate_hz, seq & 0xFFFFFFFF, uptime_ms & 0xFFFFFFFF)


@dataclass(slots=True)
class Message:
    """A decoded datagram or serial line."""

    kind: str  # "batch" | "hello" | "reply" | "log"
    batch: Batch | None = None
    info: dict | None = None
    text: str = ""


def _json(payload: bytes | str) -> dict:
    try:
        obj = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise WireError(f"bad JSON: {e}") from e
    if not isinstance(obj, dict):
        raise WireError("JSON payload is not an object")
    return obj


def decode_datagram(data: bytes, host_ts: float = 0.0) -> Message:
    magic = data[:4]
    if magic == MAGIC_BATCH:
        return Message("batch", batch=decode_batch(data, host_ts))
    if magic == MAGIC_HELLO:
        return Message("hello", info=_json(data[4:]))
    if magic == MAGIC_REPLY:
        return Message("reply", info=_json(data[4:]))
    raise WireError(f"unknown datagram magic {magic!r}")


def decode_serial_line(line: str, host_ts: float = 0.0) -> Message:
    """Parse one line of node serial output.

    ``CSIB <base64>`` data, ``CSIH {json}`` status, ``RES {json}`` command reply;
    anything else (``# log`` lines, boot noise) comes back as kind ``log``.
    """
    line = line.strip()
    if line.startswith("CSIB "):
        try:
            raw = base64.b64decode(line[5:], validate=True)
        except (ValueError, base64.binascii.Error) as e:
            raise WireError(f"bad base64: {e}") from e
        return Message("batch", batch=decode_batch(raw, host_ts))
    if line.startswith("CSIH "):
        return Message("hello", info=_json(line[5:]))
    if line.startswith("RES "):
        return Message("reply", info=_json(line[4:]))
    return Message("log", text=line)


def encode_serial_batch(batch_bytes: bytes) -> str:
    return "CSIB " + base64.b64encode(batch_bytes).decode("ascii")
