"""Event classification: person vs animal (vs "none" = false alarm).

* ``HeuristicClassifier`` - no training. Uses perturbation size, RSSI shadowing and gait
  spectrum with hand-set thresholds. It is a placeholder until labeled data exists;
  treat its output as a guess.
* ``SoftmaxClassifier`` - multinomial logistic regression in numpy (no extra deps),
  trained on events from labeled sessions. Saved as JSON.
* ``ForestClassifier`` - scikit-learn random forest, if scikit-learn is installed.
  Saved with pickle.
"""

from __future__ import annotations

import json
import math
import pickle
from pathlib import Path

import numpy as np

FEATURE_NAMES = [
    "duration_s", "peak_z", "mean_z", "n_links", "frac_links", "max_var_ratio", "top2_var_ratio",
    "max_rssi_drop", "band_low", "band_mid", "band_high", "centroid_hz", "peak_z_router", "peak_z_peer",
]
CLASSES = ["person", "animal", "none"]


def event_features(ev) -> dict[str, float]:
    peaks = ev.link_peak or {}
    vr = sorted(ev.max_var_ratio.values(), reverse=True) if ev.max_var_ratio else []
    router = [v for k, v in peaks.items() if k.startswith("R->")]
    peer = [v for k, v in peaks.items() if k.startswith("N")]
    bands = ev.band_acc / ev.band_w if ev.band_w > 0 else np.full(3, math.nan)
    centroid = ev.centroid_acc / ev.band_w if ev.band_w > 0 else math.nan
    n_links = len(ev.links_active)
    return {
        "duration_s": float(ev.duration),
        "peak_z": float(ev.peak_z),
        "mean_z": float(ev.sum_z / max(ev.n_ticks, 1)),
        "n_links": float(n_links),
        "frac_links": float(n_links / max(len(peaks), 1)),
        "max_var_ratio": float(vr[0]) if vr else math.nan,
        "top2_var_ratio": float(np.mean(vr[:2])) if vr else math.nan,
        "max_rssi_drop": float(ev.max_rssi_drop),
        "band_low": float(bands[0]),
        "band_mid": float(bands[1]),
        "band_high": float(bands[2]),
        "centroid_hz": float(centroid),
        "peak_z_router": float(max(router)) if router else 0.0,
        "peak_z_peer": float(max(peer)) if peer else 0.0,
    }


def vectorize(feats: dict[str, float]) -> np.ndarray:
    return np.array([feats.get(n, math.nan) for n in FEATURE_NAMES], dtype=np.float64)


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


class HeuristicClassifier:
    name = "heuristic (uncalibrated)"

    def classify(self, f: dict[str, float]) -> tuple[str, float, dict[str, float]]:
        vr = f.get("top2_var_ratio", math.nan)
        vr = 1.0 if not math.isfinite(vr) else vr
        drop = f.get("max_rssi_drop", 0.0) or 0.0
        frac = f.get("frac_links", 0.0)
        cen = f.get("centroid_hz", math.nan)
        cen_term = 0.0 if not math.isfinite(cen) else -(cen - 3.0) * 0.4
        # Bigger perturbation, deeper shadowing, more links involved, slower gait -> person.
        s = 2.2 * (math.log(vr) - math.log(1.5)) + 0.35 * (drop - 2.0) + 1.5 * (frac - 0.4) + cen_term
        p_person = _sigmoid(s)
        p_none = 0.6 if f.get("duration_s", 0) < 1.0 and f.get("peak_z", 0) < 6 else 0.1
        probs = {"person": p_person * (1 - p_none), "animal": (1 - p_person) * (1 - p_none), "none": p_none}
        label = max(probs, key=probs.get)
        return label, probs[label], probs


class _Standardizer:
    def __init__(self, mean=None, std=None, fill=None):
        self.mean, self.std, self.fill = mean, std, fill

    def fit(self, X: np.ndarray) -> "_Standardizer":
        self.fill = np.nan_to_num(np.nanmedian(X, axis=0), nan=0.0)
        Xf = self.impute(X)
        self.mean = Xf.mean(axis=0)
        self.std = Xf.std(axis=0) + 1e-9
        return self

    def impute(self, X: np.ndarray) -> np.ndarray:
        X = np.array(X, dtype=np.float64, copy=True)
        bad = ~np.isfinite(X)
        X[bad] = np.broadcast_to(self.fill, X.shape)[bad]
        return X

    def transform(self, X: np.ndarray) -> np.ndarray:
        return (self.impute(X) - self.mean) / self.std


