"""Per-node clock recovery: put every frame on the host clock using the node's own µs counter.

As received, a frame's ``host_ts`` is the arrival time of its UDP datagram (or serial line). All
frames of a batch share it, and uplink delay and jitter (tens of ms) shift it, so samples land in
the wrong 20 ms bin. The receiver also stamps every frame with ``rx_ts_us``, its µs counter at
reception. That is exact, but in node time: 32 bits wide (it wraps every 71.6 min), restarted by a
reboot, and running fast or slow against the host clock by tens of ppm.

Model, per receiving node and per clock epoch (an epoch ends when the node's counter restarts)::

    host = h0 + x + offset + drift * x        x = node seconds since the epoch's first frame
                                              h0 = arrival time of that first frame

Arrival delay is never negative, so the lower envelope of ``d = (arrival - h0) - x`` gives the
offset. The fitter keeps the minimum ``d`` of each 2 s bucket of node time over a sliding 120 s
window and fits a line to those minima with least squares. Minima well above the line (buckets in
which the uplink stalled throughout) are dropped and the line refit. The slope is the drift; it is
fitted once the window spans 30 s, and only the offset before that.

The recovered time therefore still includes the uplink's smallest delay (the lower envelope). No
host-side method can tell a constant latency from a clock offset; it is the same for every frame of
a node and a few ms at most, which does not matter at a 20 ms bin.

Until an epoch has 10 s of node time, its frames are flagged ``clock_fit = False`` and mapped with
the running minimum of ``d`` (offset only). That is never later than the arrival time and closes in
on the fitted value within a few batches.

Every mapped time is clamped to at most the frame's arrival (it cannot arrive before it was
received) and, for in-order frames, to at least the node's previous mapped time, so time is
monotonic per node.

Unwrapping and resets. The step in node time between consecutive frames is taken modulo 2^32, with
as many whole wraps added as the step in arrival time calls for. The epoch is reset (a "clock reset",
almost always a reboot) when ``frame_no`` falls back, or when the node step and the arrival step
disagree by more than a few seconds (a restarted counter lands at a value unrelated to the old one).
A small backward step (under 1 s) that arrives within 1 s of the newer frame is out of order (a
reordered datagram): it is mapped but not used for fitting, and does not move the node's state.

The state depends only on the sequence of ``(rx_node, rx_ts_us, frame_no, arrival)`` in input order,
so running it live (``live.Pipeline``) and offline (``Session.iter_frames``) over the same recorded
frames gives the same times. Recording is unchanged: ``frames.bin`` keeps arrival times ("store raw,
derive the rest"), and recovery runs when reading.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

import numpy as np

from .wire import SRC_PEER, Frame

CLOCK_MODES = ("fit", "arrival")
WRAP_US = 1 << 32
_HALF_WRAP = 1 << 31
_HIST_RES_S = 1e-4      # delay histogram: 0.1 ms bins
_HIST_BINS = 20000      # up to 2 s; longer delays land in the last bin


@dataclass(frozen=True)
class ClockParams:
    bucket_s: float = 2.0         # lower-envelope bucket, in node time
    window_s: float = 120.0       # sliding fit window
    min_fit_s: float = 10.0       # node time into an epoch before frames count as fitted
    slope_min_s: float = 30.0     # window span needed before drift is fitted
    max_drift_ppm: float = 500.0  # fitted drift is clamped to this
    outlier_s: float = 0.002      # bucket minima more than max(this, 3 MAD) above the line are dropped
    reset_tol_s: float = 3.0      # node step and arrival step disagreeing by more than this: reset
    reorder_s: float = 1.0        # backward step shorter than this, arriving within it: reordered
    frame_no_back: int = 256      # frame_no falling back by more than this: reset


def _signed32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - WRAP_US if v >= _HALF_WRAP else v


class NodeClock:
    """Clock state of one receiving node. ``map`` takes frames in arrival order."""

    def __init__(self, node: int, params: ClockParams | None = None):
        self.node = node
        self.p = params or ClockParams()
        self.n = 0
        self.n_unfitted = 0
        self.epochs = 0
        self.resets = 0
        self.wraps = 0
        self.reordered = 0
        self.fit_resid_s = math.nan
        self._last_out = -math.inf
        self._hist = [0] * _HIST_BINS
        self._last_raw = 0
        self._last_fn = 0
        self._last_arrival = 0.0
        self._started = False

    # -- epochs ----------------------------------------------------------------
    def _start(self, raw: int, frame_no: int, arrival: float) -> None:
        self.epochs += 1
        self._u = self._u0 = raw            # unwrapped µs; the epoch starts at the raw value
        self._h0 = arrival
        self._last_raw, self._last_fn, self._last_arrival = raw, frame_no, arrival
        self._buckets: deque[tuple[int, float, float]] = deque()   # (index, x at min, d min)
        self._bj: int | None = None
        self._bx = self._bd = 0.0
        self._dmin = math.inf
        self._fit: tuple[float, float, float] | None = None        # (c0, c1, xm)
        self._started = True

    def _unwrap(self, raw: int, frame_no: int, arrival: float) -> tuple[int, bool]:
        """Returns (unwrapped µs, in_order). May start a new epoch."""
        p = self.p
        if not self._started:
            self._start(raw, frame_no, arrival)
            return self._u, True
        fwd = (raw - self._last_raw) & 0xFFFFFFFF
        da = arrival - self._last_arrival
        dfn = _signed32(frame_no - self._last_fn)
        if dfn < -p.frame_no_back:
            self._reset(raw, frame_no, arrival)
            return self._u, True
        back = WRAP_US - fwd
        if fwd >= _HALF_WRAP and back <= p.reorder_s * 1e6 and da <= p.reorder_s:
            # Out of order. Not a reboot: a restarted node takes seconds before it sends again.
            self.reordered += 1
            return self._u - back, False
        k = max(0, round((da * 1e6 - fwd) / WRAP_US))
        step = fwd + k * WRAP_US
        if abs(step * 1e-6 - da) > p.reset_tol_s:
            self._reset(raw, frame_no, arrival)
            return self._u, True
        u = self._u + step
        self.wraps += (u >> 32) - (self._u >> 32)
        self._u = u
        self._last_raw, self._last_fn, self._last_arrival = raw, frame_no, arrival
        return u, True

    def _reset(self, raw: int, frame_no: int, arrival: float) -> None:
        self.resets += 1
        self._start(raw, frame_no, arrival)

    # -- fitting ---------------------------------------------------------------
    def _close_bucket(self, j_next: int) -> None:
        self._buckets.append((self._bj, self._bx, self._bd))
        keep_from = j_next - round(self.p.window_s / self.p.bucket_s)
        while self._buckets and self._buckets[0][0] < keep_from:
            self._buckets.popleft()
        if j_next * self.p.bucket_s >= self.p.min_fit_s and len(self._buckets) >= 3:
            self._refit()

    def _refit(self) -> None:
        p = self.p
        xs = np.fromiter((b[1] for b in self._buckets), float, len(self._buckets))
        ds = np.fromiter((b[2] for b in self._buckets), float, len(self._buckets))
        slope = xs[-1] - xs[0] >= p.slope_min_s
        max_c1 = p.max_drift_ppm * 1e-6
        keep = np.ones(len(xs), dtype=bool)
        for _ in range(3):  # fit, drop minima far above the line, refit
            xk, dk = xs[keep], ds[keep]
            xm = float(xk.mean())
            c0 = float(dk.mean())
            c1 = 0.0
            if slope:
                sxx = float(((xk - xm) ** 2).sum())
                if sxx > 0:
                    c1 = float(((xk - xm) * (dk - c0)).sum() / sxx)
                    c1 = min(max(c1, -max_c1), max_c1)
            r = ds - (c0 + c1 * (xs - xm))
            used = keep
            rk = r[used]
            mad = 1.4826 * float(np.median(np.abs(rk - np.median(rk))))
            keep = r <= max(p.outlier_s, 3 * mad)
            if keep.sum() < 2 or np.array_equal(keep, used):
                break
        self._fit = (c0, c1, xm)
        self.fit_resid_s = float(np.sqrt(np.mean(r[used] ** 2)))

    # -- mapping ---------------------------------------------------------------
    def map(self, raw: int, frame_no: int, arrival: float) -> tuple[float, bool]:
        """Recovered host time of one frame and whether it came from a full fit."""
        u, in_order = self._unwrap(raw, frame_no, arrival)
        x = (u - self._u0) * 1e-6
        d = (arrival - self._h0) - x
        if in_order:
            j = int(x // self.p.bucket_s)
            if self._bj is None:
                self._bj, self._bx, self._bd = j, x, d
            elif j != self._bj:
                self._close_bucket(j)
                self._bj, self._bx, self._bd = j, x, d
            elif d < self._bd:
                self._bx, self._bd = x, d
            if d < self._dmin:
                self._dmin = d
        if self._fit is None:
            est = self._dmin if math.isfinite(self._dmin) else d
            fitted = False
        else:
            c0, c1, xm = self._fit
            est = c0 + c1 * (x - xm)
            fitted = True
        t = self._h0 + x + est
        if t > arrival:
            t = arrival
        if in_order:
            if t < self._last_out:
                t = self._last_out
            self._last_out = t
        self.n += 1
        if not fitted:
            self.n_unfitted += 1
        self._hist[min(max(int((arrival - t) / _HIST_RES_S), 0), _HIST_BINS - 1)] += 1
        return t, fitted

    # -- reporting -------------------------------------------------------------
    @property
    def drift_ppm(self) -> float:
        return math.nan if self._fit is None else self._fit[1] * 1e6

    @property
    def zero_ts(self) -> float:
        """Host time at which the node's µs counter read zero (current epoch, modulo wraps)."""
        if not self._started:
            return math.nan
        c0, c1, xm = self._fit if self._fit is not None else (self._dmin, 0.0, 0.0)
        x = -self._u0 * 1e-6
        return self._h0 + x + c0 + c1 * (x - xm)

    def delay_quantile(self, q: float) -> float:
        """Quantile of arrival minus recovered time (s): the uplink delay above its minimum."""
        total = sum(self._hist)
        if total == 0:
            return math.nan
        target = q * total
        acc = 0
        for i, c in enumerate(self._hist):
            acc += c
            if acc >= target:
                return (i + 0.5) * _HIST_RES_S
        return _HIST_BINS * _HIST_RES_S

    def summary(self) -> dict:
        return {
            "frames": self.n, "unfitted": self.n_unfitted, "epochs": self.epochs, "resets": self.resets,
            "wraps": self.wraps, "reordered": self.reordered, "drift_ppm": self.drift_ppm,
            "fit_resid_ms": self.fit_resid_s * 1e3, "delay_p50_ms": self.delay_quantile(0.5) * 1e3,
            "delay_p95_ms": self.delay_quantile(0.95) * 1e3, "zero_ts": self.zero_ts,
        }


