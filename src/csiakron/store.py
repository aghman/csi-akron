"""Session recording and loading.

A session is a directory::

    meta.json         experiment metadata (site config snapshot, node info, tags, notes)
    frames.bin        "CSR1" header, then records: <f8 arrival_ts> <u2 len> <frame bytes>
    events.jsonl      ground-truth labels, markers, protocol steps (one JSON object per line)
    detections.jsonl  detector events written live (re-creatable with `csi-akron analyze`)

frames.bin is append-only and flushed every second, so a crash loses at most ~1 s. It stores the
time each frame reached the host; clock recovery (clock.py) runs when the session is read.
"""

from __future__ import annotations

import json
import re
import struct
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import numpy as np

from .clock import CLOCK_MODES, recover
from .layout import extract
from .links import LinkKey
from .wire import Frame, WireError

FILE_MAGIC = b"CSR1"
REC_HDR = struct.Struct("<dH")


def _slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip("-")
    return s or "session"


class SessionWriter:
    def __init__(self, root: str | Path, name: str, meta: dict | None = None, *, exact_dir: bool = False):
        root = Path(root)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.dir = root if exact_dir else root / f"{stamp}_{_slug(name)}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.name = name
        self._lock = threading.Lock()
        self._frames = (self.dir / "frames.bin").open("ab")
        if self._frames.tell() == 0:
            self._frames.write(FILE_MAGIC)
        self._events = (self.dir / "events.jsonl").open("a", encoding="utf-8")
        self._dets = (self.dir / "detections.jsonl").open("a", encoding="utf-8")
        self._last_flush = time.monotonic()
        self.n_frames = 0
        self.t_first: float | None = None
        self.t_last: float | None = None
        self.meta = {"name": name, "created": time.time(), "format": 1, **(meta or {})}
        self._write_meta()

    def _write_meta(self) -> None:
        tmp = self.dir / "meta.json.tmp"
        tmp.write_text(json.dumps(self.meta, indent=2, default=str))
        tmp.replace(self.dir / "meta.json")

    def write_frame(self, f: Frame) -> None:
        """Record a frame with the time it arrived (store raw: clock recovery runs on read)."""
        data = f.encode()
        ts = f.arrival_ts if f.arrival_ts is not None else f.host_ts
        with self._lock:
            self._frames.write(REC_HDR.pack(ts, len(data)))
            self._frames.write(data)
            self.n_frames += 1
            if self.t_first is None:
                self.t_first = ts
            self.t_last = ts
            now = time.monotonic()
            if now - self._last_flush > 1.0:
                self._flush_locked()
                self._last_flush = now

    def write_event(self, ev: dict) -> None:
        with self._lock:
            self._events.write(json.dumps(ev, default=str) + "\n")
            self._events.flush()

    def write_detection(self, det: dict) -> None:
        with self._lock:
            self._dets.write(json.dumps(det, default=str) + "\n")
            self._dets.flush()

    def update_meta(self, **kv) -> None:
        with self._lock:
            self.meta.update(kv)
            self._write_meta()

    def _flush_locked(self) -> None:
        self._frames.flush()
        self._events.flush()
        self._dets.flush()

    def close(self) -> None:
        with self._lock:
            self.meta.update(closed=time.time(), n_frames=self.n_frames, t_first=self.t_first, t_last=self.t_last)
            self._write_meta()
            for fh in (self._frames, self._events, self._dets):
                fh.close()


@dataclass
class Label:
    t0: float
    t1: float
    label: str
    note: str = ""

    @property
    def duration(self) -> float:
        return self.t1 - self.t0


@dataclass
class LinkData:
    """All frames of one link, decoded. ``amp`` is |H| for the chosen LTF."""

    key: LinkKey
    t: np.ndarray                 # host timestamps (s)
    csi: np.ndarray               # complex64 (N, K)
    sc: np.ndarray                # subcarrier indices (K,)
    rssi: np.ndarray
    noise: np.ndarray
    tx_seq: np.ndarray
    ltf: str
    skipped: int = 0              # frames whose layout didn't match the link's

    @property
    def amp(self) -> np.ndarray:
        return np.abs(self.csi)

    @property
    def rate_hz(self) -> float:
        if len(self.t) < 2:
            return 0.0
        return (len(self.t) - 1) / max(self.t[-1] - self.t[0], 1e-9)


