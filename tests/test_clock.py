"""Clock recovery (clock.py): unit cases on synthetic streams, then a simulated session whose frames
arrive the way the firmware's batching and a jittery Wi-Fi uplink deliver them."""

from collections import defaultdict
from dataclasses import replace

import numpy as np
import pytest

from csiakron.clock import ClockParams, ClockRecovery, CrossCheck, recover
from csiakron.detect import Detector, run_offline
from csiakron.live import Pipeline
from csiakron.sim import ActorSpec, Scenario, Simulator
from csiakron.store import Session, SessionWriter, labels_from_events
from csiakron.wire import SRC_PEER, Frame

T0 = 1000.0
_BASE = Frame(1, SRC_PEER, 2, 0, b"\0" * 6, -50, -95, 6, 0, 2, 0, 64, 0, 0, 0, b"")


def _stream(true_t, node_s, node=1, frame_no=None, counter0_us=0):
    """Frames whose host_ts is still the true time; rx_ts_us counts node time from counter0_us."""
    out = []
    for i, (t, s) in enumerate(zip(true_t, node_s)):
        out.append(replace(_BASE, rx_node=node, tx_seq=i, frame_no=i if frame_no is None else frame_no[i],
                           rx_ts_us=(counter0_us + round(s * 1e6)) & 0xFFFFFFFF, host_ts=float(t)))
    return out


def _uplink(frames, rng, batch_n=4, batch_s=0.040, base_s=0.003, jitter_s=0.008, stall_p=0.002, stall_s=0.15):
    """Arrival order and times as the firmware's batching and a jittery uplink would produce them.

    Per node, frames are batched (sent when 4 are queued or 40 ms after the first) and each batch
    arrives base_s + Exp(jitter_s) later, occasionally stalled by stall_s; a node's batches stay in
    order. Input frames carry the true time in host_ts. Returns (frames with host_ts = arrival, in
    arrival order; their true times).
    """
    out, pend, first, last_arr = [], defaultdict(list), {}, defaultdict(float)

    def flush(n, t_send):
        delay = base_s + rng.exponential(jitter_s) + (stall_s if rng.random() < stall_p else 0.0)
        arr = max(t_send + delay, last_arr[n])
        last_arr[n] = arr
        out.extend((arr, f) for f in pend[n])
        pend[n] = []

    for f in frames:
        n, t = f.rx_node, f.host_ts
        if pend[n] and t - first[n] >= batch_s:
            flush(n, first[n] + batch_s)
        if not pend[n]:
            first[n] = t
        pend[n].append(f)
        if len(pend[n]) >= batch_n:
            flush(n, t)
    for n in list(pend):
        if pend[n]:
            flush(n, first[n] + batch_s)
    out.sort(key=lambda p: p[0])
    return [replace(f, host_ts=a) for a, f in out], np.array([f.host_ts for _, f in out])


def _errors(frames, true_t, fitted_only=True):
    t = np.array([f.host_ts for f in frames])
    ok = np.array([f.clock_fit for f in frames]) if fitted_only else np.ones(len(frames), bool)
    return (t - true_t)[ok]


def _spread_p95(e):
    return float(np.percentile(np.abs(e - np.median(e)), 95))


# -- unit cases ----------------------------------------------------------------

def test_constant_delay_is_recovered_exactly():
    t = T0 + np.arange(1500) / 50
    frames = _stream(t, t - T0, counter0_us=123_456_789)
    out = list(recover(replace(f, host_ts=f.host_ts + 0.005) for f in frames))
    err = np.array([f.host_ts for f in out]) - t
    assert np.allclose(err, 0.005, atol=2e-6)          # the constant delay is the lower envelope
    assert all(f.arrival_ts == pytest.approx(ti + 0.005) for f, ti in zip(out, t))
    assert not out[0].clock_fit and out[-1].clock_fit   # 10 s warm-up, then fitted


def test_counter_wrap_is_unwrapped():
    t = T0 + np.arange(3000) / 50                       # 60 s; the 32-bit counter wraps 3 s in
    rec = ClockRecovery()
    out = [rec.push(replace(f, host_ts=f.host_ts + 0.004))
           for f in _stream(t, t - T0, counter0_us=(1 << 32) - 3_000_000)]
    s = rec.summary()[1]
    assert s["wraps"] == 1 and s["resets"] == 0 and s["epochs"] == 1
    assert np.allclose([f.host_ts for f in out], t + 0.004, atol=2e-6)


