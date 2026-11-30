"""csi-akron command line. Run `csi-akron <command> --help` for details."""

from __future__ import annotations

import argparse
import json
import math
import signal
import sys
import time
import webbrowser
from collections import Counter, defaultdict
from pathlib import Path

from . import __version__
from .config import SiteConfig, load_config

DEFAULT_CONFIG = Path("config/yard.toml")


def _site(args) -> SiteConfig:
    path = args.config
    if path is None and DEFAULT_CONFIG.exists():
        path = DEFAULT_CONFIG
    if path is None:
        print("note: no config/yard.toml - using the built-in demo yard (copy config/yard.example.toml)",
              file=sys.stderr)
    site = load_config(path)
    det = site.detection
    for name in ("z_on", "z_off", "fusion_k", "feature", "fusion", "ltf", "clock"):
        v = getattr(args, name, None)
        if v is not None:
            setattr(det, name, v)
    return site


def _scenario(spec: str | None, site: SiteConfig, seed: int | None, duration: float | None):
    from .sim import demo_scenario, load_scenario, random_scenario

    if spec in (None, "demo"):
        sc = demo_scenario()
    elif spec == "random":
        sc = random_scenario(site, seed if seed is not None else 0, duration or 600.0)
    else:
        sc = load_scenario(spec)
    if seed is not None:
        sc.seed = seed
    if duration is not None:
        sc.duration_s = duration
    return sc


def _parse_tags(s: str | None) -> dict:
    if not s:
        return {}
    out = {}
    for part in s.split(","):
        if part.strip():
            k, _, v = part.partition("=")
            out[k.strip()] = v.strip()
    return out


def _model(path):
    from .classify import load_model

    return load_model(path)