@dataclass
class Session:
    dir: Path
    meta: dict = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    detections: list[dict] = field(default_factory=list)

    @classmethod
    def open(cls, path: str | Path) -> "Session":
        d = Path(path)
        if not (d / "frames.bin").exists():
            raise FileNotFoundError(f"{d} is not a session directory (no frames.bin)")
        meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
        return cls(d, meta, _read_jsonl(d / "events.jsonl"), _read_jsonl(d / "detections.jsonl"))

    @property
    def name(self) -> str:
        return self.meta.get("name", self.dir.name)

    def iter_frames(self, clock: str = "fit") -> Iterator[Frame]:
        """Frames in recorded (arrival) order.

        ``clock="fit"`` puts each frame on the host clock recovered from its node's µs counter
        (``clock.py``; the arrival time stays in ``frame.arrival_ts``). ``clock="arrival"`` gives the
        times as recorded.
        """
        if clock not in CLOCK_MODES:
            raise ValueError(f"clock must be one of {CLOCK_MODES}, not {clock!r}")
        frames = self._iter_recorded()
        return recover(frames) if clock == "fit" else frames

    def _iter_recorded(self) -> Iterator[Frame]:
        with (self.dir / "frames.bin").open("rb") as fh:
            if fh.read(4) != FILE_MAGIC:
                raise WireError("frames.bin: bad magic")
            while True:
                hdr = fh.read(REC_HDR.size)
                if len(hdr) < REC_HDR.size:
                    return
                ts, n = REC_HDR.unpack(hdr)
                data = fh.read(n)
                if len(data) < n:
                    return  # truncated tail from a crash
                try:
                    f, _ = Frame.decode(data, 0, ts)
                except WireError:
                    continue
                yield f

    def time_range(self) -> tuple[float, float]:
        t0 = self.meta.get("t_first")
        t1 = self.meta.get("t_last")
        if t0 is None or t1 is None:
            ts = [f.host_ts for f in self._iter_recorded()]
            if not ts:
                return (0.0, 0.0)
            t0, t1 = min(ts), max(ts)
        return float(t0), float(t1)

    def load_links(self, ltf: str = "lltf", clock: str = "fit") -> dict[LinkKey, LinkData]:
        acc: dict[LinkKey, dict] = defaultdict(lambda: {"t": [], "csi": [], "rssi": [], "nf": [], "seq": [],
                                                        "sc": None, "ltf": None, "skipped": 0})
        for f in self.iter_frames(clock):
            seg = extract(f, ltf)
            if seg is None:
                continue
            a = acc[LinkKey.from_frame(f)]
            if a["sc"] is None:
                a["sc"], a["ltf"] = seg.index, seg.name
            elif len(seg.index) != len(a["sc"]) or not np.array_equal(seg.index, a["sc"]):
                a["skipped"] += 1
                continue
            a["t"].append(f.host_ts)
            a["csi"].append(seg.values)
            a["rssi"].append(f.rssi)
            a["nf"].append(f.noise_floor)
            a["seq"].append(f.tx_seq)
        out = {}
        for k, a in sorted(acc.items()):
            order = np.argsort(np.asarray(a["t"]), kind="stable")
            out[k] = LinkData(
                key=k, t=np.asarray(a["t"])[order], csi=np.asarray(a["csi"], dtype=np.complex64)[order],
                sc=a["sc"], rssi=np.asarray(a["rssi"], dtype=np.float32)[order],
                noise=np.asarray(a["nf"], dtype=np.float32)[order], tx_seq=np.asarray(a["seq"])[order],
                ltf=a["ltf"], skipped=a["skipped"],
            )
        return out

    def labels(self) -> list[Label]:
        return labels_from_events(self.events, end_time=self.time_range()[1])


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def labels_from_events(events: list[dict], end_time: float | None = None) -> list[Label]:
    """Build label intervals from events.

    Two forms are accepted:
      {"kind": "label", "label": "person", "state": "start"|"stop", "t": ..., "note": ...}
      {"kind": "interval", "label": "dog", "t0": ..., "t1": ..., "note": ...}   (e.g. from video review)
    An unclosed "start" runs to ``end_time``.
    Start/stop pairs match on ``(label, actor)``; ``actor`` is optional and lets two
    overlapping intervals share a label (e.g. two people).
    """
    open_: dict[tuple, tuple[float, str]] = {}
    out: list[Label] = []
    for ev in sorted(events, key=lambda e: e.get("t", e.get("t0", 0.0))):
        kind = ev.get("kind")
        if kind == "interval":
            out.append(Label(float(ev["t0"]), float(ev["t1"]), ev["label"], ev.get("note", "")))
        elif kind == "label":
            lab, state, t = ev.get("label"), ev.get("state"), float(ev.get("t", 0.0))
            key = (lab, ev.get("actor", ""))
            if state == "start":
                if key in open_:  # restart: close the previous interval first
                    t0, note = open_.pop(key)
                    out.append(Label(t0, t, lab, note))
                open_[key] = (t, ev.get("note", ""))
            elif state == "stop" and key in open_:
                t0, note = open_.pop(key)
                out.append(Label(t0, t, lab, note))
    if end_time is not None:
        for (lab, _), (t0, note) in open_.items():
            out.append(Label(t0, max(end_time, t0), lab, note))
    return sorted(out, key=lambda lb: lb.t0)


def find_sessions(root: str | Path) -> list[Path]:
    root = Path(root)
    if (root / "frames.bin").exists():
        return [root]
    return sorted(p.parent for p in root.glob("*/frames.bin"))
