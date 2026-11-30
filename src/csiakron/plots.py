"""Offline figures for a session (matplotlib, Agg backend).

  overview.png   fused yard score + detections + ground truth
  links.png      per link: amplitude-deviation waterfall and motion z (small multiples)
  map.png        yard layout, links, detection locations by class
  quality.png    packet rate, loss and RSSI per link
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from .config import SiteConfig
from .detect import run_offline
from .links import LinkKey
from .store import Session

# Reference palette (light mode) - see the dataviz method notes in the dashboard CSS.
INK, INK2, MUTED, GRID, AXIS, SURFACE = "#0b0b0b", "#52514e", "#898781", "#e1e0d9", "#c3c2b7", "#fcfcfb"
SERIES = {"person": "#2a78d6", "animal": "#eb6834", "person+animal": "#1baf7a", "other": "#eda100"}
CRITICAL = "#d03b3b"
DIV = ("#2a78d6", "#f0efec", "#e34948")


def _mpl():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap

    plt.rcParams.update({
        "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "axes.edgecolor": AXIS, "axes.labelcolor": INK2,
        "xtick.color": MUTED, "ytick.color": MUTED, "grid.color": GRID, "grid.linewidth": 0.8,
        "axes.grid": True, "axes.axisbelow": True, "font.size": 9, "axes.titlesize": 10, "axes.titleweight": "bold",
        "axes.spines.top": False, "axes.spines.right": False, "lines.linewidth": 2, "lines.solid_capstyle": "round",
        "font.family": ["Helvetica", "Arial", "DejaVu Sans"],
    })
    cmap = LinearSegmentedColormap.from_list("div", DIV)
    return plt, cmap


def _rel(t, t0):
    return (np.asarray(t) - t0)


def plot_session(session_dir: str | Path, site: SiteConfig, out_dir: str | Path | None = None,
                 classifier=None, links: str | None = None) -> list[Path]:
    plt, cmap = _mpl()
    s = Session.open(session_dir)
    out = Path(out_dir) if out_dir else s.dir / "plots"
    out.mkdir(parents=True, exist_ok=True)
    det, ticks = run_offline(site, s.iter_frames(site.detection.clock), classifier=classifier, links=links,
                              keep_ticks=True)
    labels = s.labels()
    data = s.load_links(site.detection.ltf, site.detection.clock)
    if not ticks:
        raise ValueError("session has no frames")
    t0 = ticks[0].t
    T = np.array([tk.t for tk in ticks])
    F = np.array([tk.fused for tk in ticks])
    files = []

    # --- overview --------------------------------------------------------
    fig, (ax, lane) = plt.subplots(2, 1, figsize=(12, 4.2), height_ratios=[4, 1], sharex=True)
    for ev in det.events:
        ax.axvspan(ev.t_start - t0, (ev.t_end or ev.peak_t) - t0, color=CRITICAL, alpha=0.10, lw=0)
    ax.plot(_rel(T, t0), F, color=INK, lw=1.6, label="yard score (fused z)")
    for v, name in ((site.detection.z_on, "on"), (site.detection.z_off, "off")):
        ax.axhline(v, color=AXIS, lw=1)
        ax.text(0.002, v, f" {name} {v:g}", transform=ax.get_yaxis_transform(), color=INK2, va="bottom", fontsize=8)
    ax.set_ylabel("z")
    ax.set_title(f"{s.name} — fused yard score, detections and ground truth")
    lane.set_ylim(0, 2)
    lane.set_yticks([0.5, 1.5], ["truth", "detect"])
    lane.grid(False)
    calib_end = ticks[0].t + site.detection.calib_s + site.detection.window_s - t0
    ax.axvspan(0, calib_end, color=GRID, alpha=0.6, lw=0)
    ax.text(calib_end / 2, 0.97, "calibrating", transform=ax.get_xaxis_transform(), ha="center", va="top",
            color=MUTED, fontsize=8)
    bars = []
    for ev in det.events:
        a, b = ev.t_start - t0, (ev.t_end or ev.peak_t) - t0
        lane.barh(1.5, b - a, left=a, height=0.7, color=CRITICAL)
        bars.append((a, b, 1.5, ev.label or "?", "#ffffff"))
    for lb in labels:
        if lb.label == "empty":
            continue
        a, b = lb.t0 - t0, lb.t1 - t0
        lane.barh(0.5, b - a, left=a, height=0.7, color=SERIES.get(lb.label, MUTED))
        bars.append((a, b, 0.5, lb.label, "#0b0b0b" if lb.label == "other" else "#ffffff"))
    lane.set_xlabel("seconds from start")
    fig.tight_layout()
    _fit_labels(fig, lane, bars)
    files.append(_save(fig, out / "overview.png", plt))

    # --- per-link small multiples ---------------------------------------
    keys = sorted(data, key=lambda k: (k.family != "peer", str(k)))
    if keys:
        n = len(keys)
        fig, axes = plt.subplots(n, 2, figsize=(13, 1.35 * n + 0.8), width_ratios=[3, 2], squeeze=False)
        zt = {str(k): ([], []) for k in keys}
        for tk in ticks:
            for k, z in tk.link_z.items():
                if k in zt:
                    zt[k][0].append(tk.t - t0)
                    zt[k][1].append(z)
        for i, k in enumerate(keys):
            d = data[k]
            tb, a = _binned_amplitude(d, 0.2)
            # deviation from a ~10 s running mean per subcarrier (edge-normalized)
            win = 50
            kern = np.ones(win)
            ones = np.convolve(np.ones(len(a)), kern, mode="same")
            mean = np.apply_along_axis(lambda c: np.convolve(c, kern, mode="same"), 0, a) / ones[:, None]
            dev = a - mean
            axw = axes[i, 0]
            axw.grid(False)
            axw.imshow(dev.T, aspect="auto", origin="lower", cmap=cmap, vmin=-0.15, vmax=0.15,
                       extent=[tb[0] - t0, tb[-1] - t0, d.sc[0], d.sc[-1]], interpolation="nearest")
            axw.set_ylabel(f"{k}\nsubcarrier", fontsize=8)
            axz = axes[i, 1]
            tz, zz = zt.get(str(k), ([], []))
            axz.plot(tz, zz, color=SERIES["person"], lw=1.2)
            axz.axhline(site.detection.z_on, color=AXIS, lw=1)
            for lb in labels:
                if lb.label in SERIES:
                    axz.axvspan(lb.t0 - t0, lb.t1 - t0, color=SERIES[lb.label], alpha=0.12, lw=0)
            axz.set_ylabel("z", fontsize=8)
            if i == 0:
                axw.set_title("normalized amplitude − 10 s running mean, 0.2 s bins (blue below, red above)")
                axz.set_title("motion z  (shading = ground truth)")
        axes[-1, 0].set_xlabel("seconds from start")
        axes[-1, 1].set_xlabel("seconds from start")
        fig.tight_layout()
        files.append(_save(fig, out / "links.png", plt))

    # --- map ------------------------------------------------------------
    fig, ax = plt.subplots(figsize=(8.5, 6))
    y = site.yard
    if y.house:
        ax.fill(*zip(*y.house), color=GRID, ec=AXIS, lw=1)
    bx, by = zip(*(y.boundary + [y.boundary[0]]))
    ax.plot(bx, by, color=AXIS, lw=1.5)
    for ob in y.obstacles:
        ax.add_patch(plt.Circle((ob.x, ob.y), ob.r, fill=False, ec=MUTED, lw=1))
        ax.text(ob.x, ob.y, ob.kind, ha="center", va="center", color=MUTED, fontsize=8)
    for k in keys:
        a_, b_ = site.tx_pos(k), site.rx_pos(k)
        if a_ and b_:
            ax.plot([a_[0], b_[0]], [a_[1], b_[1]], color=AXIS if k.family == "router" else INK2, lw=1,
                    ls="-", zorder=1)
    ax.scatter([site.router.x], [site.router.y], marker="s", s=80, color=INK, ec=SURFACE, lw=2, zorder=3)
    ax.text(site.router.x + 0.4, site.router.y - 0.6, site.router.name, color=INK2, fontsize=8)
    for nd in site.nodes:
        ax.scatter([nd.x], [nd.y], s=80, color=INK, ec=SURFACE, lw=2, zorder=3)
        ax.text(nd.x + 0.4, nd.y + 0.4, f"N{nd.id}", color=INK, fontsize=9, fontweight="bold")
    seen = set()
    for ev in det.events:
        if ev.loc is None:
            continue
        c = SERIES.get(ev.label, MUTED)
        lab = ev.label if ev.label not in seen else None
        seen.add(ev.label)
        ax.scatter([ev.loc[0]], [ev.loc[1]], s=60, color=c, ec=SURFACE, lw=2, zorder=4, label=lab)
    if seen:
        ax.legend(title="detections (classified)", frameon=False, loc="upper left", bbox_to_anchor=(1.01, 1.0))
    ax.set_aspect("equal")
    ax.set_title(f"{y.name}: layout and detection locations")
    ax.set_xlabel("x (m)")
    ax.set_ylabel("y (m)")
    fig.tight_layout()
    files.append(_save(fig, out / "map.png", plt))

    # --- link quality ---------------------------------------------------
    if keys:
        fig, axes = plt.subplots(1, 3, figsize=(12, 0.32 * len(keys) + 1.6), sharey=True)
        names = [str(k) for k in keys]
        rate = [data[k].rate_hz for k in keys]
        rssi = [float(np.median(data[k].rssi)) for k in keys]
        loss = []
        for k in keys:
            d = data[k]
            if k.family == "peer" and len(d.tx_seq) > 1:
                span = int(d.tx_seq.max() - d.tx_seq.min() + 1)
                loss.append(100 * (1 - len(np.unique(d.tx_seq)) / max(span, 1)))
            else:
                loss.append(math.nan)
        for ax_, vals, title, unit in ((axes[0], rate, "packet rate", "Hz"), (axes[1], loss, "sounding loss", "%"),
                                      (axes[2], rssi, "median RSSI", "dBm")):
            v = np.nan_to_num(np.asarray(vals, float), nan=0.0)
            base = v.min() - 5 if unit == "dBm" else 0
            ax_.barh(names, v - base, left=base, height=0.55, color=SERIES["person"])
            for yi, val in enumerate(vals):
                ax_.text((val if math.isfinite(val) else 0), yi, f" {val:.1f}" if math.isfinite(val) else " n/a",
                         va="center", color=INK2, fontsize=8)
            ax_.set_title(f"{title} ({unit})")
            ax_.grid(axis="y", visible=False)
        axes[0].invert_yaxis()
        fig.tight_layout()
        files.append(_save(fig, out / "quality.png", plt))
    return files


def _binned_amplitude(d, bin_s: float):
    """Per-packet normalized amplitude averaged into fixed time bins (suppresses per-packet noise)."""
    a = d.amp / np.maximum(d.amp.mean(axis=1, keepdims=True), 1e-9)
    idx = np.floor((d.t - d.t[0]) / bin_s).astype(int)
    n = idx[-1] + 1
    sums = np.zeros((n, a.shape[1]))
    np.add.at(sums, idx, a)
    cnt = np.bincount(idx, minlength=n)[:, None]
    out = np.where(cnt > 0, sums / np.maximum(cnt, 1), np.nan)
    # forward-fill empty bins
    for i in range(1, n):
        if not np.isfinite(out[i, 0]):
            out[i] = out[i - 1]
    return d.t[0] + (np.arange(n) + 0.5) * bin_s, np.nan_to_num(out, nan=1.0)


def _fit_labels(fig, ax, bars) -> None:
    """Put a label inside a lane bar only when it fits with padding; never clip text."""
    renderer = fig.canvas.get_renderer()
    for a, b, y, text, color in bars:
        t = ax.text(a, y, f" {text}", va="center", color=color, fontsize=7)
        w_px = t.get_window_extent(renderer).width
        x0, x1 = ax.transData.transform([(a, y), (b, y)])[:, 0]
        if w_px + 4 > x1 - x0:
            t.remove()


def _save(fig, path: Path, plt) -> Path:
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path
