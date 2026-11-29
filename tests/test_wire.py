import base64
import re
from pathlib import Path

import pytest

from csiakron import wire
from csiakron.wire import Frame, WireError

ROOT = Path(__file__).resolve().parents[1]


def make_frame(**kw):
    d = dict(rx_node=1, src_kind=wire.SRC_PEER, tx_node=2, flags=wire.FLAG_FIRST_WORD_INVALID,
             src_mac=bytes([0x1a, 0xc5, 0, 0, 0, 2]), rssi=-55, noise_floor=-95, channel=6, second=0,
             rx_format=2, rate=0x10, sig_len=64, tx_seq=123456, rx_ts_us=0xFFFFFFF0, frame_no=7,
             csi=bytes(range(256)), host_ts=1700000000.5)
    d.update(kw)
    return Frame(**d)


def test_frame_roundtrip():
    f = make_frame()
    data = f.encode()
    assert len(data) == 36 + 256
    g, end = Frame.decode(data, 0, f.host_ts)
    assert end == len(data)
    assert g == f
    assert g.mac_str == "1a:c5:00:00:00:02"
    assert g.first_word_invalid


def test_batch_roundtrip_and_serial_line():
    frames = [make_frame(frame_no=i, csi=bytes([i]) * 128) for i in range(3)]
    raw = wire.encode_batch(2, 99, 5000, 4, frames)
    b = wire.decode_batch(raw)
    assert (b.node_id, b.batch_no, b.uptime_ms, b.dropped) == (2, 99, 5000, 4)
    assert [f.frame_no for f in b.frames] == [0, 1, 2]
    msg = wire.decode_serial_line(wire.encode_serial_batch(raw), host_ts=1.0)
    assert msg.kind == "batch" and len(msg.batch.frames) == 3 and msg.batch.frames[0].host_ts == 1.0
    assert wire.decode_serial_line('CSIH {"id": 3}').info == {"id": 3}
    assert wire.decode_serial_line('RES {"ok": true}').kind == "reply"
    assert wire.decode_serial_line("# booting").kind == "log"


def test_newer_header_is_skipped():
    """hdr_len lets a newer firmware append header fields without breaking old hosts."""
    f = make_frame(csi=b"\x01\x02\x03\x04")
    data = bytearray(f.encode())
    data[1] = 40  # pretend the header grew by 4 bytes
    data[36:36] = b"XXXX"
    g, end = Frame.decode(bytes(data))
    assert g.csi == b"\x01\x02\x03\x04" and end == len(data)


@pytest.mark.parametrize("bad", [b"", b"CSIB", b"XXXX" + b"\0" * 30, wire.encode_batch(1, 0, 0, 0, [make_frame()])[:-5]])
def test_bad_datagrams(bad):
    with pytest.raises(WireError):
        wire.decode_datagram(bad)


def test_bad_base64():
    with pytest.raises(WireError):
        wire.decode_serial_line("CSIB !!!notbase64")


def test_matches_firmware_header():
    """Struct sizes, magics and ports must agree with firmware/csi_node/wire.h."""
    h = (ROOT / "firmware/csi_node/wire.h").read_text()
    sizes = dict(re.findall(r"static_assert\(sizeof\((\w+)\) == (\d+)", h))
    assert int(sizes["csi_frame_hdr_t"]) == wire.FRAME_HDR.size
    assert int(sizes["csi_batch_hdr_t"]) == wire.BATCH_HDR.size
    assert int(sizes["sounding_payload_t"]) == wire.SOUNDING.size
    defines = dict(re.findall(r'#define (\w+)\s+"?(\w+)"?', h))
    assert defines["MAGIC_BATCH"].encode() == wire.MAGIC_BATCH
    assert defines["MAGIC_HELLO"].encode() == wire.MAGIC_HELLO
    assert defines["MAGIC_SUB"].encode() == wire.MAGIC_SUB
    assert defines["MAGIC_CMD"].encode() == wire.MAGIC_CMD
    assert defines["MAGIC_SOUND"].encode() == wire.MAGIC_SOUND
    assert int(defines["WIRE_HOST_PORT"]) == wire.HOST_PORT
    assert int(defines["WIRE_NODE_PORT"]) == wire.NODE_PORT
    # field order: count the members of csi_frame_hdr_t
    body = h[h.index("typedef struct __attribute__((packed)) {"):h.index("} csi_frame_hdr_t;")]
    members = re.findall(r"^\s+(u?int\d+_t)\s+(\w+)(\[\d+\])?;", body, re.M)
    assert [m[1] for m in members] == ["ver", "hdr_len", "csi_len", "rx_node", "src_kind", "tx_node", "flags",
                                        "src_mac", "rssi", "noise_floor", "channel", "second", "rx_format", "rate",
                                        "sig_len", "reserved", "tx_seq", "rx_ts_us", "frame_no"]


def test_firmware_settable_keys_match_provisioning():
    from csiakron.nodecfg import SETTABLE

    src = (ROOT / "firmware/csi_node/config.cpp").read_text()
    fw_keys = set(re.findall(r'key == "(\w+)"', src)) - {"channel"}
    assert fw_keys == set(SETTABLE)
