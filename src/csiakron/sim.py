"""Physics-lite CSI simulator for the yard.

Purpose: exercise the whole host pipeline (ingest -> detection -> dashboard -> evaluation)
without hardware, and compare node placements before going outside. It is a *model*,
not a validated predictor. Real-world sensitivity must come from the experiment itself.

Model per link (single-bounce ray model, 64 subcarriers at 312.5 kHz spacing):
  * LOS + ground reflection (two-ray, Γ = -0.6), attenuated by targets that stand in the
    link's Fresnel zone (shadowing, scaled by how much of the link height they block)
  * static scatterers: house wall, fence/clutter points, trees and shrubs (which sway with wind)
  * targets: body + two limb scatterers with gait micro-motion (bistatic radar equation)
  * exterior wall loss on any path segment that crosses the house outline (router links)
  * receiver impairments: SNR cap (implementation noise), multiplicative amplitude jitter,
    random common phase + timing-offset phase slope per packet, quantized AGC steps,
    int8 quantization, the C5's invalid first word, random packet loss
Output frames use the exact firmware wire format (L-LTF + HT-LTF, 256 bytes, HT PPDU).
"""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Iterator

import numpy as np

from .config import SiteConfig, YardSpec, points_in_polygon
from .wire import FLAG_FIRST_WORD_INVALID, SRC_AP, SRC_PEER, Frame

C = 299_792_458.0
SC_SPACING = 312.5e3
K_NAT = np.arange(-32, 32)
LLTF_OCC = (np.abs(K_NAT) <= 26) & (K_NAT != 0)
HT_OCC = (np.abs(K_NAT) <= 28) & (K_NAT != 0)
P_TX_DBM = 15.0
ANT_GAIN_DB = 4.0          # both ends, dBi total
SNR_CAP_DB = 27.0          # ESP32 CSI is implementation-noise limited well below thermal SNR
AMP_JITTER = 0.02          # multiplicative per-subcarrier amplitude noise
GROUND_GAMMA = -0.6


def channel_freq_hz(band: str, channel: int) -> float:
    if band == "5g" or channel > 14:
        return (5000 + 5 * channel) * 1e6
    return 2484e6 if channel == 14 else (2407 + 5 * channel) * 1e6


@dataclass(frozen=True)
class ActorKind:
    label: str       # ground-truth label class
    rcs: float       # body radar cross-section (m^2)
    height: float    # m
    width: float     # m (shadowing)
    gait_hz: float   # step frequency at nominal speed
    limb_rcs: float
    limb_amp: float  # limb swing amplitude (m)
    shadow: float    # max fractional LOS amplitude loss when fully blocking
    speed: float     # nominal walking speed (m/s)


KINDS: dict[str, ActorKind] = {
    "person": ActorKind("person", 1.0, 1.75, 0.45, 1.9, 0.12, 0.35, 0.65, 1.3),
    "child": ActorKind("person", 0.5, 1.2, 0.35, 2.3, 0.07, 0.25, 0.5, 1.2),
    "dog": ActorKind("animal", 0.18, 0.6, 0.30, 3.2, 0.03, 0.20, 0.35, 1.6),
    "cat": ActorKind("animal", 0.03, 0.30, 0.15, 2.6, 0.005, 0.10, 0.12, 0.8),
    "deer": ActorKind("animal", 0.5, 1.3, 0.40, 1.7, 0.08, 0.35, 0.55, 1.2),
}


@dataclass
class ActorSpec:
    kind: str = "person"
    start_s: float = 0.0
    path: list[list[float]] = field(default_factory=list)  # [x, y] or [x, y, dwell_s]
    speed: float | None = None
    wander_s: float = 0.0          # >0: wander randomly inside the yard for this long
    entry: list[float] | None = None
    indoor: bool = False           # inside the house (confounds router links); labeled "other"