# ---------------------------------------------------------------------------
def cmd_live(args) -> int:
    from .ingest import ReplaySource, SerialSource, SimSource, UdpSource
    from .live import Pipeline
    from .server import DashboardServer

    site = _site(args)
    pipe = Pipeline(site, classifier=_model(args.model), record_root=args.sessions, links=args.links)
    if args.sim is not None:
        pipe.add_source(SimSource(pipe.emit, site, _scenario(args.sim, site, args.seed, args.duration),
                                  speed=args.speed, loop=not args.once))
    if args.replay:
        pipe.add_source(ReplaySource(pipe.emit, args.replay, speed=args.speed, loop=not args.once))
    for port in args.serial or []:
        pipe.add_source(SerialSource(pipe.emit, port))
    if args.udp or not (args.sim is not None or args.replay or args.serial):
        pipe.add_source(UdpSource(pipe.emit, port=args.udp_port))
    pipe.start()
    if args.record:
        print(f"recording to {pipe.start_recording(args.record, _parse_tags(args.tags), args.notes or '')}")
    server = None
    if not args.headless:
        server = DashboardServer(pipe, host=args.host, port=args.port, protocols_dir=args.protocols)
        server.start()
        print(f"dashboard: {server.url}")
        if args.host not in ("127.0.0.1", "localhost"):
            print("warning: dashboard is reachable from the network and has no authentication", file=sys.stderr)
        if args.open:
            webbrowser.open(server.url)
    print("sources: " + ", ".join(s.label for s in pipe.sources) + "   (Ctrl-C to stop)")

    stop = {"now": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(now=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    t_end = time.time() + args.for_s if args.for_s else None
    last_print = 0.0
    try:
        while not stop["now"]:
            time.sleep(0.25)
            if t_end and time.time() >= t_end:
                break
            if args.once and pipe.sources and all(getattr(s, "done", False) for s in pipe.sources):
                time.sleep(1.0)
                break
            if args.headless and time.time() - last_print > 5:
                last_print = time.time()
                det = pipe.detector
                print(f"{time.strftime('%H:%M:%S')} frames={pipe.n_frames} links={len(det.links)} "
                      f"fused={det.fused:.1f} {'DETECTING' if det.active else 'quiet'} events={len(det.events)}")
    finally:
        path = pipe.stop_recording()
        if path:
            print(f"saved {path}")
        pipe.stop()
        if server:
            server.stop()
    return 0


def cmd_record(args) -> int:
    args.headless = not args.dashboard
    args.record = args.name
    return cmd_live(args)


def cmd_nodes(args) -> int:
    from .nodecfg import discover

    print(f"listening {args.timeout:.0f} s for node announces on UDP {args.port} ...")
    found = discover(args.timeout, args.port)
    if not found:
        print("no nodes heard. Check that nodes are associated (LED double blip), on the same subnet, and "
              "that `csi-akron live` isn't the only listener on this port.")
        return 1
    cols = ["id", "name", "mac", "mode", "band", "ch", "ap_rssi", "sound_hz", "ping_hz", "frames", "dropped", "sub", "fw"]
    print("ip".ljust(16) + "".join(c.ljust(10) for c in cols))
    for ip, h in sorted(found.items()):
        print(ip.ljust(16) + "".join(str(h.get(c, "")).ljust(10) for c in cols))
    return 0


def cmd_node(args) -> int:
    from .nodecfg import command

    res = command(args.target, " ".join(args.line))
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


def cmd_provision(args) -> int:
    from .nodecfg import provision

    settings = {}
    for kv in args.settings:
        k, sep, v = kv.partition("=")
        if not sep:
            raise SystemExit(f"expected key=value, got {kv!r}")
        settings[k] = v
    for line, res in provision(args.target, settings, reboot=not args.no_reboot):
        print(f"{line:40s} -> {'ok' if res.get('ok') else res}")
    return 0


def cmd_simulate(args) -> int:
    from .sim import random_scenario
    from .store import SessionWriter

    site = _site(args)
    if args.udp:
        from .emulate import emulate_udp

        host, _, port = args.udp.partition(":")
        sc = _scenario(args.scenario, site, args.seed, args.duration)
        print(f"emulating {len(site.nodes)} nodes over UDP to {host}:{port or 5566} for {sc.duration_s:.0f} s")
        emulate_udp(site, sc, host, int(port or 5566), speed=args.speed)
        return 0
    from .sim import Simulator

    out_root = Path(args.out)
    n = args.count
    for i in range(n):
        if args.scenario == "random" or n > 1:
            sc = random_scenario(site, (args.seed or 0) + i, args.duration or 600.0)
        else:
            sc = _scenario(args.scenario, site, args.seed, args.duration)
        sim = Simulator(site, sc)
        t0 = time.time() - sc.duration_s if args.t0 is None else args.t0
        w = SessionWriter(out_root, f"sim-{sc.name}", {"tags": {"sim": True, "scenario": sc.name, "wind": sc.wind,
                                                                 "seed": sc.seed, "mode": sc.mode},
                                                        "site": site.to_dict(), "scenario": _dc(sc)})
        for ev in sim.label_events(t0=t0):
            w.write_event(ev)
        nfr = 0
        for f in sim.frames(t0=t0):
            w.write_frame(f)
            nfr += 1
        w.close()
        print(f"{w.dir}  ({nfr} frames, {sc.duration_s:.0f} s, wind {sc.wind:.2f}, {len(sc.actors)} actors)")
    return 0


def _dc(obj):
    from dataclasses import asdict

    return asdict(obj)


def cmd_inspect(args) -> int:
    from .clock import ClockRecovery, CrossCheck
    from .layout import layout_signature
    from .links import LinkKey
    from .store import Session
    from .wire import RX_FORMATS

    s = Session.open(args.session)
    per = defaultdict(lambda: {"n": 0, "layouts": Counter(), "rssi": [], "t": [], "fwi": 0, "seq": [], "nf": []})
    rec = ClockRecovery()
    xc_fit, xc_arr = CrossCheck(), CrossCheck()
    for f in s.iter_frames(clock="arrival"):
        xc_arr.push(f)
        rec.push(f)
        xc_fit.push(f)
        d = per[str(LinkKey.from_frame(f))]
        d["n"] += 1
        d["layouts"][layout_signature(f)] += 1
        d["rssi"].append(f.rssi)
        d["nf"].append(f.noise_floor)
        d["t"].append(f.host_ts)
        d["fwi"] += f.first_word_invalid
        d["seq"].append(f.tx_seq)
    t0, t1 = s.time_range()
    print(f"session {s.name}: {t1 - t0:.1f} s, {sum(d['n'] for d in per.values())} frames, {len(per)} links")
    print(f"tags: {s.meta.get('tags', {})}")
    for k in sorted(per):
        d = per[k]
        span = max(d["t"]) - min(d["t"]) if len(d["t"]) > 1 else 0
        rate = (d["n"] - 1) / span if span else 0
        seq = sorted(set(d["seq"]))
        loss = ""
        if k.startswith("N") and len(seq) > 1:
            loss = f" sounding loss {100 * (1 - len(seq) / (seq[-1] - seq[0] + 1)):.1f}%"
        rs = sorted(d["rssi"])
        print(f"\n{k}: {d['n']} frames, {rate:.1f} Hz, RSSI median {rs[len(rs) // 2]} dBm "
              f"(range {rs[0]}..{rs[-1]}), noise floor {sorted(d['nf'])[len(d['nf']) // 2]} dBm, "
              f"first_word_invalid {100 * d['fwi'] / d['n']:.0f}%{loss}")
        for sig, c in d["layouts"].most_common(6):
            print(f"    {c:7d} x {sig}")
    _print_clock(rec, xc_fit, xc_arr)
    labs = s.labels()
    if labs:
        print("\nlabels:")
        for lb in labs:
            print(f"  {lb.t0 - t0:8.1f} .. {lb.t1 - t0:8.1f}  {lb.label:14s} {lb.note}")
    return 0


def _print_clock(rec, xc_fit, xc_arr) -> None:
    print("\nclock (host time recovered from each node's µs counter; delay = arrival - recovered):")
    for node, c in rec.summary().items():
        zero = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(c["zero_ts"]))
                if math.isfinite(c["zero_ts"]) else "-")
        print(f"  N{node}: offset: counter zero at {zero}, drift {_f(c['drift_ppm'], 1)} ppm, "
              f"fit residual {_f(c['fit_resid_ms'])} ms, delay p50 {_f(c['delay_p50_ms'], 1)} / "
              f"p95 {_f(c['delay_p95_ms'], 1)} ms, unfitted {100 * c['unfitted'] / max(c['frames'], 1):.1f}%, "
              f"{c['wraps']} wraps, {c['resets']} resets, {c['reordered']} reordered")
    arr = xc_arr.summary()
    fit = xc_fit.summary()
    if fit:
        print("cross-check (one sounding heard by two receivers; recovered vs arrival time difference):")
        for (a, b), r in fit.items():
            ra = arr.get((a, b), {})
            print(f"  N{a}/N{b}: {r['n']} soundings, recovered median {r['median_ms']:+.2f} ms "
                  f"p95 |dt| {r['p95_abs_ms']:.2f} ms; arrival p95 |dt| {_f(ra.get('p95_abs_ms'))} ms")