class SoftmaxClassifier:
    name = "softmax"

    def __init__(self, classes: list[str] | None = None, l2: float = 1e-2):
        self.classes = classes or []
        self.l2 = l2
        self.W: np.ndarray | None = None
        self.b: np.ndarray | None = None
        self.scaler = _Standardizer()

    def fit(self, X: np.ndarray, y: list[str], iters: int = 2000, lr: float = 0.2) -> "SoftmaxClassifier":
        self.classes = sorted(set(y), key=lambda c: CLASSES.index(c) if c in CLASSES else 99)
        idx = np.array([self.classes.index(c) for c in y])
        Z = self.scaler.fit(X).transform(X)
        n, d = Z.shape
        k = len(self.classes)
        Y = np.eye(k)[idx]
        # class-balanced weights
        counts = Y.sum(axis=0)
        sw = (n / (k * np.maximum(counts, 1)))[idx]
        W, b = np.zeros((d, k)), np.zeros(k)
        for _ in range(iters):
            P = self._softmax(Z @ W + b)
            G = (P - Y) * sw[:, None] / n
            W -= lr * (Z.T @ G + self.l2 * W)
            b -= lr * G.sum(axis=0)
        self.W, self.b = W, b
        return self

    @staticmethod
    def _softmax(A: np.ndarray) -> np.ndarray:
        A = A - A.max(axis=1, keepdims=True)
        E = np.exp(A)
        return E / E.sum(axis=1, keepdims=True)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return self._softmax(self.scaler.transform(np.atleast_2d(X)) @ self.W + self.b)

    def classify(self, f: dict[str, float]) -> tuple[str, float, dict[str, float]]:
        p = self.predict_proba(vectorize(f))[0]
        probs = {c: float(v) for c, v in zip(self.classes, p)}
        label = max(probs, key=probs.get)
        return label, probs[label], probs

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps({
            "type": "softmax", "features": FEATURE_NAMES, "classes": self.classes, "l2": self.l2,
            "W": self.W.tolist(), "b": self.b.tolist(), "mean": self.scaler.mean.tolist(),
            "std": self.scaler.std.tolist(), "fill": self.scaler.fill.tolist(),
        }, indent=1))

    @classmethod
    def load(cls, path: str | Path) -> "SoftmaxClassifier":
        d = json.loads(Path(path).read_text())
        if d.get("features") != FEATURE_NAMES:
            raise ValueError("model was trained with a different feature set; retrain it")
        m = cls(d["classes"], d["l2"])
        m.W, m.b = np.array(d["W"]), np.array(d["b"])
        m.scaler = _Standardizer(np.array(d["mean"]), np.array(d["std"]), np.array(d["fill"]))
        return m


class ForestClassifier:
    name = "random forest"

    def __init__(self):
        from sklearn.ensemble import RandomForestClassifier  # optional dependency

        self.model = RandomForestClassifier(n_estimators=300, min_samples_leaf=2, class_weight="balanced",
                                            random_state=0)
        self.scaler = _Standardizer()
        self.classes: list[str] = []

    def fit(self, X: np.ndarray, y: list[str]) -> "ForestClassifier":
        self.scaler.fit(X)
        self.model.fit(self.scaler.impute(X), y)
        self.classes = list(self.model.classes_)
        return self

    def classify(self, f: dict[str, float]) -> tuple[str, float, dict[str, float]]:
        p = self.model.predict_proba(self.scaler.impute(vectorize(f)[None, :]))[0]
        probs = {c: float(v) for c, v in zip(self.classes, p)}
        label = max(probs, key=probs.get)
        return label, probs[label], probs

    def save(self, path: str | Path) -> None:
        with Path(path).open("wb") as fh:
            pickle.dump({"type": "forest", "features": FEATURE_NAMES, "obj": self}, fh)


def load_model(path: str | Path | None):
    """Load a trained model (.json softmax or .pkl forest). ``None`` -> heuristic.

    Only load .pkl files you created yourself: unpickling runs code.
    """
    if path is None:
        return HeuristicClassifier()
    p = Path(path)
    if p.suffix == ".json":
        return SoftmaxClassifier.load(p)
    with p.open("rb") as fh:
        d = pickle.load(fh)
    if d.get("features") != FEATURE_NAMES:
        raise ValueError("model was trained with a different feature set; retrain it")
    return d["obj"]


def train(X: np.ndarray, y: list[str], kind: str = "softmax"):
    if kind == "forest":
        return ForestClassifier().fit(X, y)
    return SoftmaxClassifier().fit(X, y)
