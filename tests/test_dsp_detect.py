import math

import numpy as np

from csiakron.detect import run_offline
from csiakron.dsp import Conditioner, FeatureExtractor, Hysteresis, RobustBaseline
from csiakron.evaluate import score
from csiakron.sim import ActorSpec, Scenario, Simulator
from csiakron.store import labels_from_events


def test_conditioner_resamples_and_normalizes():
    c = Conditioner(fs=50)
    out = []
    for i in range(100):
        t = i / 100.0  # 100 Hz input -> 50 Hz grid
        s, gap = c.push(t, np.full(8, 5.0 + 1j * 0), -50)
        out += s
        assert not gap
    assert 48 <= len(out) <= 50
    assert np.allclose(out[5][1], 1.0)  # normalized by the packet mean
    s, gap = c.push(5.0, np.ones(8), -50)  # 4 s gap
    assert gap


def test_features_respond_to_motion():
    rng = np.random.default_rng(0)
    fx = FeatureExtractor(50, 1.0, 0.2, 2.56)
    quiet = [fx.push(i / 50, 1 + 0.01 * rng.standard_normal(16), -50) for i in range(200)]
    q = [f for f in quiet if f][-1]
    k = np.arange(16)
    moving = [fx.push((200 + i) / 50, 1 + 0.15 * np.sin(2 * np.pi * 3 * i / 50 + k) + 0.01 * rng.standard_normal(16), -50)
              for i in range(200)]
    m = [f for f in moving if f][-1]
    assert m.var > 5 * q.var and m.pca > 5 * q.pca
    assert m.bands[1] > 0.5  # 3 Hz motion lands in the 2-6 Hz band
    assert 2.0 < m.centroid < 4.5


def test_baseline_and_hysteresis():
    b = RobustBaseline(calib_n=20, mem_n=100, floor=0.05)
    for v in np.random.default_rng(1).normal(0, 0.1, 20):
        b.update(float(v))
    assert b.ready and abs(b.z(0.0)) < 1.5 and b.z(1.0) > 4
    h = Hysteresis(4, 2, 2, 3)
    seq = [5, 5, 3, 1, 1, 1, 1]
    assert [h.update(z) for z in seq] == [False, True, True, True, True, False, False]


def _run(site, actors, duration=100.0, wind=0.05, seed=2):
    sc = Scenario(duration_s=duration, seed=seed, wind=wind, actors=actors)
    sim = Simulator(site, sc)
    det, ticks = run_offline(site, sim.frames(t0=1000.0), keep_ticks=True)
    labels = labels_from_events(sim.label_events(t0=1000.0), end_time=1000 + duration)
    return det, labels, ticks


def test_empty_yard_has_no_detections(site):
    det, labels, ticks = _run(site, [], duration=120)
    assert det.events == []
    assert len(det.links) == 9 and all(ls.calibrated for ls in det.links.values())


def test_person_crossing_is_detected_and_localized(site):
    det, labels, _ = _run(site, [ActorSpec("person", 50.0, [[-1.5, 7.0], [21.5, 7.0]])])
    res = score(det.events, labels, 100.0)
    assert res.recall == 1.0 and res.false_alarms == 0
    ev = det.events[0]
    assert ev.label == "person"
    assert ev.loc is not None and 0 <= ev.loc[0] <= 20 and 0 <= ev.loc[1] <= 15
    assert set(ev.to_dict()["features"]) >= {"peak_z", "max_rssi_drop", "frac_links"}


def test_router_only_detector(site):
    sc = Scenario(duration_s=100, seed=2, wind=0.05, actors=[ActorSpec("person", 50.0, [[10.0, -0.2], [10.0, 14.0]])])
    det, ticks = run_offline(site, Simulator(site, sc).frames(t0=1000.0), links="router", keep_ticks=True)
    used = {k for tk in ticks for k in tk.link_z}
    assert used == {"R->N1", "R->N2", "R->N3"}
    for ev in det.events:
        assert all(name.startswith("R->") for name in ev.link_peak)