@dataclass
class Scenario:
    name: str = "scenario"
    duration_s: float = 120.0
    seed: int = 0
    wind: float = 0.1              # 0 calm .. 1 strong gusts
    band: str | None = None        # default: site config
    channel: int | None = None
    sound_hz: float = 50.0
    ping_hz: float = 50.0
    mode: str = "both"             # both | router | mesh
    loss: float = 0.02             # random packet loss
    actors: list[ActorSpec] = field(default_factory=list)


def scenario_from_dict(raw: dict) -> Scenario:
    raw = dict(raw)
    actors = [ActorSpec(**a) for a in raw.pop("actors", [])]
    names = {f.name for f in fields(Scenario)}
    unknown = set(raw) - names
    if unknown:
        raise ValueError(f"unknown scenario keys: {sorted(unknown)}")
    sc = Scenario(**raw)
    sc.actors = actors
    for a in actors:
        if a.kind not in KINDS:
            raise ValueError(f"unknown actor kind {a.kind!r}; choose from {sorted(KINDS)}")
    return sc


def load_scenario(path: str | Path) -> Scenario:
    with Path(path).open("rb") as fh:
        return scenario_from_dict(tomllib.load(fh))


def demo_scenario(duration_s: float = 240.0, seed: int = 1) -> Scenario:
    """A person crossing, a person who stops in the yard, a wandering dog, indoor activity."""
    return Scenario(
        name="demo", duration_s=duration_s, seed=seed, wind=0.15,
        actors=[
            ActorSpec("person", 40.0, [[-1.5, 7.0], [21.5, 7.0]]),
            ActorSpec("person", 85.0, [[10.0, -0.2], [10.0, 9.0, 6.0], [5.0, 12.0], [-1.5, 12.0]]),
            ActorSpec("dog", 135.0, wander_s=45.0, entry=[21.5, 4.0]),
            ActorSpec("person", 200.0, [[3.0, -3.0], [17.0, -3.0], [3.0, -3.0]], indoor=True),
        ],
    )


