"""Frame sources. Each runs in its own thread and calls ``emit(kind, payload)``.

kinds: "frame" (wire.Frame), "hello" (node status dict), "event" (label/marker dict),
"log" (str), "reply" (command reply dict).

* UdpSource    - nodes on the LAN: listens for announces, subscribes to each node, receives CSIB
* SerialSource - one node over USB (CSIB base64 lines)
* ReplaySource - a recorded session, at real time or faster
* SimSource    - the simulator, paced in real time (or faster)
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Callable

from .wire import (HOST_PORT, MAGIC_CMD, MAGIC_SUB, NODE_PORT, WireError, decode_datagram, decode_serial_line)

Emit = Callable[[str, object], None]


class Source(threading.Thread):
    label = "source"

    def __init__(self, emit: Emit):
        super().__init__(daemon=True, name=self.label)
        self.emit = emit
        self._stop_evt = threading.Event()
        self.n_frames = 0
        self.n_bad = 0
        self.error: str | None = None

    def stop(self) -> None:
        self._stop_evt.set()

    @property
    def stopped(self) -> bool:
        return self._stop_evt.is_set()

    def describe(self) -> dict:
        return {"type": self.label, "frames": self.n_frames, "bad": self.n_bad, "error": self.error,
                "alive": self.is_alive()}


def _reuse(sock: socket.socket) -> None:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass


class UdpSource(Source):
    label = "udp"

    def __init__(self, emit: Emit, bind: str = "0.0.0.0", port: int = HOST_PORT, subscribe: bool = True,
                 sub_ttl: int = 15, resub_s: float = 5.0):
        super().__init__(emit)
        self.bind, self.port = bind, port
        self.subscribe, self.sub_ttl, self.resub_s = subscribe, sub_ttl, resub_s
        self.sock: socket.socket | None = None
        self.nodes: dict[str, dict] = {}       # ip -> last hello
        self._last_sub: dict[str, float] = {}
        self._batch_no: dict[int, int] = {}
        self.uplink_lost: dict[int, int] = {}  # node id -> missing CSIB datagrams
        self._replies: dict[str, dict] = {}
        self._reply_evt = threading.Condition()

    def run(self) -> None:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _reuse(s)
            s.bind((self.bind, self.port))
            s.settimeout(0.5)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
            self.sock = s
        except OSError as e:
            self.error = f"cannot bind UDP {self.bind}:{self.port}: {e}"
            self.emit("log", self.error)
            return
        while not self.stopped:
            try:
                data, (ip, _port) = s.recvfrom(65535)
            except socket.timeout:
                self._resubscribe_all()
                continue
            except OSError:
                break
            now = time.time()
            try:
                msg = decode_datagram(data, now)
            except WireError:
                self.n_bad += 1
                continue
            if msg.kind == "batch":
                b = msg.batch
                last = self._batch_no.get(b.node_id)
                if last is not None and 0 < b.batch_no - last < 100000:
                    self.uplink_lost[b.node_id] = self.uplink_lost.get(b.node_id, 0) + b.batch_no - last - 1
                self._batch_no[b.node_id] = b.batch_no
                for f in b.frames:
                    self.n_frames += 1
                    self.emit("frame", f)
            elif msg.kind == "hello":
                info = dict(msg.info, ip=ip, via="udp", seen=now)
                self.nodes[ip] = info
                self.emit("hello", info)
                self._maybe_subscribe(ip)
            elif msg.kind == "reply":
                with self._reply_evt:
                    self._replies[ip] = msg.info
                    self._reply_evt.notify_all()
                self.emit("reply", dict(msg.info, ip=ip))
        s.close()

    def _maybe_subscribe(self, ip: str) -> None:
        if not self.subscribe or self.sock is None:
            return
        now = time.time()
        if now - self._last_sub.get(ip, 0.0) < self.resub_s:
            return
        self._last_sub[ip] = now
        body = json.dumps({"port": self.port, "ttl": self.sub_ttl}).encode()
        try:
            self.sock.sendto(MAGIC_SUB + body, (ip, NODE_PORT))
        except OSError as e:
            self.emit("log", f"subscribe {ip} failed: {e}")

    def _resubscribe_all(self) -> None:
        for ip, info in list(self.nodes.items()):
            if time.time() - info.get("seen", 0) < 30:
                self._maybe_subscribe(ip)

    def send_command(self, ip: str, line: str, timeout: float = 2.0) -> dict:
        if self.sock is None:
            raise RuntimeError("UDP source not running")
        with self._reply_evt:
            self._replies.pop(ip, None)
        self.sock.sendto(MAGIC_CMD + line.encode(), (ip, NODE_PORT))
        deadline = time.time() + timeout
        with self._reply_evt:
            while ip not in self._replies:
                left = deadline - time.time()
                if left <= 0:
                    raise TimeoutError(f"no reply from {ip}")
                self._reply_evt.wait(left)
            return self._replies.pop(ip)

    def describe(self) -> dict:
        d = super().describe()
        d.update(bind=f"{self.bind}:{self.port}", nodes=sorted(self.nodes), uplink_lost=self.uplink_lost)
        return d


class SerialSource(Source):
    label = "serial"

    def __init__(self, emit: Emit, port: str, baud: int = 921600):
        super().__init__(emit)
        self.port, self.baud = port, baud
        self._ser = None
        self._wlock = threading.Lock()

    def run(self) -> None:
        import serial  # pyserial

        backoff = 0.5
        while not self.stopped:
            try:
                with serial.Serial(self.port, self.baud, timeout=0.5) as ser:
                    self._ser = ser
                    self.error = None
                    backoff = 0.5
                    buf = b""
                    while not self.stopped:
                        chunk = ser.read(ser.in_waiting or 1)
                        if not chunk:
                            continue
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            self._line(line.decode("ascii", "replace"))
            except Exception as e:  # serial.SerialException, OSError on unplug
                self._ser = None
                self.error = str(e)
                self.emit("log", f"serial {self.port}: {e}")
                time.sleep(backoff)
                backoff = min(backoff * 2, 5.0)

    def _line(self, line: str) -> None:
        now = time.time()
        try:
            msg = decode_serial_line(line, now)
        except WireError:
            self.n_bad += 1
            return
        if msg.kind == "batch":
            for f in msg.batch.frames:
                self.n_frames += 1
                self.emit("frame", f)
        elif msg.kind == "hello":
            self.emit("hello", dict(msg.info, via=f"serial:{self.port}", seen=now))
        elif msg.kind == "reply":
            self.emit("reply", dict(msg.info, via=f"serial:{self.port}"))
        elif msg.text:
            self.emit("log", f"[{self.port}] {msg.text}")

    def send_line(self, line: str) -> None:
        with self._wlock:
            if self._ser is None:
                raise RuntimeError(f"{self.port} not open")
            self._ser.write((line.strip() + "\n").encode())

    def describe(self) -> dict:
        d = super().describe()
        d.update(port=self.port)
        return d


class ReplaySource(Source):
    label = "replay"

    def __init__(self, emit: Emit, session_dir: str | Path, speed: float = 1.0, restamp: bool = True,
                 loop: bool = False):
        super().__init__(emit)
        self.session_dir = Path(session_dir)
        self.speed, self.restamp, self.loop = speed, restamp, loop
        self.done = False

    def run(self) -> None:
        from .store import Session

        while not self.stopped:
            s = Session.open(self.session_dir)
            events = sorted((e for e in s.events if "t" in e), key=lambda e: e["t"])
            ei = 0
            wall0 = time.time()
            data0 = None
            offset = 0.0
            for f in s.iter_frames(clock="arrival"):  # as recorded; the pipeline recovers the clock
                if self.stopped:
                    return
                if data0 is None:
                    data0 = f.host_ts
                    offset = (wall0 - data0) if self.restamp else 0.0
                while ei < len(events) and events[ei]["t"] <= f.host_ts:
                    ev = dict(events[ei], t=events[ei]["t"] + offset, replayed=True)
                    self.emit("event", ev)
                    ei += 1
                if self.speed > 0:
                    due = wall0 + (f.host_ts - data0) / self.speed
                    delay = due - time.time()
                    if delay > 0.002:
                        time.sleep(delay)
                f.host_ts += offset
                self.n_frames += 1
                self.emit("frame", f)
            if not self.loop:
                break
        self.done = True
        self.emit("log", f"replay of {self.session_dir.name} finished")

    def describe(self) -> dict:
        d = super().describe()
        d.update(session=str(self.session_dir), speed=self.speed, done=self.done)
        return d


class SimSource(Source):
    label = "sim"

    def __init__(self, emit: Emit, site, scenario, speed: float = 1.0, loop: bool = True):
        super().__init__(emit)
        self.site, self.scenario, self.speed, self.loop = site, scenario, speed, loop
        self.done = False

    def run(self) -> None:
        from dataclasses import replace

        from .sim import Simulator

        run_i = 0
        while not self.stopped:
            sc = replace(self.scenario, seed=self.scenario.seed + run_i)
            sim = Simulator(self.site, sc)
            wall0 = time.time()
            for h in sim.hellos():
                self.emit("hello", dict(h, via="sim", seen=wall0))
            events = sim.label_events(t0=wall0)
            ei = 0
            last_hello = wall0
            for f in sim.frames(t0=wall0, chunk_s=0.25):
                if self.stopped:
                    return
                if self.speed > 0:
                    due = wall0 + (f.host_ts - wall0) / self.speed
                    delay = due - time.time()
                    if delay > 0.002:
                        time.sleep(delay)
                while ei < len(events) and events[ei]["t"] <= f.host_ts:
                    self.emit("event", events[ei])
                    ei += 1
                self.n_frames += 1
                self.emit("frame", f)
                if time.time() - last_hello > 2.0:
                    last_hello = time.time()
                    for h in sim.hellos():
                        self.emit("hello", dict(h, via="sim", seen=last_hello))
            run_i += 1
            if not self.loop:
                break
            self.emit("log", f"simulation '{sc.name}' finished; restarting with seed {sc.seed + 1}")
        self.done = True

    def describe(self) -> dict:
        d = super().describe()
        d.update(scenario=self.scenario.name, speed=self.speed, done=self.done)
        return d
