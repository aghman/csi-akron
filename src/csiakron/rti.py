"""Coarse localization in the style of radio tomographic imaging (RTI).

Each link with known endpoints spreads its (positive) motion z-score over an ellipse-shaped
weight around its line of sight: w(p) = exp(-excess(p) / width), where excess(p) is the
extra path length |p - tx| + |p - rx| - |tx - rx|. Summing over links gives a yard heat
map. With 3 nodes (+ router) this points at a region, not a precise position.
"""

from __future__ import annotations

import numpy as np

from .config import SiteConfig, points_in_polygon
from .links import LinkKey


class RTIMap:
    def __init__(self, site: SiteConfig, res: float | None = None, width: float | None = None):
        self.site = site
        self.res = res or site.detection.rti_res_m
        self.width = width or site.detection.rti_width_m
        x0, y0, x1, y1 = site.yard.bbox(margin=0.5)
        self.xs = np.arange(x0, x1 + 1e-9, self.res)
        self.ys = np.arange(y0, y1 + 1e-9, self.res)
        gx, gy = np.meshgrid(self.xs, self.ys)
        self.grid = np.stack([gx, gy], -1)
        self.mask = points_in_polygon(self.grid, site.yard.boundary)
        self._w: dict[LinkKey, np.ndarray | None] = {}

    @property
    def extent(self) -> tuple[float, float, float, float]:
        return float(self.xs[0]), float(self.xs[-1]), float(self.ys[0]), float(self.ys[-1])

    def weight(self, key: LinkKey) -> np.ndarray | None:
        if key not in self._w:
            a, b = self.site.tx_pos(key), self.site.rx_pos(key)
            if a is None or b is None:
                self._w[key] = None
            else:
                a2, b2 = np.array(a[:2]), np.array(b[:2])
                excess = (np.linalg.norm(self.grid - a2, axis=-1) + np.linalg.norm(self.grid - b2, axis=-1)
                          - np.linalg.norm(b2 - a2))
                self._w[key] = np.exp(-excess / self.width) * self.mask
        return self._w[key]

    def image(self, zs: dict[LinkKey, float], z0: float = 1.0) -> np.ndarray:
        """Heat map (ny, nx), 0..1 normalized by the total weight coverage."""
        num = np.zeros(self.grid.shape[:2])
        den = np.full(self.grid.shape[:2], 0.3)
        for k, z in zs.items():
            w = self.weight(k)
            if w is None:
                continue
            num += max(z - z0, 0.0) * w
            den += w
        img = num / den
        return img * self.mask

    def peak(self, img: np.ndarray) -> tuple[float, float, float] | None:
        if img.size == 0 or not np.isfinite(img).any() or img.max() <= 0:
            return None
        iy, ix = np.unravel_index(int(np.argmax(img)), img.shape)
        return float(self.xs[ix]), float(self.ys[iy]), float(img[iy, ix])