def test_reboot_restarts_the_fit():
    t1 = T0 + np.arange(1000) / 50                      # 20 s, then the node reboots: 4 s of silence,
    t2 = t1[-1] + 4.0 + np.arange(1000) / 50            # then its counter and frame_no restart
    frames = _stream(t1, t1 - T0, counter0_us=2_000_000_000)
    frames += _stream(t2, 2.5 + (t2 - t2[0]), counter0_us=0)
    resets = []
    rec = ClockRecovery(on_reset=lambda node, at: resets.append((node, at)))
    out = [rec.push(replace(f, host_ts=f.host_ts + 0.006)) for f in frames]
    assert rec.summary()[1]["resets"] == 1 and resets == [(1, pytest.approx(t2[0] + 0.006))]
    ts = np.array([f.host_ts for f in out])
    assert np.all(np.diff(ts) > 0)
    assert np.allclose(ts - np.concatenate([t1, t2]), 0.006, atol=2e-6)
    assert not out[1000].clock_fit and out[-1].clock_fit  # warm-up again after the reset


def test_reboot_is_detected_from_the_counter_alone():
    # frame_no keeps counting (as if numbering were global); the counter jumps to an unrelated value
    t1 = T0 + np.arange(500) / 50
    t2 = t1[-1] + 5.0 + np.arange(500) / 50
    frames = _stream(t1, t1 - T0, counter0_us=1_000_000_000)
    frames += _stream(t2, t2 - t2[0], counter0_us=3_000_000_000, frame_no=list(range(500, 1000)))
    rec = ClockRecovery()
    for f in frames:
        rec.push(f)
    assert rec.summary()[1]["resets"] == 1


def test_exponential_jitter_and_batching():
    rng = np.random.default_rng(5)
    t = T0 + np.sort(rng.uniform(0, 120, 120 * 150))    # one node, ~150 frames/s
    arrived, true_t = _uplink(_stream(t, t - T0, counter0_us=777), rng)
    out = list(recover(arrived))
    e_fit = _errors(out, true_t)
    e_arr = np.array([f.arrival_ts for f in out]) - true_t
    assert _spread_p95(e_fit) < 2e-3                     # WP 1.1: within ±2 ms (p95)
    assert 0.003 <= np.median(e_fit) < 0.004             # what remains is the base latency (3 ms)
    assert _spread_p95(e_arr) > 10e-3                    # arrival time: tens of ms


def test_drift_of_50_ppm_is_tracked():
    rng = np.random.default_rng(6)
    t = T0 + np.sort(rng.uniform(0, 600, 600 * 100))
    node_s = (t - T0) * (1 - 50e-6)                      # node crystal 50 ppm slow
    arrived, true_t = _uplink(_stream(t, node_s, counter0_us=10_000_000), rng)
    rec = ClockRecovery()
    out = [rec.push(f) for f in arrived]
    assert rec.summary()[1]["drift_ppm"] == pytest.approx(50, abs=5)
    late = true_t > T0 + 60
    e = (np.array([f.host_ts for f in out]) - true_t)[late]
    assert _spread_p95(e) < 2e-3                         # 50 ppm over 600 s would be 30 ms untracked


def test_reordered_datagram_is_mapped_not_fitted():
    t = T0 + np.arange(1500) / 50
    frames = [replace(f, host_ts=f.host_ts + 0.010) for f in _stream(t, t - T0, counter0_us=5_000_000)]
    frames[1000:1008] = frames[1004:1008] + frames[1000:1004]  # second batch overtook the first
    for f in frames[1000:1008]:                                  # both arrive once all 8 were received
        f.host_ts = T0 + 1007 / 50 + 0.010
    rec = ClockRecovery()
    out = [rec.push(f) for f in frames]
    s = rec.summary()[1]
    assert s["reordered"] == 4 and s["resets"] == 0
    late = out[1004:1008]                                # the overtaken frames keep their own times
    assert [f.host_ts for f in late] == pytest.approx([T0 + i / 50 + 0.010 for i in range(1000, 1004)], abs=1e-4)


def test_recovery_is_idempotent_and_clamped_to_arrival():
    rng = np.random.default_rng(8)
    t = T0 + np.arange(2000) / 50
    arrived, _ = _uplink(_stream(t, t - T0), rng)
    once = list(recover(arrived))
    assert all(f.host_ts <= f.arrival_ts for f in once)
    twice = list(recover(replace(f) for f in once))      # arrival_ts is reused, not host_ts
    assert [f.host_ts for f in twice] == [f.host_ts for f in once]


def test_cross_check_pairs_soundings():
    xc = CrossCheck()
    for rx, dt in ((1, 0.0), (2, 0.0004), (3, -0.0002)):
        xc.push(replace(_BASE, rx_node=rx, tx_node=4, tx_seq=7, host_ts=T0 + dt))
    s = xc.summary()
    assert set(s) == {(1, 2), (1, 3), (2, 3)}
    assert s[(1, 2)]["median_ms"] == pytest.approx(0.4) and s[(2, 3)]["median_ms"] == pytest.approx(-0.6)


def test_params_are_respected():
    t = T0 + np.arange(1000) / 50
    out = list(recover(_stream(t, t - T0), ClockParams(min_fit_s=4.0)))
    assert not out[150].clock_fit and out[300].clock_fit


# -- a simulated session with a realistic uplink -----------------------------------

