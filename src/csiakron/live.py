"""Live pipeline: sources -> (recorder) -> clock recovery -> detector -> dashboard state.

One worker thread owns the detector. Sources push into a queue; the dashboard reads
snapshots (published at 10 Hz into a ring buffer) and calls the control methods.

The recorder stores frames as they arrived; clock recovery then runs exactly as it does when a
recorded session is read (``Session.iter_frames``), so live and offline see the same frame times.
"""

from __future__ import annotations

import math
import queue
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

from . import __version__
from .clock import CLOCK_MODES, ClockRecovery
from .config import SiteConfig
from .detect import Detector
from .protocols import ProtocolRunner
from .store import SessionWriter
from .wire import Frame

LABELS = ("empty", "person", "animal", "person+animal", "other")


def _r(x, nd=2):
    return None if x is None or (isinstance(x, float) and not math.isfinite(x)) else round(float(x), nd)


class Pipeline:
    def __init__(self, site: SiteConfig, classifier=None, record_root: str | Path = "sessions",
                 links: str | None = None):
        self.site = site
        if site.detection.clock not in CLOCK_MODES:
            raise ValueError(f"detection.clock must be one of {CLOCK_MODES}")
        self.clock = ClockRecovery(on_reset=self._clock_reset) if site.detection.clock == "fit" else None
        self.detector = Detector(site, classifier=classifier, links=links)
        self.record_root = Path(record_root)
        self.recorder: SessionWriter | None = None
        self.q: queue.Queue = queue.Queue(maxsize=200_000)
        self.lock = threading.RLock()
        self.sources: list = []
        self.nodes: dict[int, dict] = {}
        self.events: deque = deque(maxlen=500)          # finished detections (dicts)
        self.label_log: deque = deque(maxlen=500)
        self.labels_active: dict[str, dict] = {}
        self.logs: deque = deque(maxlen=200)
        self.protocol = ProtocolRunner(self._protocol_label, self.add_marker)
        self.n_frames = 0
        self.n_dropped = 0
        self.started = time.time()
        self._ring: deque = deque(maxlen=300)
        self._seq = 0
        self._cond = threading.Condition()
        self._pending_ticks: list = []
        self._pending_events: list = []
        self._pending_labels: list = []
        self._snap_n = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="pipeline")
        self.session_tags: dict = {}

    # -- lifecycle -----------------------------------------------------------
    def emit(self, kind: str, payload) -> None:
        try:
            self.q.put_nowait((kind, payload))
        except queue.Full:
            self.n_dropped += 1

    def add_source(self, src) -> None:
        self.sources.append(src)
        src.start()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for s in self.sources:
            s.stop()
        self._thread.join(timeout=2)
        self.stop_recording()

    def _run(self) -> None:
        last_snap = 0.0
        while not self._stop.is_set():
            try:
                kind, payload = self.q.get(timeout=0.05)
                self._handle(kind, payload)
                for _ in range(5000):  # drain bursts without blocking
                    try:
                        kind, payload = self.q.get_nowait()
                    except queue.Empty:
                        break
                    self._handle(kind, payload)
            except queue.Empty:
                pass
            now = time.monotonic()
            if now - last_snap >= 0.1:
                last_snap = now
                with self.lock:
                    self.protocol.tick(time.time())
                    self._publish()

    # -- input ---------------------------------------------------------------
    def _handle(self, kind: str, payload) -> None:
        with self.lock:
            if kind == "frame":
                self._frame(payload)
            elif kind == "hello":
                nid = payload.get("id")
                if nid is not None:
                    self.nodes[int(nid)] = payload
            elif kind == "event":
                self._external_event(payload)
            elif kind in ("log", "reply"):
                self.logs.append({"t": time.time(), "kind": kind, "msg": payload})

    def _frame(self, f: Frame) -> None:
        self.n_frames += 1
        if self.recorder is not None:
            self.recorder.write_frame(f)  # arrival time: store raw
        if self.clock is not None:
            self.clock.push(f)
        for tk in self.detector.push(f):
            self._pending_ticks.append([_r(tk.t, 2), _r(tk.fused), bool(tk.active),
                                        {k: _r(v, 1) for k, v in tk.link_z.items()}])
            if tk.started is not None:
                self.logs.append({"t": tk.t, "kind": "detect", "msg": f"event {tk.started.id} started"})
            if tk.ended is not None:
                d = tk.ended.to_dict()
                self.events.append(d)
                self._pending_events.append(d)
                if self.recorder is not None:
                    self.recorder.write_detection(d)

    def _clock_reset(self, node: int, arrival: float) -> None:
        self.add_marker(f"node {node}: clock restarted (reboot?), clock fit reset")

    def _external_event(self, ev: dict) -> None:
        """Label/marker events from replay or simulation (ground truth)."""
        if ev.get("kind") == "label":
            self._apply_label(ev)
        if self.recorder is not None:
            self.recorder.write_event(ev)

    def _apply_label(self, ev: dict) -> None:
        key = f"{ev['label']}|{ev.get('actor', '')}"
        if ev.get("state") == "start":
            self.labels_active[key] = ev
        else:
            self.labels_active.pop(key, None)
        self.label_log.append(ev)
        self._pending_labels.append(ev)

    # -- controls (called from the HTTP server) ------------------------------
    def add_label(self, label: str, state: str, note: str = "", source: str = "dashboard",
                  actor: str = "", t: float | None = None) -> dict:
        if label not in LABELS:
            raise ValueError(f"label must be one of {LABELS}")
        if state not in ("start", "stop"):
            raise ValueError("state must be start or stop")
        ev = {"t": time.time() if t is None else t, "kind": "label", "label": label, "state": state,
              "note": note, "source": source}
        if actor:
            ev["actor"] = actor
        with self.lock:
            self._apply_label(ev)
            if self.recorder is not None:
                self.recorder.write_event(ev)
        return ev

    def _protocol_label(self, label, state, note="", source="protocol", actor="protocol"):
        if label in LABELS:
            self.add_label(label, state, note, source, actor)

    def add_marker(self, note: str) -> dict:
        ev = {"t": time.time(), "kind": "marker", "note": note}
        with self.lock:
            self.label_log.append(ev)
            self._pending_labels.append(ev)
            if self.recorder is not None:
                self.recorder.write_event(ev)
        return ev

    def recalibrate(self) -> None:
        with self.lock:
            self.detector.recalibrate()
            self.add_marker("baseline recalibration")

    def start_recording(self, name: str, tags: dict | None = None, notes: str = "") -> str:
        with self.lock:
            if self.recorder is not None:
                self.stop_recording()
            meta = {
                "tags": tags or {}, "notes": notes, "site": self.site.to_dict(),
                "config_path": self.site.source_path, "links_spec": self.detector.link_spec,
                "nodes": {str(k): v for k, v in self.nodes.items()},
                "sources": [s.describe() for s in self.sources], "csi_akron": __version__,
            }
            self.recorder = SessionWriter(self.record_root, name, meta)
            for ev in self.labels_active.values():  # carry open labels into the new session
                self.recorder.write_event(dict(ev, t=time.time(), note=ev.get("note", "") + " (carried over)"))
            self.add_marker(f"recording started: {name}")
            return str(self.recorder.dir)

    def stop_recording(self) -> str | None:
        with self.lock:
            if self.recorder is None:
                return None
            for ev in list(self.labels_active.values()):
                self.recorder.write_event(dict(ev, t=time.time(), state="stop"))
            self.recorder.update_meta(nodes={str(k): v for k, v in self.nodes.items()},
                                      sources=[s.describe() for s in self.sources])
            path = str(self.recorder.dir)
            self.recorder.close()
            self.recorder = None
            return path

    def send_node_command(self, node_id: int, line: str) -> dict:
        info = self.nodes.get(node_id)
        if not info:
            raise KeyError(f"node {node_id} not seen")
        for s in self.sources:
            if s.label == "udp" and info.get("via") == "udp":
                return s.send_command(info["ip"], line)
            if s.label == "serial" and info.get("via") == f"serial:{s.port}":
                s.send_line(line)
                return {"ok": True, "sent": line, "note": "reply arrives in the log"}
        raise RuntimeError("node is not reachable through a UDP or serial source")

    # -- snapshots -----------------------------------------------------------
    def _publish(self) -> None:
        det = self.detector
        self._snap_n += 1
        links = []
        zs = {}
        for d in det.link_summary():
            ls = det.links.get(_key(d["key"]))
            wf = ls.take_waterfall() if ls is not None else None
            if wf is not None:
                d["wf"] = [round(float(v), 3) for v in wf]
            links.append(d)
            if d["considered"] and d["calibrated"] and d["age_s"] <= self.site.detection.stale_s:
                zs[ls.key] = ls.z
        snap = {
            "t": _r(det.t_last, 3), "wall": time.time(), "fused": _r(det.fused), "active": det.active,
            "links": links, "ticks": self._pending_ticks, "new_events": self._pending_events,
            "new_labels": self._pending_labels,
            "current": det.current.to_dict() if det.current is not None else None,
            "labels_active": list(self.labels_active.values()),
            "recording": None if self.recorder is None else {"dir": str(self.recorder.dir),
                                                             "frames": self.recorder.n_frames},
            "protocol": self.protocol.status(),
            "frames": self.n_frames, "dropped": self.n_dropped,
        }
        if self._snap_n % 5 == 0:  # heat map at 2 Hz, 0.5 m cells, 0-100
            img = det.rti.image(zs, z0=self.site.detection.z_off)
            snap["rti"] = {"cells": np.round(img[::2, ::2] * 20).clip(0, 100).astype(int).tolist(),
                           "x0": float(det.rti.xs[0]), "y0": float(det.rti.ys[0]), "res": det.rti.res * 2,
                           "peak": det.rti.peak(img)}
        self._pending_ticks = []
        self._pending_events = []
        self._pending_labels = []
        with self._cond:
            self._seq += 1
            snap["seq"] = self._seq
            self._ring.append(snap)
            self._cond.notify_all()

    def wait_snapshots(self, after: int, timeout: float = 1.0) -> list[dict]:
        with self._cond:
            if self._seq <= after:
                self._cond.wait(timeout)
            return [s for s in self._ring if s["seq"] > after]

    def state(self) -> dict:
        with self.lock:
            det = self.detector
            hist = list(det.history)[-1500:]
            return {
                "version": __version__, "site": self.site.to_dict(), "config_path": self.site.source_path,
                "links_spec": det.link_spec, "labels": LABELS,
                "nodes": {str(k): v for k, v in self.nodes.items()},
                "links": det.link_summary(), "events": list(self.events)[-100:],
                "label_log": list(self.label_log)[-100:], "labels_active": list(self.labels_active.values()),
                "history": [[_r(t, 2), _r(f), {k: _r(v, 1) for k, v in z.items()}] for t, f, z in hist],
                "recording": None if self.recorder is None else {"dir": str(self.recorder.dir),
                                                                 "frames": self.recorder.n_frames},
                "protocol": self.protocol.status(), "sources": [s.describe() for s in self.sources],
                "logs": list(self.logs)[-50:], "frames": self.n_frames, "dropped": self.n_dropped,
                "t": det.t_last, "seq": self._seq,
                "rti_extent": det.rti.extent,
                "clock": None if self.clock is None else {
                    str(n): {k: _r(v, 3) if isinstance(v, float) else v for k, v in s.items()}
                    for n, s in self.clock.summary().items()},
            }


def _key(name: str):
    from .links import LinkKey

    return LinkKey.parse(name)