def cmd_analyze(args) -> int:
    from .evaluate import evaluate_session
    from .store import Session, find_sessions

    site = _site(args)
    model = _model(args.model)
    results = []
    for root in args.sessions:
        for sd in find_sessions(root):
            s = Session.open(sd)
            res, det = evaluate_session(s, site, classifier=model, links=args.links)
            results.append(res)
            t0 = s.time_range()[0]
            print(f"\n== {s.name}  ({res.duration_s:.0f} s, links={args.links or site.detection.links})")
            for ev in det.events:
                d = ev.to_dict()
                loc = f"({d['loc'][0]:.1f},{d['loc'][1]:.1f})" if d["loc"] else "-"
                print(f"  #{d['id']:<3d} {d['t_start'] - t0:8.1f}s  {d['duration_s']:5.1f}s  peak z {d['peak_z']:5.1f}  "
                      f"{(d['label'] or '?'):7s} {d['confidence']:.2f}  at {loc}  links {','.join(d['links_active'])}")
            print("  metrics: " + json.dumps(res.to_dict()))
            if args.write:
                with (s.dir / "detections.offline.jsonl").open("w") as fh:
                    for ev in det.events:
                        fh.write(json.dumps(ev.to_dict(), default=str) + "\n")
                (s.dir / "metrics.json").write_text(json.dumps(res.to_dict(), indent=2))
    if len(results) > 1:
        from .evaluate import summarize

        print("\n== summary\n" + json.dumps(summarize(results), indent=2))
    return 0


def cmd_evaluate(args) -> int:
    """Compare link families (or any link specs) on the same sessions."""
    from .evaluate import evaluate_session, summarize
    from .store import Session, find_sessions

    site = _site(args)
    model = _model(args.model)
    sessions = [Session.open(sd) for root in args.sessions for sd in find_sessions(root)]
    if not sessions:
        print("no sessions found")
        return 1
    rows = []
    for spec in args.compare.split(";"):
        res = [evaluate_session(s, site, classifier=model, links=spec)[0] for s in sessions]
        summ = summarize(res)
        rows.append((spec, summ))
    hdr = f"{'links':24s} {'recall':>7s} {'person':>7s} {'animal':>7s} {'FA/h':>7s} {'latency':>8s} {'bal.acc':>8s}"
    print(f"{len(sessions)} session(s)\n" + hdr + "\n" + "-" * len(hdr))
    for spec, s in rows:
        rc = s["recall_by_class"]
        print(f"{spec:24s} {_f(s['recall']):>7s} {_f(rc.get('person')):>7s} {_f(rc.get('animal')):>7s} "
              f"{_f(s['fa_per_hour'], 1):>7s} {_f(s['median_latency_s'], 1):>8s} {_f(s['balanced_accuracy']):>8s}")
    if args.json:
        Path(args.json).write_text(json.dumps({spec: s for spec, s in rows}, indent=2))
    return 0


