"""Site configuration: yard geometry, node/router positions, detection parameters.

Coordinates are meters in a yard frame: x along the house wall, y away from the house,
z height above ground. See ``config/yard.example.toml``.
"""

from __future__ import annotations

import math
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import numpy as np

from .links import LinkKey


@dataclass
class NodeSpec:
    id: int
    name: str = ""
    x: float = 0.0
    y: float = 0.0
    z: float = 1.0

    @property
    def pos(self) -> tuple[float, float, float]:
        return (self.x, self.y, self.z)


@dataclass
class RouterSpec:
    name: str = "router"
    x: float = 0.0
    y: float = -0.5
    z: float = 1.2
    bssid: str = ""
    wall_loss_db: float = 6.0  # used by the simulator; exterior wall/window between router and yard

    @property
    def pos(self) -> tuple[float, float, float]:
        return (self.x, self.y, self.z)


@dataclass
class Obstacle:
    kind: str = "tree"  # tree | shrub | fence | shed
    x: float = 0.0
    y: float = 0.0
    r: float = 1.0      # canopy radius (trees, shrubs)
    x2: float | None = None  # segment end (fences)
    y2: float | None = None


@dataclass
class YardSpec:
    name: str = "yard"
    boundary: list[list[float]] = field(default_factory=lambda: [[0, 0], [20, 0], [20, 15], [0, 15]])
    house: list[list[float]] = field(default_factory=lambda: [[0, -8], [20, -8], [20, 0], [0, 0]])
    obstacles: list[Obstacle] = field(default_factory=list)

    def bbox(self, margin: float = 1.0) -> tuple[float, float, float, float]:
        xs = [p[0] for p in self.boundary]
        ys = [p[1] for p in self.boundary]
        return min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin

    def contains(self, x: float, y: float) -> bool:
        return point_in_polygon(x, y, self.boundary)


@dataclass
class DetectionConfig:
    fs: float = 50.0             # resampled rate per link (Hz)
    window_s: float = 1.0        # feature window
    hop_s: float = 0.2           # feature hop (detector tick)
    spec_window_s: float = 2.56  # window for gait spectrum features
    feature: str = "var"         # var | decorr | pca | combo
    ltf: str = "lltf"            # lltf | htltf | auto
    clock: str = "fit"           # fit: host time recovered from each node's µs counter | arrival
    z_on: float = 4.0
    z_off: float = 2.0
    min_on: int = 2              # windows above z_on to switch a link (and the yard) on
    min_off: int = 5             # windows below z_off to switch off
    fusion: str = "kth"          # kth | max | mean
    fusion_k: int = 2            # kth: k-th largest link z (falls back to max with fewer links)
    links: str = "all"           # all | router | peer | comma list such as "N1->N2,N2->N1"
    calib_s: float = 30.0        # initial baseline calibration per link
    baseline_tau_s: float = 600  # baseline memory while quiet
    z_floor: float = 0.05        # minimum MAD in log units (prevents runaway z on ultra-quiet links)
    min_event_s: float = 0.6     # shorter events are discarded
    stale_s: float = 2.0         # a link with no data for this long is ignored by fusion
    rti_res_m: float = 0.25
    rti_width_m: float = 0.6     # ellipse excess-path width for localization


@dataclass
class SiteConfig:
    yard: YardSpec = field(default_factory=YardSpec)
    router: RouterSpec = field(default_factory=RouterSpec)
    nodes: list[NodeSpec] = field(default_factory=list)
    detection: DetectionConfig = field(default_factory=DetectionConfig)
    band: str = "2g"
    channel: int = 6
    source_path: str = ""

    def node(self, node_id: int) -> NodeSpec | None:
        return next((n for n in self.nodes if n.id == node_id), None)

    def tx_pos(self, key: LinkKey) -> tuple[float, float, float] | None:
        if key.family == "router":
            return self.router.pos
        if key.family == "peer":
            n = self.node(key.tx_node)
            return n.pos if n else None
        return None

    def rx_pos(self, key: LinkKey) -> tuple[float, float, float] | None:
        n = self.node(key.rx)
        return n.pos if n else None

    def link_length(self, key: LinkKey) -> float | None:
        a, b = self.tx_pos(key), self.rx_pos(key)
        if a is None or b is None:
            return None
        return math.dist(a, b)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("source_path", None)
        return d


def _build(cls, data: dict | None):
    if not data:
        return cls()
    names = {f.name for f in fields(cls)}
    unknown = set(data) - names
    if unknown:
        raise ValueError(f"unknown keys for {cls.__name__}: {sorted(unknown)}")
    return cls(**data)


def config_from_dict(raw: dict) -> SiteConfig:
    yard_raw = dict(raw.get("yard", {}))
    obstacles = [_build(Obstacle, o) for o in yard_raw.pop("obstacles", [])]
    yard = _build(YardSpec, yard_raw)
    yard.obstacles = obstacles
    cfg = SiteConfig(
        yard=yard,
        router=_build(RouterSpec, raw.get("router")),
        nodes=[_build(NodeSpec, n) for n in raw.get("nodes", [])],
        detection=_build(DetectionConfig, raw.get("detection")),
        band=raw.get("radio", {}).get("band", "2g"),
        channel=int(raw.get("radio", {}).get("channel", 6)),
    )
    ids = [n.id for n in cfg.nodes]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate node ids in config: {ids}")
    return cfg


def load_config(path: str | Path | None) -> SiteConfig:
    """Load a site TOML. ``None`` gives the built-in demo yard (3 nodes in a triangle)."""
    if path is None:
        return default_config()
    p = Path(path)
    with p.open("rb") as fh:
        cfg = config_from_dict(tomllib.load(fh))
    cfg.source_path = str(p)
    return cfg


def default_config() -> SiteConfig:
    return config_from_dict({
        "yard": {
            "name": "demo yard",
            "boundary": [[0, 0], [20, 0], [20, 15], [0, 15]],
            "house": [[0, -8], [20, -8], [20, 0], [0, 0]],
            "obstacles": [{"kind": "tree", "x": 15.5, "y": 11.0, "r": 1.8},
                          {"kind": "shrub", "x": 3.0, "y": 2.0, "r": 0.8}],
        },
        "router": {"name": "XT8", "x": 10.0, "y": -0.3, "z": 1.2},
        "nodes": [
            {"id": 1, "name": "n1-patio", "x": 10.0, "y": 2.0, "z": 1.0},
            {"id": 2, "name": "n2-west", "x": 1.0, "y": 13.5, "z": 1.0},
            {"id": 3, "name": "n3-east", "x": 19.0, "y": 13.5, "z": 1.0},
        ],
    })


def point_in_polygon(x: float, y: float, poly) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i][0], poly[i][1]
        x2, y2 = poly[(i + 1) % n][0], poly[(i + 1) % n][1]
        if (y1 > y) != (y2 > y):
            xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < xi:
                inside = not inside
    return inside


def points_in_polygon(xy: np.ndarray, poly) -> np.ndarray:
    """Vectorized even-odd test. xy: (..., 2) -> bool (...)."""
    x, y = xy[..., 0], xy[..., 1]
    inside = np.zeros(x.shape, dtype=bool)
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if y1 == y2:
            continue
        cond = (y1 > y) != (y2 > y)
        xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
        inside ^= cond & (x < xi)
    return inside