def random_scenario(site: SiteConfig, seed: int, duration_s: float = 600.0, n_events: int = 8,
                    kinds: tuple[str, ...] = ("person", "person", "dog", "cat"), wind: float | None = None) -> Scenario:
    """Random crossings / wanders separated by empty gaps. Used to build synthetic datasets."""
    rng = np.random.default_rng(seed)
    x0, y0, x1, y1 = site.yard.bbox(margin=0.0)
    actors = []
    n_events = max(1, min(n_events, int(duration_s // 45)))  # leave empty time between events
    slot = duration_s / (n_events + 1)
    for i in range(n_events):
        kind = kinds[rng.integers(len(kinds))]
        start = slot * (i + 0.5) + rng.uniform(0, slot * 0.3)
        if rng.random() < 0.5:  # straight crossing
            if rng.random() < 0.5:
                y = rng.uniform(y0 + 1, y1 - 1)
                path = [[x0 - 1.5, y], [x1 + 1.5, y + rng.uniform(-3, 3)]]
            else:
                x = rng.uniform(x0 + 1, x1 - 1)
                path = [[x, y1 + 1.5], [x + rng.uniform(-4, 4), y0 + 0.3], [x0 - 1.5, y0 + 0.3]]
            if rng.random() < 0.5:
                path = path[::-1]
            actors.append(ActorSpec(kind, float(start), [[float(a), float(b)] for a, b in path]))
        else:
            actors.append(ActorSpec(kind, float(start), wander_s=float(np.clip(rng.uniform(0.25, 0.5) * slot, 8, 90))))
    return Scenario(name=f"random-{seed}", duration_s=duration_s, seed=seed,
                    wind=float(rng.uniform(0.0, 0.35)) if wind is None else wind, actors=actors)


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------
def _random_point_in(yard: YardSpec, rng, margin: float = 0.6) -> tuple[float, float]:
    x0, y0, x1, y1 = yard.bbox(margin=-margin)
    for _ in range(200):
        x, y = rng.uniform(x0, x1), rng.uniform(y0, y1)
        if yard.contains(x, y):
            return float(x), float(y)
    return float((x0 + x1) / 2), float((y0 + y1) / 2)


def _outside_entry(yard: YardSpec, rng) -> tuple[float, float]:
    poly = np.asarray(yard.boundary, dtype=float)
    cx, cy = poly.mean(axis=0)
    i = rng.integers(len(poly))
    a, b = poly[i], poly[(i + 1) % len(poly)]
    p = a + (b - a) * rng.uniform(0.2, 0.8)
    d = p - [cx, cy]
    d /= np.linalg.norm(d) + 1e-9
    q = p + d * 1.5
    return float(q[0]), float(q[1])


class Trajectory:
    """Piecewise-linear path in time. Absent (no scattering) outside [t_start, t_end]."""

    def __init__(self, kind: ActorKind, spec: ActorSpec, yard: YardSpec, rng: np.random.Generator):
        self.kind = kind
        self.spec = spec
        speed = spec.speed or kind.speed
        pts: list[list[float]] = [list(p) for p in spec.path]
        if spec.wander_s > 0:
            entry = list(spec.entry) if spec.entry else (pts[-1][:2] if pts else list(_outside_entry(yard, rng)))
            if not pts:
                pts.append(entry)
            budget = spec.wander_s
            cur = np.array(pts[-1][:2], dtype=float)
            while budget > 0:
                tgt = np.array(_random_point_in(yard, rng))
                leg_speed = speed * rng.uniform(0.6, 1.3)
                dwell = float(rng.uniform(1.0, 5.0)) if rng.random() < 0.4 else 0.0
                pts.append([float(tgt[0]), float(tgt[1]), dwell, leg_speed])
                budget -= np.linalg.norm(tgt - cur) / leg_speed + dwell
                cur = tgt
            pts.append([entry[0], entry[1]])
        if not pts:
            raise ValueError("actor needs a path or wander_s > 0")
        t = spec.start_s
        kt, kx, ky = [t], [pts[0][0]], [pts[0][1]]
        if len(pts[0]) > 2 and pts[0][2] > 0:
            t += pts[0][2]
            kt.append(t); kx.append(pts[0][0]); ky.append(pts[0][1])
        for prev, p in zip(pts, pts[1:]):
            v = p[3] if len(p) > 3 else speed
            t += math.dist(prev[:2], p[:2]) / max(v, 0.05)
            kt.append(t); kx.append(p[0]); ky.append(p[1])
            if len(p) > 2 and p[2] > 0:
                t += p[2]
                kt.append(t); kx.append(p[0]); ky.append(p[1])
        self.kt, self.kx, self.ky = np.array(kt), np.array(kx), np.array(ky)
        self.t_start, self.t_end = float(self.kt[0]), float(self.kt[-1])

    def state(self, t: np.ndarray):
        """Position, presence, speed fraction and unit heading at times t."""
        x = np.interp(t, self.kt, self.kx)
        y = np.interp(t, self.kt, self.ky)
        present = (t >= self.t_start) & (t <= self.t_end)
        i = np.clip(np.searchsorted(self.kt, t, side="right") - 1, 0, len(self.kt) - 2)
        dt = np.maximum(self.kt[i + 1] - self.kt[i], 1e-6)
        vx = (self.kx[i + 1] - self.kx[i]) / dt
        vy = (self.ky[i + 1] - self.ky[i]) / dt
        v = np.hypot(vx, vy)
        hx = np.where(v > 1e-6, vx / np.maximum(v, 1e-9), 1.0)
        hy = np.where(v > 1e-6, vy / np.maximum(v, 1e-9), 0.0)
        sf = np.clip(v / self.kind.speed, 0.0, 1.6)
        return x, y, present, sf, hx, hy


# ---------------------------------------------------------------------------
# Simulator
# ---------------------------------------------------------------------------
@dataclass
class _Link:
    tx: str        # "R" or "N<id>"
    rx: int
    tx_pos: np.ndarray
    rx_pos: np.ndarray
    src_kind: int
    tx_node: int
    mac: bytes


class Simulator:
    def __init__(self, site: SiteConfig, scenario: Scenario):
        self.site = site
        self.sc = scenario
        self.rng = np.random.default_rng(scenario.seed)
        self.band = scenario.band or site.band
        self.channel = scenario.channel or site.channel
        self.fc = channel_freq_hz(self.band, self.channel)
        self.lam = C / self.fc
        self.f = self.fc + K_NAT * SC_SPACING
        self.house = site.yard.house or []
        self.wall_amp = 10 ** (-site.router.wall_loss_db / 20) if self.house else 1.0
        self.links = self._make_links()
        self._static_base, self._static_rcs, self._static_sway = self._make_static()
        self.actors = [Trajectory(KINDS[a.kind], a, site.yard, self.rng) for a in scenario.actors]
        self._agc_db: dict[tuple, float] = {}
        self._seq: dict[str, int] = {}
        self._frame_no: dict[int, int] = {n.id: 0 for n in site.nodes}
        self._clock_off = {n.id: float(self.rng.uniform(0, 4000)) for n in site.nodes}
        self._phase0 = {}

    # -- setup ---------------------------------------------------------------
    def _make_links(self) -> list[_Link]:
        links = []
        nodes = self.site.nodes
        router_mac = bytes([0x04, 0x42, 0x1A, 0x00, 0x00, 0x01])
        for rx in nodes:
            if self.sc.mode in ("both", "router") and self.sc.ping_hz > 0:
                links.append(_Link("R", rx.id, np.array(self.site.router.pos, float), np.array(rx.pos, float),
                                   SRC_AP, 0, router_mac))
            if self.sc.mode in ("both", "mesh") and self.sc.sound_hz > 0:
                for tx in nodes:
                    if tx.id != rx.id:
                        links.append(_Link(f"N{tx.id}", rx.id, np.array(tx.pos, float), np.array(rx.pos, float),
                                           SRC_PEER, tx.id, bytes([0x1A, 0xC5, 0, 0, 0, tx.id])))
        return links

    def _make_static(self):
        pts, rcs, sway = [], [], []
        rng = self.rng
        # House wall: reflecting points just outside every house edge (the exterior surface).
        if self.house:
            poly = np.asarray(self.house, float)
            hc = poly.mean(axis=0)
            for i in range(len(poly)):
                a, b = poly[i], poly[(i + 1) % len(poly)]
                edge = b - a
                normal = np.array([edge[1], -edge[0]]) / (np.linalg.norm(edge) + 1e-9)
                if normal @ ((a + b) / 2 - hc) < 0:
                    normal = -normal
                n = max(2, int(np.linalg.norm(edge) / 1.5))
                for u in np.linspace(0.05, 0.95, n):
                    p = a + edge * u + normal * 0.3
                    pts.append([p[0], p[1], 1.2]); rcs.append(4.0); sway.append(0.0)
            # Indoor clutter near the router (furniture, appliances).
            rx, ry, _ = self.site.router.pos
            for _ in range(5):
                pts.append([rx + rng.uniform(-4, 4), ry - rng.uniform(1, 5), rng.uniform(0.5, 1.5)])
                rcs.append(1.5); sway.append(0.0)
        # Fence / clutter just outside the boundary.
        poly = np.asarray(self.site.yard.boundary, float)
        cx, cy = poly.mean(axis=0)
        for i in range(len(poly)):
            a, b = poly[i], poly[(i + 1) % len(poly)]
            for u in np.linspace(0.1, 0.9, 4):
                p = a + (b - a) * u
                d = (p - [cx, cy]) / (np.linalg.norm(p - [cx, cy]) + 1e-9)
                q = p + d * 0.5
                pts.append([q[0], q[1], 0.9]); rcs.append(0.4); sway.append(0.02)
        # Vegetation sways with wind.
        for ob in self.site.yard.obstacles:
            if ob.kind in ("tree", "shrub"):
                n, z, sr, amp = (6, 2.5, 0.6, 0.30) if ob.kind == "tree" else (3, 0.6, 0.25, 0.10)
                for _ in range(n):
                    ang, rad = rng.uniform(0, 2 * np.pi), ob.r * np.sqrt(rng.uniform(0, 1))
                    pts.append([ob.x + rad * np.cos(ang), ob.y + rad * np.sin(ang), z + rng.uniform(-0.5, 0.5)])
                    rcs.append(sr); sway.append(amp)
        base = np.asarray(pts, float).reshape(-1, 3)
        k = len(base)
        self._sway_f = rng.uniform(0.25, 1.4, size=(k, 2, 2))
        self._sway_p = rng.uniform(0, 2 * np.pi, size=(k, 2, 2))
        self._gust_p = rng.uniform(0, 2 * np.pi, size=k)
        return base, np.asarray(rcs, float), np.asarray(sway, float)

    # -- channel -------------------------------------------------------------
    def _static_positions(self, t: np.ndarray) -> np.ndarray:
        """(T, S, 3) static scatterer positions including wind sway."""
        base = self._static_base[None, :, :].repeat(len(t), axis=0)
        if self.sc.wind <= 0:
            return base
        tt = t[:, None, None, None]
        osc = np.sin(2 * np.pi * self._sway_f[None] * tt + self._sway_p[None])  # (T,S,2,2)
        disp = osc[..., 0] + 0.5 * osc[..., 1]                                   # (T,S,2)
        gust = 0.55 + 0.45 * np.sin(2 * np.pi * t[:, None] / 17.0 + self._gust_p[None])  # (T,S)
        amp = (self.sc.wind * self._static_sway)[None, :] * gust
        base[..., :2] += disp * amp[..., None]
        return base

    def _actor_scatterers(self, t: np.ndarray):
        """Returns positions (T, A*3, 3), rcs (T, A*3), and per-actor shadow inputs."""
        pos, rcs, shadows = [], [], []
        for tr in self.actors:
            k = tr.kind
            x, y, present, sf, hx, hy = tr.state(t)
            px, py = -hy, hx
            moving = sf > 0.05
            g = k.gait_hz * np.clip(sf, 0.5, 1.5)
            swing = k.limb_amp * np.sin(2 * np.pi * g * t) * np.where(moving, np.minimum(sf, 1.0), 0.05)
            bob = 0.03 * np.sin(4 * np.pi * g * t) * moving
            sway = 0.02 * np.sin(2 * np.pi * 0.3 * t)
            body = np.stack([x + sway * px, y + sway * py, 0.55 * k.height + bob], -1)
            l1 = np.stack([x + 0.12 * px + swing * hx, y + 0.12 * py + swing * hy, np.full_like(x, 0.3 * k.height)], -1)
            l2 = np.stack([x - 0.12 * px - swing * hx, y - 0.12 * py - swing * hy, np.full_like(x, 0.3 * k.height)], -1)
            pres = present.astype(float)
            pos += [body, l1, l2]
            rcs += [k.rcs * pres, k.limb_rcs * pres, k.limb_rcs * pres]
            shadows.append((x, y, present, k))
        if not pos:
            return np.zeros((len(t), 0, 3)), np.zeros((len(t), 0)), shadows
        return np.stack(pos, 1), np.stack(rcs, 1), shadows

    def _wall_factor(self, a_xy: np.ndarray, b_xy: np.ndarray) -> np.ndarray:
        """Amplitude factor for segments a->b: wall loss if exactly one end is indoors."""
        if not self.house:
            return np.ones(np.broadcast_shapes(a_xy.shape[:-1], b_xy.shape[:-1]))
        ia = points_in_polygon(a_xy, self.house)
        ib = points_in_polygon(b_xy, self.house)
        return np.where(ia != ib, self.wall_amp, 1.0)

    def _link_H(self, ln: _Link, t: np.ndarray, S: np.ndarray, S_rcs: np.ndarray, shadows) -> np.ndarray:
        """Complex channel (T, 64) in natural subcarrier order."""
        tx, rx, lam, f = ln.tx_pos, ln.rx_pos, self.lam, self.f
        T = len(t)
        # LOS + ground reflection, with target shadowing.
        d = np.linalg.norm(rx - tx)
        dg = math.hypot(np.linalg.norm(rx[:2] - tx[:2]), tx[2] + rx[2])
        shade = np.ones(T)
        seg = rx[:2] - tx[:2]
        seg_len2 = float(seg @ seg) + 1e-9
        for (x, y, present, k) in shadows:
            u = ((x - tx[0]) * seg[0] + (y - tx[1]) * seg[1]) / seg_len2
            inside = (u > 0.02) & (u < 0.98) & present
            px, py = tx[0] + u * seg[0], tx[1] + u * seg[1]
            dist = np.hypot(x - px, y - py)
            d1 = np.clip(u, 1e-3, 1) * d
            d2 = np.clip(1 - u, 1e-3, 1) * d
            r_f = np.sqrt(lam * d1 * d2 / d)
            z_link = tx[2] + u * (rx[2] - tx[2])
            h = np.clip(k.height / np.maximum(z_link, 0.05), 0, 1)
            block = k.shadow * h * np.exp(-((dist / (r_f + k.width / 2)) ** 2))
            shade *= np.where(inside, 1 - block, 1.0)
        los_w = float(self._wall_factor(tx[:2], rx[:2]))
        a_los = lam / (4 * np.pi * d) * los_w
        a_g = GROUND_GAMMA * lam / (4 * np.pi * dg) * los_w
        H = (a_los * shade)[:, None] * np.exp(-2j * np.pi * f * d / C)[None, :]
        H += (a_g * shade)[:, None] * np.exp(-2j * np.pi * f * dg / C)[None, :]
        # Scattered paths (static + targets).
        Sall = np.concatenate([self._static_positions(t), S], axis=1)               # (T,P,3)
        rcs = np.concatenate([np.broadcast_to(self._static_rcs, (T, len(self._static_rcs))), S_rcs], axis=1)
        d1 = np.linalg.norm(Sall - tx, axis=-1)
        d2 = np.linalg.norm(Sall - rx, axis=-1)
        w = self._wall_factor(np.broadcast_to(tx[:2], Sall[..., :2].shape), Sall[..., :2]) * \
            self._wall_factor(Sall[..., :2], np.broadcast_to(rx[:2], Sall[..., :2].shape))
        amp = np.sqrt(rcs) * lam / ((4 * np.pi) ** 1.5 * np.maximum(d1, 1.0) * np.maximum(d2, 1.0)) * w
        L = d1 + d2
        H += np.einsum("tp,tpk->tk", amp, np.exp(-2j * np.pi * L[..., None] * f[None, None, :] / C))
        return H

    # -- receiver ------------------------------------------------------------
    def _receive(self, ln: _Link, t: np.ndarray, H: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Impairments + int8 quantization. Returns (lltf int8 (T,64,2), ht int8, rssi)."""
        rng = self.rng
        T = len(t)
        rms = np.sqrt(np.mean(np.abs(H[:, HT_OCC]) ** 2, axis=1))                    # (T,)
        p_rx = P_TX_DBM + ANT_GAIN_DB + 20 * np.log10(rms + 1e-15)
        snr = np.minimum(p_rx + 95.0, SNR_CAP_DB)
        out = []
        for _ in range(2):  # L-LTF and HT-LTF see the same channel, independent noise
            noise = (rng.standard_normal((T, 64)) + 1j * rng.standard_normal((T, 64))) / np.sqrt(2)
            Hn = H * (1 + AMP_JITTER * rng.standard_normal((T, 64))) + noise * (rms * 10 ** (-snr / 20))[:, None]
            out.append(Hn)
        # Common phase + timing offset (phase slope), same for both LTFs of a packet.
        phi = rng.uniform(0, 2 * np.pi, T)
        tau = rng.uniform(-60e-9, 60e-9, T)
        rot = np.exp(1j * (phi[:, None] - 2 * np.pi * K_NAT[None, :] * SC_SPACING * tau[:, None]))
        # AGC: target mean |H| ~ 28 LSB, 0.5 dB steps with hysteresis.
        key = (ln.tx, ln.rx)
        res = []
        gains = np.empty(T)
        g = self._agc_db.get(key)
        for i in range(T):
            want = 20 * np.log10(28.0 / (rms[i] + 1e-15)) + rng.normal(0, 0.2)
            if g is None or abs(want - g) > 1.0:
                g = round(want * 2) / 2
            gains[i] = g
        self._agc_db[key] = g
        scale = 10 ** (gains / 20)
        for Hn, occ in zip(out, (LLTF_OCC, HT_OCC)):
            v = Hn * rot * scale[:, None]
            v[:, ~occ] = (rng.standard_normal((T, int((~occ).sum()))) * 0.4)  # nulls ~ 0
            q = np.empty((T, 64, 2), dtype=np.int8)
            q[..., 0] = np.clip(np.round(v.imag), -127, 127)
            q[..., 1] = np.clip(np.round(v.real), -127, 127)
            res.append(q)
        rssi = np.clip(np.round(p_rx + rng.normal(0, 1.0, T)), -100, -10).astype(int)
        return res[0], res[1], rssi

    # -- packet schedule -----------------------------------------------------
    def _schedule(self, ta: float, tb: float) -> dict[str, np.ndarray]:
        """Transmission times per transmitter stream in [ta, tb)."""
        out = {}
        rng = self.rng
        if self.sc.mode in ("both", "mesh") and self.sc.sound_hz > 0:
            for n in self.site.nodes:
                ph = (n.id * 0.37) % 1.0
                k0 = math.ceil((ta * self.sc.sound_hz) - ph)
                k1 = math.ceil((tb * self.sc.sound_hz) - ph)
                tt = (np.arange(k0, k1) + ph) / self.sc.sound_hz
                out[f"N{n.id}"] = tt + rng.normal(0, 4e-4, len(tt))
        if self.sc.mode in ("both", "router") and self.sc.ping_hz > 0:
            for n in self.site.nodes:
                ph = (n.id * 0.61) % 1.0
                k0 = math.ceil((ta * self.sc.ping_hz) - ph)
                k1 = math.ceil((tb * self.sc.ping_hz) - ph)
                tt = (np.arange(k0, k1) + ph) / self.sc.ping_hz
                out[f"R{n.id}"] = tt + 0.002 + rng.exponential(1.5e-3, len(tt))  # reply latency
        return out

    def frames(self, t0: float = 0.0, chunk_s: float = 1.0, start_s: float = 0.0,
               end_s: float | None = None) -> Iterator[Frame]:
        """Yield frames in time order with host_ts = t0 + simulated time."""
        end_s = self.sc.duration_s if end_s is None else end_s
        ta = start_s
        while ta < end_s:
            tb = min(ta + chunk_s, end_s)
            yield from self._chunk(t0, ta, tb)
            ta = tb

    def _chunk(self, t0: float, ta: float, tb: float) -> list[Frame]:
        sched = self._schedule(ta, tb)
        frames: list[Frame] = []
        for stream, times in sched.items():
            if len(times) == 0:
                continue
            if stream.startswith("R"):
                rx_id = int(stream[1:])
                links = [ln for ln in self.links if ln.tx == "R" and ln.rx == rx_id]
            else:
                links = [ln for ln in self.links if ln.tx == stream]
            if not links:
                continue
            seq0 = self._seq.get(stream, 0)
            seqs = seq0 + 1 + np.arange(len(times))
            self._seq[stream] = int(seqs[-1])
            for ln in links:
                keep = self.rng.random(len(times)) >= self.sc.loss
                if not keep.any():
                    continue
                tt = times[keep]
                S, S_rcs, shadows = self._actor_scatterers(tt)
                H = self._link_H(ln, tt, S, S_rcs, shadows)
                lltf, ht, rssi = self._receive(ln, tt, H)
                for i, ti in enumerate(tt):
                    frames.append(self._frame(ln, float(ti), int(seqs[keep][i]), lltf[i], ht[i], int(rssi[i]), t0))
        frames.sort(key=lambda fr: fr.host_ts)
        for fr in frames:
            fr.frame_no = self._frame_no[fr.rx_node]
            self._frame_no[fr.rx_node] += 1
        return frames

    def _frame(self, ln: _Link, t: float, seq: int, lltf: np.ndarray, ht: np.ndarray, rssi: int, t0: float) -> Frame:
        # natural order (-32..31) -> FFT order (0..31, -32..-1), interleaved (imag, real)
        buf = np.concatenate([np.fft.ifftshift(lltf, axes=0).reshape(-1), np.fft.ifftshift(ht, axes=0).reshape(-1)])
        flags = 0
        if self.rng.random() < 0.5:
            flags |= FLAG_FIRST_WORD_INVALID
            buf[:4] = self.rng.integers(-128, 127, 4)
        fn = 0  # numbered in reception order by _chunk, like the firmware's per-node counter
        rx_ts = int((t + self._clock_off[ln.rx]) * 1e6) & 0xFFFFFFFF
        return Frame(
            rx_node=ln.rx, src_kind=ln.src_kind, tx_node=ln.tx_node, flags=flags, src_mac=ln.mac, rssi=rssi,
            noise_floor=-95, channel=self.channel, second=0, rx_format=2, rate=0x10,
            sig_len=64 if ln.src_kind == SRC_PEER else 98,
            tx_seq=seq if ln.src_kind == SRC_PEER else seq % 4096, rx_ts_us=rx_ts, frame_no=fn,
            csi=buf.astype(np.int8).tobytes(), host_ts=t0 + t + 0.004,
        )

    # -- ground truth --------------------------------------------------------
    def label_events(self, t0: float = 0.0, step: float = 0.1) -> list[dict]:
        """Ground-truth label start/stop events (presence inside the yard boundary)."""
        grid = np.arange(0.0, self.sc.duration_s + step, step)
        events = []
        any_present = np.zeros(len(grid), dtype=bool)
        for i, tr in enumerate(self.actors):
            x, y, present, *_ = tr.state(grid)
            if tr.spec.indoor:
                inside = present & points_in_polygon(np.stack([x, y], -1), self.house) if self.house else present
                label, note = "other", f"indoor {tr.spec.kind} #{i}"
            else:
                inside = present & points_in_polygon(np.stack([x, y], -1), self.site.yard.boundary)
                label, note = tr.kind.label, f"{tr.spec.kind} #{i}"
                any_present |= inside
            events += _intervals_to_events(grid, inside, label, note, t0, f"actor{i}")
        events += _intervals_to_events(grid, ~any_present, "empty", "", t0, "empty")
        return sorted(events, key=lambda e: e["t"])

    def hellos(self) -> list[dict]:
        return [{"id": n.id, "name": n.name or f"sim-n{n.id}", "mac": f"1a:c5:00:00:00:{n.id:02x}",
                 "fw": "sim", "mode": self.sc.mode, "band": self.band, "ch": self.channel, "assoc": True,
                 "ip": f"10.0.0.{10 + n.id}", "sound_hz": self.sc.sound_hz, "ping_hz": self.sc.ping_hz,
                 "sim": True} for n in self.site.nodes]


def _intervals_to_events(grid, mask, label, note, t0, actor) -> list[dict]:
    out = []
    m = np.concatenate([[False], mask, [False]]).astype(int)
    d = np.diff(m)
    for s, e in zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)):
        ts, te = t0 + grid[s], t0 + grid[min(e, len(grid) - 1)]
        out.append({"t": float(ts), "kind": "label", "label": label, "state": "start", "note": note,
                    "source": "sim", "actor": actor})
        out.append({"t": float(te), "kind": "label", "label": label, "state": "stop", "note": note,
                    "source": "sim", "actor": actor})
    return out
