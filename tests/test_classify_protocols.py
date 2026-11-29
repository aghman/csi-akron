import numpy as np

from csiakron.classify import FEATURE_NAMES, HeuristicClassifier, SoftmaxClassifier, load_model
from csiakron.protocols import ProtocolRunner, load_protocol


def test_softmax_learns_and_roundtrips(tmp_path):
    rng = np.random.default_rng(0)
    n = 60
    Xp = rng.normal(0, 1, (n, len(FEATURE_NAMES)))
    Xa = rng.normal(0, 1, (n, len(FEATURE_NAMES)))
    Xp[:, FEATURE_NAMES.index("max_var_ratio")] += 3
    Xa[:, FEATURE_NAMES.index("centroid_hz")] += 3
    Xa[0, 0] = np.nan  # missing values are imputed
    X = np.vstack([Xp, Xa])
    y = ["person"] * n + ["animal"] * n
    m = SoftmaxClassifier().fit(X, y)
    acc = np.mean([m.classify(dict(zip(FEATURE_NAMES, x)))[0] == t for x, t in zip(X, y)])
    assert acc > 0.9
    p = tmp_path / "m.json"
    m.save(p)
    m2 = load_model(p)
    assert np.allclose(m.predict_proba(X[:5]), m2.predict_proba(X[:5]))


def test_heuristic_outputs_probabilities():
    label, conf, probs = HeuristicClassifier().classify({"top2_var_ratio": 3.0, "max_rssi_drop": 6, "frac_links": 0.8,
                                                         "centroid_hz": 2.0, "duration_s": 5, "peak_z": 10})
    assert label == "person" and abs(sum(probs.values()) - 1) < 1e-9 and 0 < conf <= 1


def test_protocol_expand_and_run(tmp_path):
    p = tmp_path / "p.toml"
    p.write_text('''
name = "t"
[[steps]]
name = "settle"
label = "empty"
duration_s = 5
[[steps]]
name = "walk"
label = "person"
duration_s = 2
repeat = 2
rest_s = 3
[[steps]]
name = "manual"
''')
    pr = load_protocol(p)
    assert [s.name for s in pr.steps] == ["settle", "walk (1/2)", "Rest (1/2)", "walk (2/2)", "manual"]
    labels, markers = [], []
    r = ProtocolRunner(lambda lab, st, note="", **kw: labels.append((lab, st)), markers.append)
    r.load(p)
    r.start(now=0)
    for t in range(0, 30):
        r.tick(float(t))
    assert r.status(30)["step"] == "manual"  # waits for Next
    r.next(31)
    assert r.state == "done"
    assert labels == [("empty", "start"), ("empty", "stop"), ("person", "start"), ("person", "stop"),
                      ("empty", "start"), ("empty", "stop"), ("person", "start"), ("person", "stop")]
