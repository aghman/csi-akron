from dataclasses import replace

import pytest

from csiakron.links import LinkKey, link_matches, select_links
from csiakron.store import Session, SessionWriter, labels_from_events
from csiakron.wire import SRC_AP, SRC_OTHER, SRC_PEER, Frame


def test_linkkey():
    k = LinkKey.parse("N2->N1")
    assert (k.tx, k.rx, k.family, k.tx_node) == ("N2", 1, "peer", 2)
    assert str(LinkKey.parse(" r -> n3 ")) == "R->N3"
    assert LinkKey.parse("N1->N2").pair == LinkKey.parse("N2->N1").pair
    with pytest.raises(ValueError):
        LinkKey.parse("N1-N2")
    f = Frame(3, SRC_AP, 0, 0, b"\0" * 6, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, b"")
    assert str(LinkKey.from_frame(f)) == "R->N3"
    f.src_kind, f.tx_node = SRC_PEER, 2
    assert str(LinkKey.from_frame(f)) == "N2->N3"
    f.src_kind = SRC_OTHER
    assert LinkKey.from_frame(f).family == "other"


def test_link_selection():
    keys = [LinkKey.parse(s) for s in ("R->N1", "N1->N2", "N2->N1", "R->N2")]
    assert [str(k) for k in select_links(keys, "router")] == ["R->N1", "R->N2"]
    assert len(select_links(keys, "all")) == 4
    assert [str(k) for k in select_links(keys, "peer,R->N1")] == ["R->N1", "N1->N2", "N2->N1"]
    assert link_matches(LinkKey.parse("N2->N1"), ["N2->N1"])


def test_labels_pairing():
    ev = [
        {"t": 1, "kind": "label", "label": "person", "state": "start", "actor": "a"},
        {"t": 2, "kind": "label", "label": "person", "state": "start", "actor": "b"},
        {"t": 3, "kind": "label", "label": "person", "state": "stop", "actor": "a"},
        {"t": 5, "kind": "label", "label": "person", "state": "stop", "actor": "b"},
        {"t": 6, "kind": "label", "label": "animal", "state": "start", "note": "dog"},
        {"kind": "interval", "label": "other", "t0": 7, "t1": 8},
    ]
    labs = labels_from_events(ev, end_time=10)
    got = [(lb.label, lb.t0, lb.t1) for lb in labs]
    assert ("person", 1, 3) in got and ("person", 2, 5) in got
    assert ("animal", 6, 10) in got and ("other", 7, 8) in got


def test_session_roundtrip(tmp_path):
    from csiakron.config import default_config
    from csiakron.sim import Scenario, Simulator

    site = default_config()
    sim = Simulator(site, Scenario(duration_s=3, seed=1))
    w = SessionWriter(tmp_path, "unit test", {"tags": {"x": 1}})
    frames = list(sim.frames(t0=100.0))
    for f in frames:
        w.write_frame(f)
    w.write_event({"t": 100.5, "kind": "label", "label": "person", "state": "start"})
    w.close()
    s = Session.open(w.dir)
    back = list(s.iter_frames(clock="arrival"))
    assert len(back) == len(frames) and back[10] == frames[10]
    fit = list(s.iter_frames())  # default: clock recovered; the recorded time is kept as arrival_ts
    assert [f.arrival_ts for f in fit] == [f.host_ts for f in frames]
    assert s.meta["tags"] == {"x": 1} and s.meta["n_frames"] == len(frames)
    t0, t1 = s.time_range()
    assert t0 == frames[0].host_ts and t1 == frames[-1].host_ts
    links = s.load_links()
    assert len(links) == 9
    ld = links[LinkKey.parse("N1->N2")]
    assert ld.csi.shape[1] == 52 and 40 < ld.rate_hz < 60
    assert s.labels()[0].label == "person"
    # a truncated tail (crash mid-write) is tolerated
    with (w.dir / "frames.bin").open("ab") as fh:
        fh.write(b"\x00\x01\x02")
    assert len(list(Session.open(w.dir).iter_frames())) == len(frames)
    # a clock-recovered frame is recorded with its arrival time (store raw)
    w2 = SessionWriter(tmp_path / "rerecord", "rerecord", exact_dir=True)
    w2.write_frame(replace(fit[10], host_ts=fit[10].arrival_ts - 0.5))
    w2.close()
    assert next(Session.open(w2.dir).iter_frames(clock="arrival")).host_ts == frames[10].host_ts
