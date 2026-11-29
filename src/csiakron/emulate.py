"""Emulate real nodes over UDP from the simulator: announces + CSIB batches, real time.

Lets you test the network ingest path (`csi-akron live --udp`) end to end on one machine:
    csi-akron simulate --udp 127.0.0.1:5566 &
    csi-akron live --udp
"""

from __future__ import annotations

import json
import socket
import time
from collections import defaultdict

from .config import SiteConfig
from .sim import Scenario, Simulator
from .wire import MAGIC_HELLO, encode_batch


def emulate_udp(site: SiteConfig, scenario: Scenario, host: str, port: int, speed: float = 1.0,
                batch_ms: float = 40.0, log=print) -> int:
    sim = Simulator(site, scenario)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    wall0 = time.time()
    pending: dict[int, list] = defaultdict(list)
    batch_no: dict[int, int] = defaultdict(int)
    last_flush = time.time()
    last_hello = 0.0
    sent = 0

    def flush():
        nonlocal sent
        for nid, frames in pending.items():
            # keep each datagram under ~1460 bytes like the firmware does
            chunk: list = []
            size = 20
            for f in frames + [None]:
                fsz = 36 + len(f.csi) if f is not None else 0
                if f is None or size + fsz > 1460:
                    if chunk:
                        sock.sendto(encode_batch(nid, batch_no[nid], int((time.time() - wall0) * 1000), 0, chunk),
                                    (host, port))
                        batch_no[nid] += 1
                        sent += len(chunk)
                    chunk, size = [], 20
                if f is not None:
                    chunk.append(f)
                    size += fsz
        pending.clear()

    for f in sim.frames(t0=wall0, chunk_s=0.25):
        due = wall0 + (f.host_ts - wall0) / speed
        delay = due - time.time()
        if delay > 0.002:
            time.sleep(delay)
        pending[f.rx_node].append(f)
        now = time.time()
        if (now - last_flush) * 1000 >= batch_ms:
            flush()
            last_flush = now
        if now - last_hello >= 2.0:
            last_hello = now
            for h in sim.hellos():
                sock.sendto(MAGIC_HELLO + json.dumps(h).encode(), (host, port))
    flush()
    log(f"emulation done: {sent} frames sent to {host}:{port}")
    return sent