class ClockRecovery:
    """Clock recovery for all nodes.

    ``push(frame)`` sets ``frame.host_ts`` to the recovered time, keeps the time the frame arrived in
    ``frame.arrival_ts`` and sets ``frame.clock_fit``. A frame that already carries ``arrival_ts``
    is recovered from that, so pushing the same frame twice gives the same result.
    ``on_reset(node, arrival)`` is called when a node's clock restarts (a reboot).
    """

    def __init__(self, params: ClockParams | None = None,
                 on_reset: Callable[[int, float], None] | None = None):
        self.p = params or ClockParams()
        self.nodes: dict[int, NodeClock] = {}
        self.on_reset = on_reset

    def push(self, f: Frame) -> Frame:
        arrival = f.arrival_ts if f.arrival_ts is not None else f.host_ts
        nc = self.nodes.get(f.rx_node)
        if nc is None:
            nc = self.nodes[f.rx_node] = NodeClock(f.rx_node, self.p)
        resets = nc.resets
        t, fitted = nc.map(f.rx_ts_us, f.frame_no, arrival)
        if nc.resets != resets and self.on_reset is not None:
            self.on_reset(f.rx_node, arrival)
        f.arrival_ts = arrival
        f.host_ts = t
        f.clock_fit = fitted
        return f

    def summary(self) -> dict[int, dict]:
        return {n: nc.summary() for n, nc in sorted(self.nodes.items())}


