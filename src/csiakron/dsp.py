"""Per-link signal conditioning and motion features (streaming).

Conditioning: |H| -> normalize each packet by its mean amplitude (cancels AGC gain steps
and overall path loss) -> median-of-3 over packets (kills single-packet spikes) ->
resample to a uniform grid at ``fs`` by bin averaging.

Features over a sliding window (default 1 s, every 0.2 s):
  var      mean over subcarriers of the temporal std of normalized amplitude
  decorr   1 - mean correlation (across subcarriers) between each sample and the window mean
  pca      std along the first principal component
  bands    fraction of first-PC spectral energy in 0.3-2 / 2-6 / 6-15 Hz (spec window, ~2.6 s)
  centroid spectral centroid (Hz) of the first PC
  rssi     mean and std of RSSI
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

import numpy as np

BANDS_HZ = ((0.3, 2.0), (2.0, 6.0), (6.0, 15.0))


class Conditioner:
    def __init__(self, fs: float, max_gap_s: float = 0.5):
        self.fs = fs
        self.dt = 1.0 / fs
        self.max_gap_bins = max(1, int(round(max_gap_s * fs)))
        self._bin: int | None = None
        self._acc: np.ndarray | None = None
        self._n = 0
        self._rssi = 0.0
        self._hist: deque[np.ndarray] = deque(maxlen=3)

    def reset(self) -> None:
        self._bin = None
        self._acc = None
        self._n = 0
        self._hist.clear()

    def push(self, t: float, values: np.ndarray, rssi: float) -> tuple[list[tuple[float, np.ndarray, float]], bool]:
        """Add one packet. Returns (uniform samples emitted, gap_reset)."""
        a = np.abs(values).astype(np.float32)
        m = float(a.mean())
        if not math.isfinite(m) or m <= 0:
            return [], False
        a /= m
        if self._hist and len(self._hist[-1]) != len(a):
            self.reset()
        self._hist.append(a)
        if len(self._hist) == 3:
            x, y, z = self._hist
            a = x + y + z - np.maximum(np.maximum(x, y), z) - np.minimum(np.minimum(x, y), z)  # median of 3
        b = int(math.floor(t * self.fs))
        out: list[tuple[float, np.ndarray, float]] = []
        gap_reset = False
        if self._bin is None:
            self._start(b, a, rssi)
            return out, False
        if b > self._bin:
            vec = self._acc / self._n
            r = self._rssi / self._n
            out.append((self._bin * self.dt, vec, r))
            gap = b - self._bin - 1
            if 0 < gap <= self.max_gap_bins:
                for i in range(1, gap + 1):  # forward-fill short gaps
                    out.append(((self._bin + i) * self.dt, vec, r))
            elif gap > self.max_gap_bins:
                gap_reset = True
            self._start(b, a, rssi)
        else:  # same bin (or a late packet): average it in
            self._acc += a
            self._rssi += rssi
            self._n += 1
        return out, gap_reset

    def _start(self, b: int, a: np.ndarray, rssi: float) -> None:
        self._bin = b
        self._acc = a.astype(np.float64).copy()
        self._rssi = float(rssi)
        self._n = 1


@dataclass(slots=True)
class Features:
    t: float
    var: float
    decorr: float
    pca: float
    rssi: float
    rssi_std: float
    bands: tuple[float, float, float]
    centroid: float


class FeatureExtractor:
    def __init__(self, fs: float, window_s: float, hop_s: float, spec_window_s: float):
        self.fs = fs
        self.W = max(4, int(round(window_s * fs)))
        self.H = max(1, int(round(hop_s * fs)))
        self.S = max(self.W, int(round(spec_window_s * fs)))
        self.cap = self.S
        self._buf: np.ndarray | None = None
        self._rssi = np.zeros(self.cap)
        self._pos = 0
        self._count = 0
        self._since = 0
        freqs = np.fft.rfftfreq(self.S, 1.0 / fs)
        self._freqs = freqs
        self._band_masks = [(freqs >= lo) & (freqs < hi) for lo, hi in BANDS_HZ]
        self._spec_mask = freqs >= BANDS_HZ[0][0]
        self._hann = np.hanning(self.S)
        self._v1: np.ndarray | None = None

    def reset(self) -> None:
        self._count = 0
        self._since = 0
        self._pos = 0

    def _top_direction(self, Yc: np.ndarray, iters: int = 4) -> np.ndarray:
        """First principal direction by power iteration, warm-started from the last hop."""
        C = Yc.T @ Yc
        v = self._v1
        if v is None or len(v) != C.shape[0]:
            v = np.ones(C.shape[0]) / math.sqrt(C.shape[0])
            iters = 12
        for _ in range(iters):
            w = C @ v
            n = np.linalg.norm(w)
            if n < 1e-15:
                break
            v = w / n
        self._v1 = v
        return v

    def _last(self, n: int) -> tuple[np.ndarray, np.ndarray]:
        idx = (self._pos - n + np.arange(n)) % self.cap
        return self._buf[idx], self._rssi[idx]

    def push(self, t: float, vec: np.ndarray, rssi: float) -> Features | None:
        if self._buf is None or self._buf.shape[1] != len(vec):
            self._buf = np.zeros((self.cap, len(vec)), dtype=np.float32)
            self.reset()
        self._buf[self._pos] = vec
        self._rssi[self._pos] = rssi
        self._pos = (self._pos + 1) % self.cap
        self._count += 1
        self._since += 1
        if self._count < self.W or self._since < self.H:
            return None
        self._since = 0
        X, R = self._last(self.W)
        X = X.astype(np.float64)
        mu = X.mean(axis=0)
        var = float(X.std(axis=0).mean())
        Xs = X - X.mean(axis=1, keepdims=True)
        ms = mu - mu.mean()
        denom = np.linalg.norm(Xs, axis=1) * (np.linalg.norm(ms) + 1e-12) + 1e-12
        decorr = float(1.0 - np.clip(Xs @ ms / denom, -1, 1).mean())
        Xc = X - mu
        long_ok = self._count >= self.S
        if long_ok:
            Y, _ = self._last(self.S)
            Yc = Y.astype(np.float64) - Y.mean(axis=0)
        else:
            Yc = Xc
        v1 = self._top_direction(Yc)
        pca = float(np.std(Xc @ v1))
        bands = (math.nan, math.nan, math.nan)
        centroid = math.nan
        if long_ok:
            p = Yc @ v1
            P = np.abs(np.fft.rfft(p * self._hann)) ** 2
            tot = float(P[self._spec_mask].sum()) + 1e-12
            bands = tuple(float(P[m].sum() / tot) for m in self._band_masks)
            centroid = float((P[self._spec_mask] * self._freqs[self._spec_mask]).sum() / tot)
        return Features(t, var, max(decorr, 1e-9), pca, float(R.mean()), float(R.std()), bands, centroid)


class RobustBaseline:
    """Median / MAD of recent quiet values (in log units) with an initial calibration phase."""

    def __init__(self, calib_n: int, mem_n: int, floor: float):
        self.calib_n = max(5, calib_n)
        self.vals: deque[float] = deque(maxlen=max(mem_n, self.calib_n))
        self.floor = floor
        self.med = math.nan
        self.mad = math.nan
        self.n_seen = 0
        self._k = 0

    @property
    def ready(self) -> bool:
        return self.n_seen >= self.calib_n

    @property
    def progress(self) -> float:
        return min(1.0, self.n_seen / self.calib_n)

    def reset(self) -> None:
        self.vals.clear()
        self.n_seen = 0
        self._k = 0
        self.med = self.mad = math.nan

    def update(self, v: float) -> None:
        if not math.isfinite(v):
            return
        self.vals.append(v)
        self.n_seen += 1
        self._k += 1
        if not self.ready or self.n_seen == self.calib_n or self._k >= 10:
            self._k = 0
            arr = np.fromiter(self.vals, dtype=np.float64)
            self.med = float(np.median(arr))
            self.mad = float(np.median(np.abs(arr - self.med)))

    def z(self, v: float) -> float:
        if not self.ready or not math.isfinite(v):
            return 0.0
        return (v - self.med) / max(1.4826 * self.mad, self.floor)


class Hysteresis:
    def __init__(self, on: float, off: float, n_on: int, n_off: int):
        self.on, self.off, self.n_on, self.n_off = on, off, max(1, n_on), max(1, n_off)
        self.state = False
        self._cnt = 0

    def reset(self) -> None:
        self.state = False
        self._cnt = 0

    def update(self, z: float) -> bool:
        if not self.state:
            self._cnt = self._cnt + 1 if z >= self.on else 0
            if self._cnt >= self.n_on:
                self.state, self._cnt = True, 0
        else:
            self._cnt = self._cnt + 1 if z < self.off else 0
            if self._cnt >= self.n_off:
                self.state, self._cnt = False, 0
        return self.state


def log_feature(v: float) -> float:
    return math.log(max(v, 1e-9))
