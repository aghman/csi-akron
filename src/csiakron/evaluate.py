"""Score detections against ground-truth labels (see docs/DESIGN.md §7)."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import numpy as np

from .classify import CLASSES, FEATURE_NAMES, event_features, train, vectorize
from .config import SiteConfig
from .detect import Event, run_offline
from .store import Label, Session

TARGETS = {"person": "person", "animal": "animal", "person+animal": "person"}
TOLERANCE_S = 1.0


@dataclass
class SessionResult:
    name: str
    duration_s: float
    targets: int = 0
    detected: int = 0
    by_class: dict = field(default_factory=lambda: defaultdict(lambda: [0, 0]))  # class -> [detected, total]
    latencies: list = field(default_factory=list)
    false_alarms: int = 0
    other_triggered: int = 0
    empty_s: float = 0.0
    n_events: int = 0
    confusion: Counter = field(default_factory=Counter)  # (true, predicted)
    missed: list = field(default_factory=list)

    @property
    def recall(self) -> float:
        return self.detected / self.targets if self.targets else math.nan

    @property
    def fa_per_hour(self) -> float:
        return self.false_alarms / (self.empty_s / 3600) if self.empty_s > 0 else math.nan

    def to_dict(self) -> dict:
        return {
            "session": self.name, "duration_s": round(self.duration_s, 1), "targets": self.targets,
            "detected": self.detected, "recall": _r(self.recall),
            "recall_by_class": {c: _r(d / t if t else math.nan) for c, (d, t) in self.by_class.items()},
            "median_latency_s": _r(float(np.median(self.latencies)) if self.latencies else math.nan),
            "events": self.n_events, "false_alarms": self.false_alarms, "other_triggered": self.other_triggered,
            "empty_hours": round(self.empty_s / 3600, 3), "fa_per_hour": _r(self.fa_per_hour),
            "confusion": {f"{a}->{b}": n for (a, b), n in sorted(self.confusion.items())},
            "missed": self.missed[:20],
        }


def _r(x: float, nd: int = 3):
    return None if x is None or not math.isfinite(x) else round(x, nd)


def _overlap(a0, a1, b0, b1) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def match_label(ev: Event, labels: list[Label]) -> str:
    """Ground-truth class of a detected event: the target label it overlaps most, else 'none'."""
    best, best_ov = "none", 0.0
    t1 = ev.t_end if ev.t_end is not None else ev.peak_t
    for lb in labels:
        cls = TARGETS.get(lb.label)
        if cls is None:
            continue
        ov = _overlap(ev.t_start, t1, lb.t0 - TOLERANCE_S, lb.t1 + TOLERANCE_S)
        if ov > best_ov:
            best, best_ov = cls, ov
    return best


def score(events: list[Event], labels: list[Label], duration_s: float, name: str = "") -> SessionResult:
    res = SessionResult(name, duration_s, n_events=len(events))
    targets = [lb for lb in labels if lb.label in TARGETS]
    others = [lb for lb in labels if lb.label == "other"]
    empties = [lb for lb in labels if lb.label == "empty"]
    res.empty_s = sum(lb.duration for lb in empties) if empties else max(
        duration_s - sum(lb.duration for lb in targets), 0.0)
    for lb in targets:
        cls = TARGETS[lb.label]
        res.targets += 1
        res.by_class[cls][1] += 1
        hits = [ev for ev in events
                if _overlap(ev.t_start, ev.t_end or ev.peak_t, lb.t0 - TOLERANCE_S, lb.t1 + TOLERANCE_S) > 0]
        if hits:
            res.detected += 1
            res.by_class[cls][0] += 1
            res.latencies.append(max(0.0, min(ev.t_start for ev in hits) - lb.t0))
        else:
            res.missed.append({"t0": lb.t0, "t1": lb.t1, "label": lb.label, "note": lb.note})
    for ev in events:
        truth = match_label(ev, labels)
        if truth == "none":
            t1 = ev.t_end or ev.peak_t
            if any(_overlap(ev.t_start, t1, lb.t0 - 2, lb.t1 + 2) > 0 for lb in others):
                res.other_triggered += 1
            else:
                res.false_alarms += 1
        res.confusion[(truth, ev.label or "?")] += 1
    return res


def evaluate_session(session: Session, site: SiteConfig, classifier=None, links: str | None = None):
    det, _ = run_offline(site, session.iter_frames(site.detection.clock), classifier=classifier, links=links)
    t0, t1 = session.time_range()
    return score(det.events, session.labels(), t1 - t0, session.name), det


def summarize(results: list[SessionResult]) -> dict:
    tot = SessionResult("ALL", sum(r.duration_s for r in results))
    for r in results:
        tot.targets += r.targets
        tot.detected += r.detected
        tot.latencies += r.latencies
        tot.false_alarms += r.false_alarms
        tot.other_triggered += r.other_triggered
        tot.empty_s += r.empty_s
        tot.n_events += r.n_events
        tot.confusion.update(r.confusion)
        for c, (d, t) in r.by_class.items():
            tot.by_class[c][0] += d
            tot.by_class[c][1] += t
    out = tot.to_dict()
    out.pop("missed", None)
    acc = _classification_report(tot.confusion)
    out.update(acc)
    return out


def _classification_report(conf: Counter) -> dict:
    classes = [c for c in CLASSES if any(a == c for a, _ in conf)]
    recalls = []
    for c in classes:
        n = sum(v for (a, _), v in conf.items() if a == c)
        ok = conf.get((c, c), 0)
        if n:
            recalls.append(ok / n)
    return {"balanced_accuracy": _r(float(np.mean(recalls)) if recalls else math.nan)}


def build_dataset(sessions: list[Session], site: SiteConfig, links: str | None = None):
    """Run the detector on each session and label every detected event from ground truth.

    Returns (X, y, groups, rows) where groups is the session index (for leave-one-session-out).
    """
    X, y, groups, rows = [], [], [], []
    for gi, s in enumerate(sessions):
        det, _ = run_offline(site, s.iter_frames(site.detection.clock), links=links)
        labels = s.labels()
        for ev in det.events:
            f = event_features(ev)
            X.append(vectorize(f))
            y.append(match_label(ev, labels))
            groups.append(gi)
            rows.append({"session": s.name, "t_start": ev.t_start, "truth": y[-1], **f})
    return (np.array(X) if X else np.zeros((0, len(vectorize({})))), y, np.array(groups), rows)


def cross_validate(X: np.ndarray, y: list[str], groups: np.ndarray, kind: str = "softmax") -> dict:
    """Leave-one-session-out. Sessions with a class missing from training still count."""
    conf: Counter = Counter()
    y = np.array(y)
    for g in np.unique(groups):
        tr, te = groups != g, groups == g
        if len(set(y[tr])) < 2 or te.sum() == 0:
            continue
        model = train(X[tr], list(y[tr]), kind)
        for xi, yi in zip(X[te], y[te]):
            feats = dict(zip(FEATURE_NAMES, xi))
            pred, _, _ = model.classify(feats)
            conf[(yi, pred)] += 1
    rep = _classification_report(conf)
    rep["confusion"] = {f"{a}->{b}": n for (a, b), n in sorted(conf.items())}
    rep["n_events"] = int(sum(conf.values()))
    return rep
