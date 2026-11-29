"""Streaming detector: per-link z-scores -> hysteresis -> k-of-n fusion -> events.

The same code runs live (dashboard) and offline (``csi-akron analyze``), so a recorded
session reproduces exactly what was seen live, given the same configuration.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from .config import SiteConfig
from .dsp import Conditioner, FeatureExtractor, Features, Hysteresis, RobustBaseline, log_feature
from .layout import extract
from .links import LinkKey, link_matches
from .rti import RTIMap
from .wire import SRC_PEER, Frame


@dataclass
class LinkState:
    key: LinkKey
    cond: Conditioner
    feat: FeatureExtractor
    base: dict[str, RobustBaseline]
    hyst: Hysteresis
    rssi_base: RobustBaseline
    sc: np.ndarray | None = None
    ltf: str = ""
    n_frames: int = 0
    n_skipped: int = 0
    last_t: float = -math.inf
    last_feat_t: float = -math.inf
    z: float = 0.0
    zs: dict[str, float] = field(default_factory=dict)
    active: bool = False
    active_since: float | None = None
    feats: Features | None = None
    rssi: float = math.nan
    times: deque = field(default_factory=lambda: deque(maxlen=512))
    last_seq: int | None = None
    seq_gaps: int = 0
    seq_count: int = 0
    vec_acc: np.ndarray | None = None
    vec_n: int = 0

    @property
    def calibrated(self) -> bool:
        return self.base["var"].ready

    @property
    def calib_progress(self) -> float:
        return self.base["var"].progress

    def rate_hz(self, now: float, span: float = 5.0) -> float:
        n = sum(1 for t in self.times if now - t <= span)
        return n / span

    def var_ratio(self) -> float:
        b = self.base["var"]
        if not self.feats or not b.ready:
            return math.nan
        return self.feats.var / math.exp(b.med)

    def rssi_drop(self) -> float:
        if not self.feats or not self.rssi_base.ready:
            return math.nan
        return self.rssi_base.med - self.feats.rssi

    def take_waterfall(self) -> np.ndarray | None:
        if self.vec_n == 0 or self.vec_acc is None:
            return None
        v = self.vec_acc / self.vec_n
        self.vec_acc = None
        self.vec_n = 0
        return v


@dataclass
class Event:
    id: int
    t_start: float
    t_end: float | None = None
    peak_z: float = 0.0
    peak_t: float = 0.0
    sum_z: float = 0.0
    n_ticks: int = 0
    link_peak: dict[str, float] = field(default_factory=dict)
    links_active: set = field(default_factory=set)
    max_var_ratio: dict[str, float] = field(default_factory=dict)
    max_rssi_drop: float = 0.0
    band_acc: np.ndarray = field(default_factory=lambda: np.zeros(3))
    centroid_acc: float = 0.0
    band_w: float = 0.0
    loc: tuple[float, float] | None = None
    track: list = field(default_factory=list)
    label: str | None = None
    confidence: float = 0.0
    probs: dict[str, float] = field(default_factory=dict)
    model: str = ""

    @property
    def duration(self) -> float:
        return (self.t_end if self.t_end is not None else self.peak_t) - self.t_start

    def features(self) -> dict[str, float]:
        from .classify import event_features

        return event_features(self)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "t_start": self.t_start, "t_end": self.t_end, "duration_s": round(self.duration, 3),
            "peak_z": round(self.peak_z, 2), "peak_t": self.peak_t,
            "mean_z": round(self.sum_z / max(self.n_ticks, 1), 2),
            "links": {k: round(v, 2) for k, v in sorted(self.link_peak.items(), key=lambda kv: -kv[1])},
            "links_active": sorted(self.links_active),
            "loc": self.loc, "track": self.track[-200:],
            "label": self.label, "confidence": round(self.confidence, 3),
            "probs": {k: round(v, 3) for k, v in self.probs.items()}, "model": self.model,
            "features": {k: (round(v, 4) if isinstance(v, float) and math.isfinite(v) else v)
                         for k, v in self.features().items()},
        }


@dataclass
class Tick:
    t: float
    fused: float
    active: bool
    link_z: dict[str, float]
    link_active: dict[str, bool]
    started: Event | None = None
    ended: Event | None = None


class Detector:
    def __init__(self, site: SiteConfig, classifier=None, links: str | None = None):
        self.site = site
        self.cfg = site.detection
        self.link_spec = links if links is not None else self.cfg.links
        self.classifier = classifier
        self.links: dict[LinkKey, LinkState] = {}
        c = self.cfg
        self.fused_hyst = Hysteresis(c.z_on, c.z_off, c.min_on, c.min_off)
        self.next_tick: float | None = None
        self.fused = 0.0
        self.active = False
        self.current: Event | None = None
        self.events: list[Event] = []
        self._event_id = 0
        self._above_since: float | None = None
        self._last_above: float | None = None
        self.rti = RTIMap(site)
        self.last_rti: np.ndarray | None = None
        self.history: deque = deque(maxlen=int(600 / c.hop_s))  # 10 min of ticks
        self.t_last = 0.0

    # -- links -------------------------------------------------------------
    def _new_link(self, key: LinkKey) -> LinkState:
        c = self.cfg
        hops_calib = int(c.calib_s / c.hop_s)
        hops_mem = int(c.baseline_tau_s / c.hop_s)
        return LinkState(
            key=key,
            cond=Conditioner(c.fs),
            feat=FeatureExtractor(c.fs, c.window_s, c.hop_s, c.spec_window_s),
            base={name: RobustBaseline(hops_calib, hops_mem, c.z_floor) for name in ("var", "decorr", "pca")},
            hyst=Hysteresis(c.z_on, c.z_off, c.min_on, c.min_off),
            rssi_base=RobustBaseline(hops_calib, hops_mem, 0.5),
        )

    def recalibrate(self) -> None:
        for ls in self.links.values():
            for b in ls.base.values():
                b.reset()
            ls.rssi_base.reset()
            ls.hyst.reset()
            ls.active = False
            ls.z = 0.0
        self.fused_hyst.reset()

    def considered(self, ls: LinkState) -> bool:
        return link_matches(ls.key, self.link_spec)

    # -- input -------------------------------------------------------------
    def push(self, frame: Frame) -> list[Tick]:
        key = LinkKey.from_frame(frame)
        if key.family == "other":
            return self._advance(frame.host_ts)
        ls = self.links.get(key)
        if ls is None:
            ls = self.links[key] = self._new_link(key)
        seg = extract(frame, self.cfg.ltf)
        if seg is None:
            return self._advance(frame.host_ts)
        if ls.sc is None:
            ls.sc, ls.ltf = seg.index, seg.name
        elif len(seg.index) != len(ls.sc) or not np.array_equal(seg.index, ls.sc):
            ls.n_skipped += 1
            return self._advance(frame.host_ts)
        ls.n_frames += 1
        ls.last_t = frame.host_ts
        ls.times.append(frame.host_ts)
        ls.rssi = frame.rssi
        if frame.src_kind == SRC_PEER:
            if ls.last_seq is not None and 0 < frame.tx_seq - ls.last_seq < 10000:
                ls.seq_gaps += frame.tx_seq - ls.last_seq - 1
            ls.last_seq = frame.tx_seq
            ls.seq_count += 1
        samples, gap = ls.cond.push(frame.host_ts, seg.values, frame.rssi)
        if gap:
            ls.feat.reset()
        for t, vec, rssi in samples:
            if ls.vec_acc is None:
                ls.vec_acc = vec.astype(np.float64).copy()
            else:
                ls.vec_acc += vec
            ls.vec_n += 1
            f = ls.feat.push(t, vec, rssi)
            if f is not None:
                self._update_link(ls, f)
        return self._advance(frame.host_ts)

    def _update_link(self, ls: LinkState, f: Features) -> None:
        ls.feats = f
        ls.last_feat_t = f.t
        logs = {"var": log_feature(f.var), "decorr": log_feature(f.decorr), "pca": log_feature(f.pca)}
        zs = {k: ls.base[k].z(v) for k, v in logs.items()}
        feature = self.cfg.feature
        z = (zs["var"] + zs["decorr"]) / 2 if feature == "combo" else zs.get(feature, zs["var"])
        ls.zs, ls.z = zs, z
        was = ls.active
        ls.active = ls.hyst.update(z) if ls.calibrated else False
        if ls.active and not was:
            ls.active_since = f.t
        if not ls.active:
            ls.active_since = None
        # Baselines learn only while the yard is quiet, unless a link has been "active" for
        # so long that the environment itself must have changed (e.g. the wind picked up).
        stuck = ls.active_since is not None and f.t - ls.active_since > 180.0
        quiet = (not ls.active and not self.active) or not ls.calibrated or stuck
        if quiet:
            for k, v in logs.items():
                ls.base[k].update(v)
            ls.rssi_base.update(f.rssi)

    # -- ticks -------------------------------------------------------------
    def _advance(self, now: float) -> list[Tick]:
        hop = self.cfg.hop_s
        if self.next_tick is None:
            self.next_tick = math.ceil(now / hop) * hop
        if now - self.next_tick > 20 * hop:  # time jumped (gap in data): don't emit a flood of ticks
            self.next_tick = math.ceil(now / hop) * hop
        ticks = []
        while now >= self.next_tick:
            ticks.append(self._tick(self.next_tick))
            self.next_tick += hop
        self.t_last = now
        return ticks

    def _fuse(self, zs: list[float]) -> float:
        if not zs:
            return 0.0
        zs = sorted(zs, reverse=True)
        mode = self.cfg.fusion
        if mode == "max":
            return zs[0]
        if mode == "mean":
            return float(np.mean(zs))
        k = self.cfg.fusion_k
        return zs[k - 1] if len(zs) >= k else zs[0]

    def _tick(self, t: float) -> Tick:
        c = self.cfg
        live = {ls.key: ls for ls in self.links.values()
                if self.considered(ls) and ls.calibrated and t - ls.last_feat_t <= c.stale_s}
        link_z = {str(k): ls.z for k, ls in live.items()}
        fused = self._fuse(list(link_z.values()))
        self.fused = fused
        was = self.active
        self.active = self.fused_hyst.update(fused)
        if fused >= c.z_on:
            if self._above_since is None:
                self._above_since = t
        else:
            self._above_since = None
        if fused >= c.z_off:
            self._last_above = t
        tick = Tick(t, fused, self.active, link_z, {str(k): ls.active for k, ls in live.items()})

        if self.active and not was:
            self._event_id += 1
            start = self._above_since if self._above_since is not None else t
            self.current = Event(self._event_id, start)
            tick.started = self.current
        if self.current is not None:
            self._accumulate(self.current, t, fused, live)
        if was and not self.active and self.current is not None:
            ev = self.current
            ev.t_end = self._last_above if self._last_above is not None else t
            self.current = None
            if ev.duration >= c.min_event_s:
                self._finalize(ev)
                self.events.append(ev)
                tick.ended = ev
        self.history.append((t, fused, link_z))
        return tick

    def _accumulate(self, ev: Event, t: float, fused: float, live: dict[LinkKey, LinkState]) -> None:
        ev.n_ticks += 1
        ev.sum_z += fused
        if fused > ev.peak_z:
            ev.peak_z, ev.peak_t = fused, t
        zs = {}
        for k, ls in live.items():
            name = str(k)
            zs[k] = ls.z
            ev.link_peak[name] = max(ev.link_peak.get(name, -math.inf), ls.z)
            if ls.active:
                ev.links_active.add(name)
            vr = ls.var_ratio()
            if math.isfinite(vr):
                ev.max_var_ratio[name] = max(ev.max_var_ratio.get(name, 0.0), vr)
            rd = ls.rssi_drop()
            if math.isfinite(rd):
                ev.max_rssi_drop = max(ev.max_rssi_drop, rd)
            f = ls.feats
            if f is not None and ls.z > 1.0 and math.isfinite(f.centroid):
                w = ls.z
                ev.band_acc += w * np.asarray(f.bands)
                ev.centroid_acc += w * f.centroid
                ev.band_w += w
        img = self.rti.image(zs, z0=self.cfg.z_off)
        self.last_rti = img
        pk = self.rti.peak(img)
        if pk is not None:
            ev.track.append((round(t, 2), round(pk[0], 2), round(pk[1], 2)))
            if t == ev.peak_t:
                ev.loc = (pk[0], pk[1])

    def _finalize(self, ev: Event) -> None:
        if ev.loc is None and ev.track:
            ev.loc = tuple(ev.track[len(ev.track) // 2][1:])
        clf = self.classifier
        if clf is None:
            from .classify import HeuristicClassifier

            clf = self.classifier = HeuristicClassifier()
        label, conf, probs = clf.classify(ev.features())
        ev.label, ev.confidence, ev.probs, ev.model = label, conf, probs, clf.name

    # -- reporting ---------------------------------------------------------
    def link_summary(self, now: float | None = None) -> list[dict]:
        now = self.t_last if now is None else now
        out = []
        for k in sorted(self.links):
            ls = self.links[k]
            loss = ls.seq_gaps / max(ls.seq_gaps + ls.seq_count, 1) if ls.seq_count else None
            out.append({
                "key": str(k), "family": k.family, "tx": k.tx, "rx": k.rx,
                "rate_hz": round(ls.rate_hz(now), 1), "rssi": ls.rssi, "z": round(ls.z, 2),
                "zs": {n: round(v, 2) for n, v in ls.zs.items()}, "active": ls.active,
                "calibrated": ls.calibrated, "calib": round(ls.calib_progress, 2),
                "considered": self.considered(ls), "frames": ls.n_frames, "skipped": ls.n_skipped,
                "loss": None if loss is None else round(loss, 4), "ltf": ls.ltf,
                "n_sc": 0 if ls.sc is None else len(ls.sc), "age_s": round(now - ls.last_t, 2),
                "var_ratio": None if not math.isfinite(ls.var_ratio()) else round(ls.var_ratio(), 3),
            })
        return out


def run_offline(site: SiteConfig, frames, classifier=None, links: str | None = None, keep_ticks: bool = False):
    """Run the detector over an iterable of frames. Returns (detector, ticks or [])."""
    det = Detector(site, classifier=classifier, links=links)
    ticks: list[Tick] = []
    for f in frames:
        out = det.push(f)
        if keep_ticks:
            ticks.extend(out)
    # close an event still open at the end
    if det.current is not None:
        ev = det.current
        ev.t_end = det._last_above or det.t_last
        if ev.duration >= site.detection.min_event_s:
            det._finalize(ev)
            det.events.append(ev)
        det.current = None
    return det, ticks