def _f(v, nd=2) -> str:
    return "–" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.{nd}f}"


def cmd_train(args) -> int:
    from .classify import train
    from .evaluate import build_dataset, cross_validate
    from .store import Session, find_sessions

    site = _site(args)
    sessions = [Session.open(sd) for root in args.sessions for sd in find_sessions(root)]
    X, y, groups, rows = build_dataset(sessions, site, links=args.links)
    if len(y) == 0:
        print("no detected events to train on")
        return 1
    print(f"{len(y)} events from {len(sessions)} session(s): {dict(Counter(y))}")
    if len(set(y)) < 2:
        print("need at least two classes (e.g. person and animal, or person and none)")
        return 1
    if args.cv and len(sessions) > 1:
        rep = cross_validate(X, y, groups, args.kind)
        print("leave-one-session-out: " + json.dumps(rep))
    model = train(X, y, args.kind)
    model.save(args.out)
    print(f"saved {args.kind} model to {args.out}")
    if args.dataset:
        import csv

        with open(args.dataset, "w", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=list(rows[0]))
            wr.writeheader()
            wr.writerows(rows)
        print(f"wrote event table to {args.dataset}")
    return 0


def cmd_plot(args) -> int:
    from .plots import plot_session

    site = _site(args)
    for p in plot_session(args.session, site, args.out, classifier=_model(args.model), links=args.links):
        print(p)
    return 0


def cmd_protocols(args) -> int:
    from .protocols import list_protocols, load_protocol

    if args.show:
        pr = load_protocol(args.show)
        print(f"{pr.name}: {pr.description}\n{len(pr.steps)} steps, {pr.total_s / 60:.1f} min of timed steps")
        for i, st in enumerate(pr.steps, 1):
            dur = f"{st.duration_s:.0f}s" if st.duration_s else "manual"
            print(f"{i:3d}. [{dur:>6s}] {st.name:40s} label={st.label or '-':8s} {st.instructions}")
        return 0
    for p in list_protocols(args.dir):
        if "error" in p:
            print(f"{p['file']}: ERROR {p['error']}")
        else:
            print(f"{p['file']:24s} {p['name']:32s} {p['steps']:3d} steps  {p['total_s'] / 60:5.1f} min  {p['description']}")
    return 0


# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="csi-akron", description="Wi-Fi CSI yard sensing experiments")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, detection=True):
        p.add_argument("--config", help="site TOML (default: config/yard.toml, else the built-in demo yard)")
        if detection:
            p.add_argument("--links", help="links used for detection: all | router | peer | 'N1->N2,N2->N1'")
            p.add_argument("--model", help="trained classifier (.json softmax or .pkl forest)")
            p.add_argument("--z-on", dest="z_on", type=float)
            p.add_argument("--z-off", dest="z_off", type=float)
            p.add_argument("--fusion-k", dest="fusion_k", type=int)
            p.add_argument("--feature", choices=["var", "decorr", "pca", "combo"])
            p.add_argument("--clock", choices=["fit", "arrival"],
                           help="frame times: fit = recovered from each node's µs counter (default), "
                                "arrival = when the datagram reached the host")

    def live_opts(p):
        common(p)
        p.add_argument("--udp", action="store_true", help="receive from nodes on the LAN (default if no other source)")
        p.add_argument("--udp-port", type=int, default=5566)
        p.add_argument("--serial", action="append", metavar="PORT", help="read a node over USB (repeatable)")
        p.add_argument("--sim", nargs="?", const="demo", metavar="SCENARIO", help="simulated nodes: demo | random | file.toml")
        p.add_argument("--replay", metavar="SESSION", help="replay a recorded session")
        p.add_argument("--speed", type=float, default=1.0, help="sim/replay speed (0 = as fast as possible)")
        p.add_argument("--once", action="store_true", help="don't loop sim/replay; exit when done")
        p.add_argument("--seed", type=int)
        p.add_argument("--duration", type=float)
        p.add_argument("--sessions", default="sessions", help="where recordings go")
        p.add_argument("--protocols", default="protocols")
        p.add_argument("--tags", help="session tags, e.g. band=2g,height=1.0,layout=A")
        p.add_argument("--notes")
        p.add_argument("--host", default="127.0.0.1", help="dashboard bind address (0.0.0.0 to use a phone on the LAN)")
        p.add_argument("--port", type=int, default=8787)
        p.add_argument("--open", action="store_true", help="open the dashboard in a browser")
        p.add_argument("--for", dest="for_s", type=float, help="stop after this many seconds")

    p = sub.add_parser("live", help="live dashboard (nodes over UDP/serial, or --sim / --replay)")
    live_opts(p)
    p.add_argument("--record", metavar="NAME", help="start recording immediately")
    p.add_argument("--headless", action="store_true", help="no dashboard, print status lines")
    p.set_defaults(func=cmd_live)

    p = sub.add_parser("record", help="record a session (headless unless --dashboard)")
    p.add_argument("name")
    live_opts(p)
    p.add_argument("--dashboard", action="store_true")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("nodes", help="discover nodes announcing on the LAN")
    p.add_argument("--timeout", type=float, default=5.0)
    p.add_argument("--port", type=int, default=5566)
    p.set_defaults(func=cmd_nodes)

    p = sub.add_parser("node", help="send one command to a node: csi-akron node /dev/cu.usbmodem101 status")
    p.add_argument("target", help="serial port (/dev/cu.usbmodem*) or node IP")
    p.add_argument("line", nargs="+", help="command, e.g. status | get | set sound_hz 100 | save | reboot")
    p.set_defaults(func=cmd_node)

    p = sub.add_parser("provision", help="set keys, save and reboot: csi-akron provision PORT id=1 ssid=Net pass=...")
    p.add_argument("target")
    p.add_argument("settings", nargs="+", metavar="key=value")
    p.add_argument("--no-reboot", action="store_true")
    p.set_defaults(func=cmd_provision)

    p = sub.add_parser("simulate", help="write simulated sessions (or emulate nodes over UDP)")
    common(p, detection=False)
    p.add_argument("--scenario", default="demo", help="demo | random | scenarios/x.toml")
    p.add_argument("--out", default="sessions/sim")
    p.add_argument("--count", type=int, default=1, help="number of random sessions")
    p.add_argument("--seed", type=int)
    p.add_argument("--duration", type=float)
    p.add_argument("--t0", type=float, help="timestamp of the first frame (default: now - duration)")
    p.add_argument("--udp", metavar="HOST:PORT", help="send to a live listener in real time instead of writing")
    p.add_argument("--speed", type=float, default=1.0)
    p.set_defaults(func=cmd_simulate)

    p = sub.add_parser("inspect", help="per-link rates, loss, RSSI and CSI layouts of a session")
    p.add_argument("session")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("analyze", help="run the detector offline and score it against labels")
    common(p)
    p.add_argument("sessions", nargs="+", help="session dirs or a folder of sessions")
    p.add_argument("--write", action="store_true", help="save detections.offline.jsonl and metrics.json")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("evaluate", help="compare link sets on the same sessions")
    common(p)
    p.add_argument("sessions", nargs="+")
    p.add_argument("--compare", default="all;peer;router", help="';'-separated link specs")
    p.add_argument("--json", help="write results to this file")
    p.set_defaults(func=cmd_evaluate)

    p = sub.add_parser("train", help="train a person/animal/none classifier from labeled sessions")
    common(p)
    p.add_argument("sessions", nargs="+")
    p.add_argument("--out", default="model.json")
    p.add_argument("--kind", choices=["softmax", "forest"], default="softmax")
    p.add_argument("--cv", action="store_true", help="report leave-one-session-out accuracy")
    p.add_argument("--dataset", help="also write the event feature table (CSV)")
    p.set_defaults(func=cmd_train)

    p = sub.add_parser("plot", help="PNG figures for a session")
    common(p)
    p.add_argument("session")
    p.add_argument("--out")
    p.set_defaults(func=cmd_plot)

    p = sub.add_parser("protocols", help="list experiment protocols (or --show one)")
    p.add_argument("--dir", default="protocols")
    p.add_argument("--show", metavar="FILE")
    p.set_defaults(func=cmd_protocols)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except (OSError, ValueError, TimeoutError, RuntimeError) as e:  # OSError covers serial errors
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