@pytest.fixture(scope="module")
def jittered(tmp_path_factory, site_module):
    site = site_module
    dur = 100.0
    sc = Scenario(duration_s=dur, seed=2, wind=0.05, actors=[ActorSpec("person", 50.0, [[-1.5, 7.0], [21.5, 7.0]])])
    sim = Simulator(site, sc)
    ideal = list(sim.frames(t0=T0))
    arrived, true_t = _uplink(ideal, np.random.default_rng(7))
    w = SessionWriter(tmp_path_factory.mktemp("sessions"), "jittered uplink", {"site": site.to_dict()})
    for f in arrived:
        w.write_frame(f)
    for ev in sim.label_events(t0=T0):
        w.write_event(ev)
    w.close()
    return {"site": site, "ideal": ideal, "true_t": true_t, "dir": w.dir,
            "labels": labels_from_events(sim.label_events(t0=T0), end_time=T0 + dur)}


@pytest.fixture(scope="module")
def site_module():
    from csiakron.config import default_config

    return default_config()


class _BandRecorder(Detector):
    def __init__(self, site):
        super().__init__(site)
        self.bands = defaultdict(list)

    def _update_link(self, ls, f):
        super()._update_link(ls, f)
        self.bands[str(ls.key)].append((f.t, np.asarray(f.bands)))


def _mean_bands(site, frames, t_a, t_b):
    det = _BandRecorder(site)
    for f in frames:
        det.push(f)
    return {k: np.mean([b for t, b in v if t_a <= t <= t_b], axis=0) for k, v in det.bands.items()}


def test_session_times_are_recovered(jittered):
    s = Session.open(jittered["dir"])
    recorded = list(s.iter_frames(clock="arrival"))
    fit = list(s.iter_frames())
    true_t = jittered["true_t"]
    assert [f.host_ts for f in recorded] == [f.arrival_ts for f in fit]   # frames.bin keeps arrival times
    e_fit = _errors(fit, true_t)
    e_arr = np.array([f.host_ts for f in recorded]) - true_t
    assert _spread_p95(e_fit) < 2e-3
    assert 0.003 <= np.median(e_fit) < 0.004
    assert _spread_p95(e_arr) > 10e-3
    xc_fit, xc_arr = CrossCheck(), CrossCheck()
    for f in fit:
        xc_fit.push(f)
    for f in recorded:
        xc_arr.push(f)
    assert all(r["p95_abs_ms"] < 1.0 for r in xc_fit.summary().values())
    assert all(r["p95_abs_ms"] > 10.0 for r in xc_arr.summary().values())
    with pytest.raises(ValueError):
        s.iter_frames(clock="ntp")


def test_band_features_match_the_ideal_clock(jittered):
    """Gap 1's effect on the gait-band features, and that clock recovery removes it.

    The reference is the ideal clock plus the constant the fit cannot remove (the uplink's base
    latency, ~3.1 ms here): band features depend on where frames fall in the 20 ms bins, so a pure
    constant shift alone moves one link by ~0.05.
    """
    site, s = jittered["site"], Session.open(jittered["dir"])
    person = next(lb for lb in jittered["labels"] if lb.label == "person")
    fit = list(s.iter_frames())
    bias = float(np.median(_errors(fit, jittered["true_t"])))
    ref = _mean_bands(site, [replace(f, host_ts=f.host_ts + bias) for f in jittered["ideal"]], person.t0, person.t1)
    got_fit = _mean_bands(site, fit, person.t0, person.t1)
    got_arr = _mean_bands(site, s.iter_frames(clock="arrival"), person.t0, person.t1)
    worst_fit = max(float(np.abs(got_fit[k] - ref[k]).max()) for k in ref)
    worst_arr = max(float(np.abs(got_arr[k] - ref[k]).max()) for k in ref)
    print(f"band fractions, worst link vs ideal clock: recovered {worst_fit:.4f}, arrival {worst_arr:.4f}")
    assert worst_fit < 0.02                              # measured ~0.006
    assert worst_fit < worst_arr / 3                     # arrival time: ~0.08


def test_live_and_offline_give_identical_events(jittered):
    site, s = jittered["site"], Session.open(jittered["dir"])
    offline, _ = run_offline(site, s.iter_frames())
    p = Pipeline(site, record_root=jittered["dir"] / "unused")
    for f in s.iter_frames(clock="arrival"):             # what a replay feeds the live pipeline
        p._handle("frame", f)
    live = p.detector.events
    assert live, "the person crossing should be detected"
    assert [e.to_dict() for e in live] == [e.to_dict() for e in offline.events[:len(live)]]
    assert set(p.state()["clock"]) == {"1", "2", "3"}


def test_inspect_reports_the_clock(jittered, capsys):
    from csiakron.cli import main

    assert main(["inspect", str(jittered["dir"])]) == 0
    out = capsys.readouterr().out
    assert "drift" in out and "fit residual" in out and "delay p50" in out
    assert "N1/N2:" in out and "arrival p95" in out