def recover(frames: Iterable[Frame], params: ClockParams | None = None) -> Iterator[Frame]:
    """Clock-recover a stream of frames in arrival order."""
    rec = ClockRecovery(params)
    for f in frames:
        yield rec.push(f)


class CrossCheck:
    """A sounding heard by two receivers was received by both at the same instant, so their
    recovered times should agree. Collects ``t[b] - t[a]`` per receiver pair ``a < b``."""

    def __init__(self, horizon_s: float = 5.0):
        self.horizon_s = horizon_s
        self._seen: dict[tuple[int, int], dict[int, float]] = {}
        self._order: deque[tuple[float, tuple[int, int]]] = deque()
        self.residuals: dict[tuple[int, int], list[float]] = defaultdict(list)

    def push(self, f: Frame) -> None:
        if f.src_kind != SRC_PEER:
            return
        t = f.host_ts
        while self._order and t - self._order[0][0] > self.horizon_s:
            self._seen.pop(self._order.popleft()[1], None)
        key = (f.tx_node, f.tx_seq)
        heard = self._seen.get(key)
        if heard is None:
            heard = self._seen[key] = {}
            self._order.append((t, key))
        for other, t_other in heard.items():
            if other != f.rx_node and abs(t - t_other) <= self.horizon_s:
                if other < f.rx_node:
                    self.residuals[(other, f.rx_node)].append(t - t_other)
                else:
                    self.residuals[(f.rx_node, other)].append(t_other - t)
        heard[f.rx_node] = t

    def summary(self) -> dict[tuple[int, int], dict]:
        out = {}
        for pair, rs in sorted(self.residuals.items()):
            r = np.asarray(rs)
            out[pair] = {"n": len(r), "median_ms": float(np.median(r)) * 1e3,
                         "p95_abs_ms": float(np.percentile(np.abs(r), 95)) * 1e3}
        return out
