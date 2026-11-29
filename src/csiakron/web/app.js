// csi-akron dashboard. Vanilla JS: SSE snapshots from /api/stream, canvas + SVG rendering.
"use strict";

const WF_COLS = 300;        // waterfall: 30 s at 10 Hz
const Z_SPAN_S = 60;        // per-link z sparkline span
const TL_SPAN_S = 120;      // timeline span
const LABEL_SLOT = { person: "--series-1", animal: "--series-2", "person+animal": "--series-3", other: "--series-4" };

const S = {
  site: null, cfg: null, links: new Map(), hist: [], events: [], labelLog: [], labelsActive: [],
  current: null, fused: null, active: false, t: 0, rti: null, nodes: {}, sources: [], protocol: {},
  recording: null, labels: [], frames: 0, lastSnapWall: 0, fps: 0, logs: [], connected: false,
};
let dirty = true;
let colors = {};

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------
const $ = (id) => document.getElementById(id);
const css = (name) => getComputedStyle(document.body).getPropertyValue(name).trim();
function readColors() {
  for (const n of ["--surface-1", "--text-primary", "--text-secondary", "--text-muted", "--grid", "--axis",
    "--series-1", "--series-2", "--series-3", "--series-4", "--seq-lo", "--seq-hi", "--div-neg", "--div-mid",
    "--div-pos", "--good", "--warning", "--critical"]) colors[n] = css(n);
}
function hexRgb(h) { h = h.replace("#", ""); return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16)); }
function mix(a, b, t) {
  const A = hexRgb(a), B = hexRgb(b);
  t = Math.max(0, Math.min(1, t));
  return `rgb(${A.map((v, i) => Math.round(v + (B[i] - v) * t)).join(",")})`;
}
function seq(t) { return mix(colors["--seq-lo"], colors["--seq-hi"], t); }
function div(v) { // v in [-1, 1]
  return v < 0 ? mix(colors["--div-mid"], colors["--div-neg"], -v) : mix(colors["--div-mid"], colors["--div-pos"], v);
}
function fmtTime(t) { return t ? new Date(t * 1000).toLocaleTimeString([], { hour12: false }) : "–"; }
function fmt(v, nd = 1) { return v === null || v === undefined || Number.isNaN(v) ? "–" : Number(v).toFixed(nd); }
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function labelColor(lab) { return LABEL_SLOT[lab] ? colors[LABEL_SLOT[lab]] : colors["--text-muted"]; }
function sizeCanvas(cv) {
  const r = cv.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  const w = Math.max(1, Math.round(r.width * dpr)), h = Math.max(1, Math.round(r.height * dpr));
  if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; }
  const ctx = cv.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return [ctx, r.width, r.height];
}
async function post(path, body) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  const j = await r.json();
  if (!j.ok) { alert(j.error || "request failed"); throw new Error(j.error); }
  return j;
}
const tip = $("tooltip");
function showTip(x, y, html) {
  tip.innerHTML = html; tip.hidden = false;
  const r = tip.getBoundingClientRect();
  tip.style.left = Math.min(x + 14, window.innerWidth - r.width - 8) + "px";
  tip.style.top = Math.min(y + 14, window.innerHeight - r.height - 8) + "px";
}
function hideTip() { tip.hidden = true; }
function row(k, v) { return `<div class="tt-row"><span>${esc(k)}</span><b>${v}</b></div>`; }

// ---------------------------------------------------------------------------
// state intake
// ---------------------------------------------------------------------------
function linkEntry(key) {
  let L = S.links.get(key);
  if (!L) { L = { info: {}, wf: [], mean: null, z: [] }; S.links.set(key, L); }
  return L;
}
function updateLink(info) {
  const L = linkEntry(info.key);
  L.info = info;
  if (info.wf) {
    const v = info.wf;
    if (!L.mean || L.mean.length !== v.length) L.mean = Float32Array.from(v);
    const dev = new Float32Array(v.length);
    for (let i = 0; i < v.length; i++) { L.mean[i] = 0.985 * L.mean[i] + 0.015 * v[i]; dev[i] = v[i] - L.mean[i]; }
    L.wf.push(dev);
    if (L.wf.length > WF_COLS) L.wf.shift();
  }
}
function pushTick(tk) {
  const [t, fused, active, lz] = tk;
  S.hist.push({ t, fused, active });
  while (S.hist.length && S.hist[0].t < t - TL_SPAN_S - 5) S.hist.shift();
  for (const [k, z] of Object.entries(lz || {})) {
    const L = linkEntry(k);
    L.z.push([t, z]);
    while (L.z.length && L.z[0][0] < t - Z_SPAN_S) L.z.shift();
  }
}
function applyState(st) {
  S.site = st.site; S.cfg = st.site.detection; S.labels = st.labels;
  S.events = st.events || []; S.labelLog = st.label_log || []; S.labelsActive = st.labels_active || [];
  S.nodes = st.nodes || {}; S.sources = st.sources || []; S.protocol = st.protocol || {};
  S.recording = st.recording; S.logs = st.logs || [];
  for (const l of st.links || []) updateLink(l);
  for (const h of st.history || []) pushTick([h[0], h[1], false, h[2]]);
  $("site-name").textContent = "· " + (st.site.yard.name || "");
  buildMap(); buildLabelButtons(); dirty = true;
}
function applySnap(s) {
  const now = performance.now();
  if (S.lastSnapWall) S.fps = 0.9 * S.fps + 0.1 * ((s.frames - S.frames) / ((now - S.lastSnapWall) / 1000));
  S.lastSnapWall = now; S.frames = s.frames;
  S.t = s.t || S.t; S.fused = s.fused; S.active = s.active; S.current = s.current;
  S.labelsActive = s.labels_active || []; S.protocol = s.protocol || {}; S.recording = s.recording;
  for (const l of s.links || []) updateLink(l);
  for (const tk of s.ticks || []) pushTick(tk);
  for (const ev of s.new_events || []) S.events.push(ev);
  for (const ev of s.new_labels || []) S.labelLog.push(ev);
  if (S.events.length > 200) S.events.splice(0, S.events.length - 200);
  if (s.rti) S.rti = s.rti;
  dirty = true;
}
async function refreshSlow() { // nodes, sources, logs every 3 s
  try {
    const st = await (await fetch("/api/state")).json();
    S.nodes = st.nodes || {}; S.sources = st.sources || []; S.logs = st.logs || [];
    renderNodes();
  } catch (e) { /* offline */ }
}

// ---------------------------------------------------------------------------
// map
// ---------------------------------------------------------------------------
let MAP = null;
function buildMap() {
  const y = S.site.yard;
  const pts = [...y.boundary, ...(y.house || []), [S.site.router.x, S.site.router.y], ...S.site.nodes.map((n) => [n.x, n.y])];
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  const pad = 1.0;
  const x0 = Math.min(...xs) - pad, x1 = Math.max(...xs) + pad;
  const yb0 = Math.max(Math.min(...ys), Math.min(...y.boundary.map((p) => p[1])) - 4) - pad;
  const y1 = Math.max(...ys) + pad;
  const W = 1000, H = Math.round(W * (y1 - yb0) / (x1 - x0));
  const svg = $("map");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  $("map-wrap").style.aspectRatio = `${W} / ${H}`;
  const sx = (x) => ((x - x0) / (x1 - x0)) * W, sy = (yy) => ((y1 - yy) / (y1 - yb0)) * H;
  MAP = { x0, x1, y0: yb0, y1, W, H, sx, sy, linkEls: new Map() };
  const poly = (p) => p.map((q) => `${sx(q[0]).toFixed(1)},${sy(q[1]).toFixed(1)}`).join(" ");
  let html = "";
  if (y.house && y.house.length) html += `<polygon points="${poly(y.house)}" fill="${colors["--grid"]}" stroke="${colors["--axis"]}" stroke-width="1"/>
    <text x="${sx((Math.min(...y.house.map(p => p[0])) + Math.max(...y.house.map(p => p[0]))) / 2)}" y="${sy(Math.min(...y.house.map(p => p[1])) / 2 + Math.max(...y.house.map(p => p[1])) / 2)}" fill="${colors["--text-muted"]}" font-size="22" text-anchor="middle">house</text>`;
  html += `<polygon points="${poly(y.boundary)}" fill="none" stroke="${colors["--axis"]}" stroke-width="1.5"/>`;
  for (const ob of y.obstacles || []) {
    const r = (ob.r / (x1 - x0)) * W;
    html += `<circle cx="${sx(ob.x)}" cy="${sy(ob.y)}" r="${r}" fill="none" stroke="${colors["--text-muted"]}" stroke-width="1" />
      <text x="${sx(ob.x)}" y="${sy(ob.y) + 5}" fill="${colors["--text-muted"]}" font-size="16" text-anchor="middle">${esc(ob.kind)}</text>`;
  }
  html += `<g id="map-links"></g><g id="map-track"></g>`;
  const r = S.site.router;
  html += `<rect x="${sx(r.x) - 9}" y="${sy(r.y) - 9}" width="18" height="18" rx="3" fill="${colors["--text-primary"]}" stroke="${colors["--surface-1"]}" stroke-width="2"/>
    <text x="${sx(r.x) + 14}" y="${sy(r.y) + 22}" fill="${colors["--text-secondary"]}" font-size="18">${esc(r.name || "router")}</text>`;
  for (const n of S.site.nodes) {
    html += `<circle cx="${sx(n.x)}" cy="${sy(n.y)}" r="9" fill="${colors["--text-primary"]}" stroke="${colors["--surface-1"]}" stroke-width="2"/>
      <text x="${sx(n.x) + 13}" y="${sy(n.y) - 10}" fill="${colors["--text-primary"]}" font-size="20" font-weight="600">N${n.id}</text>`;
  }
  html += `<g id="map-marker"></g>`;
  svg.innerHTML = html;
  $("map-legend").innerHTML = `<span>link z <span class="ramp" style="background:linear-gradient(90deg, ${colors["--seq-lo"]}, ${colors["--seq-hi"]})"></span> 0 → ${fmt(S.cfg.z_on * 2, 0)}+</span>
    <span><span class="swatch" style="background:${colors["--critical"]}"></span>link over threshold</span>
    <span><span class="dotkey" style="background:${colors["--text-primary"]}"></span>node</span>
    <span>■ router</span><span>heat = where motion most likely is (coarse)</span>`;
}
function nodePos(name) { // "R" | "N2" | 3
  if (name === "R") return [S.site.router.x, S.site.router.y];
  const id = typeof name === "number" ? name : parseInt(String(name).slice(1), 10);
  const n = S.site.nodes.find((q) => q.id === id);
  return n ? [n.x, n.y] : null;
}
function renderMap() {
  if (!MAP) return;
  const g = $("map-links");
  const zMax = S.cfg.z_on * 2;
  // undirected drawing: draw each link slightly offset so both directions are visible
  for (const [key, L] of S.links) {
    const [tx, rxs] = key.split("->");
    const a = nodePos(tx), b = nodePos(parseInt(rxs.slice(1), 10));
    if (!a || !b) continue;
    let el = MAP.linkEls.get(key);
    if (!el) {
      el = document.createElementNS("http://www.w3.org/2000/svg", "line");
      const dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy) || 1;
      const off = tx === "R" ? 0 : 0.18; // meters, to the right of travel direction
      const ox = (dy / len) * off, oy = (-dx / len) * off;
      el.setAttribute("x1", MAP.sx(a[0] + ox)); el.setAttribute("y1", MAP.sy(a[1] + oy));
      el.setAttribute("x2", MAP.sx(b[0] + ox)); el.setAttribute("y2", MAP.sy(b[1] + oy));
      el.setAttribute("stroke-linecap", "round");
      el.style.cursor = "pointer";
      el.addEventListener("mousemove", (e) => {
        const i = S.links.get(key).info;
        showTip(e.clientX, e.clientY, `<div class="tt-title">${esc(key)} <span class="muted">${esc(i.family)}</span></div>` +
          row("motion z", fmt(i.z, 1)) + row("state", i.active ? "over threshold" : (i.calibrated ? "quiet" : `calibrating ${Math.round(i.calib * 100)}%`)) +
          row("rate", fmt(i.rate_hz, 0) + " Hz") + row("RSSI", fmt(i.rssi, 0) + " dBm") +
          row("loss", i.loss === null ? "–" : fmt(i.loss * 100, 1) + "%"));
      });
      el.addEventListener("mouseleave", hideTip);
      g.appendChild(el);
      MAP.linkEls.set(key, el);
    }
    const i = L.info;
    const z = Math.max(0, i.z || 0);
    const considered = i.considered !== false;
    el.setAttribute("stroke", i.active ? colors["--critical"] : seq(z / zMax));
    el.setAttribute("stroke-width", i.active ? 7 : 2 + Math.min(z / zMax, 1) * 4);
    el.setAttribute("opacity", considered && i.calibrated ? 1 : 0.35);
  }
  // RTI heat
  const cv = $("rti");
  const [ctx, w, h] = sizeCanvas(cv);
  ctx.clearRect(0, 0, w, h);
  if (S.rti && S.rti.cells) {
    const { cells, x0, y0, res } = S.rti;
    const kx = w / (MAP.x1 - MAP.x0), ky = h / (MAP.y1 - MAP.y0);
    const hi = colors["--series-1"];
    for (let iy = 0; iy < cells.length; iy++) {
      for (let ix = 0; ix < cells[iy].length; ix++) {
        const v = cells[iy][ix];
        if (v <= 2) continue;
        const X = (x0 + ix * res - MAP.x0) * kx, Y = (MAP.y1 - (y0 + (iy + 1) * res)) * ky;
        ctx.globalAlpha = Math.min(0.75, v / 100);
        ctx.fillStyle = hi;
        ctx.fillRect(X, Y, res * kx + 0.5, res * ky + 0.5);
      }
    }
    ctx.globalAlpha = 1;
  }
  // current detection marker + track
  const m = $("map-marker"), tr = $("map-track");
  const cur = S.current;
  if (cur && cur.track && cur.track.length) {
    const pts = cur.track.slice(-40).map((p) => `${MAP.sx(p[1]).toFixed(1)},${MAP.sy(p[2]).toFixed(1)}`).join(" ");
    tr.innerHTML = `<polyline points="${pts}" fill="none" stroke="${colors["--critical"]}" stroke-width="2" stroke-linejoin="round" opacity="0.6"/>`;
    const last = cur.track[cur.track.length - 1];
    m.innerHTML = `<circle cx="${MAP.sx(last[1])}" cy="${MAP.sy(last[2])}" r="11" fill="${colors["--critical"]}" stroke="${colors["--surface-1"]}" stroke-width="2"/>
      <text x="${MAP.sx(last[1]) + 16}" y="${MAP.sy(last[2]) + 6}" fill="${colors["--text-primary"]}" font-size="20" font-weight="600">detection</text>`;
  } else { m.innerHTML = ""; tr.innerHTML = ""; }
}

// ---------------------------------------------------------------------------
// timeline
// ---------------------------------------------------------------------------
let tlHover = null;
function labelIntervals(now) {
  const open = new Map(), out = [];
  for (const ev of S.labelLog) {
    if (ev.kind !== "label") continue;
    const k = ev.label + "|" + (ev.actor || "");
    if (ev.state === "start") { if (open.has(k)) out.push({ ...open.get(k), t1: ev.t }); open.set(k, { t0: ev.t, label: ev.label, note: ev.note }); }
    else if (open.has(k)) { out.push({ ...open.get(k), t1: ev.t }); open.delete(k); }
  }
  for (const v of open.values()) out.push({ ...v, t1: now, open: true });
  return out;
}
function renderTimeline() {
  const cv = $("timeline");
  const [ctx, w, h] = sizeCanvas(cv);
  ctx.clearRect(0, 0, w, h);
  const L = 44, R = 12, T = 10, laneH = 16, B = 22 + laneH * 2 + 10;
  const pw = w - L - R, ph = h - T - B;
  const tEnd = S.t || Date.now() / 1000, tStart = tEnd - TL_SPAN_S;
  const zOn = S.cfg ? S.cfg.z_on : 4, zOff = S.cfg ? S.cfg.z_off : 2;
  const pts = S.hist.filter((p) => p.t >= tStart);
  const yMax = Math.max(zOn * 2, ...pts.map((p) => p.fused || 0)) * 1.08;
  const yMin = Math.min(-2, ...pts.map((p) => p.fused || 0));
  const X = (t) => L + ((t - tStart) / TL_SPAN_S) * pw, Y = (v) => T + (1 - (v - yMin) / (yMax - yMin)) * ph;
  ctx.font = "11px system-ui, sans-serif";
  // grid + ticks
  ctx.strokeStyle = colors["--grid"]; ctx.lineWidth = 1; ctx.fillStyle = colors["--text-muted"];
  const step = yMax > 30 ? 10 : yMax > 15 ? 5 : 2;
  ctx.textAlign = "right"; ctx.textBaseline = "middle";
  for (let v = Math.ceil(yMin / step) * step; v <= yMax; v += step) {
    ctx.beginPath(); ctx.moveTo(L, Math.round(Y(v)) + 0.5); ctx.lineTo(L + pw, Math.round(Y(v)) + 0.5); ctx.stroke();
    ctx.fillText(String(v), L - 6, Y(v));
  }
  ctx.textAlign = "center"; ctx.textBaseline = "top";
  for (let s = 0; s <= TL_SPAN_S; s += 20) {
    const t = tEnd - s;
    ctx.fillText(s === 0 ? "now" : `−${s}s`, X(t), T + ph + 4);
  }
  // thresholds (reference lines, labeled)
  for (const [v, name] of [[zOn, `on ${zOn}`], [zOff, `off ${zOff}`]]) {
    ctx.strokeStyle = colors["--axis"];
    ctx.beginPath(); ctx.moveTo(L, Math.round(Y(v)) + 0.5); ctx.lineTo(L + pw, Math.round(Y(v)) + 0.5); ctx.stroke();
    ctx.fillStyle = colors["--text-secondary"]; ctx.textAlign = "left"; ctx.textBaseline = "bottom";
    ctx.fillText(name, L + 4, Y(v) - 2);
  }
  // detection bands (status wash) on the plot
  const evs = [...S.events, ...(S.current ? [{ ...S.current, t_end: tEnd, live: true }] : [])];
  for (const ev of evs) {
    const a = Math.max(ev.t_start, tStart), b = Math.min(ev.t_end ?? tEnd, tEnd);
    if (b <= a) continue;
    ctx.fillStyle = colors["--critical"]; ctx.globalAlpha = 0.1;
    ctx.fillRect(X(a), T, X(b) - X(a), ph); ctx.globalAlpha = 1;
  }
  // fused line
  ctx.strokeStyle = colors["--text-primary"]; ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.lineCap = "round";
  ctx.beginPath();
  let started = false, lastT = null;
  for (const p of pts) {
    if (p.fused === null) { started = false; continue; }
    if (lastT !== null && p.t - lastT > 2) started = false;
    if (!started) { ctx.moveTo(X(p.t), Y(p.fused)); started = true; } else ctx.lineTo(X(p.t), Y(p.fused));
    lastT = p.t;
  }
  ctx.stroke();
  // lanes: detections, labels
  const laneY1 = T + ph + 20, laneY2 = laneY1 + laneH + 4;
  ctx.textAlign = "right"; ctx.textBaseline = "middle"; ctx.fillStyle = colors["--text-muted"];
  ctx.fillText("detect", L - 6, laneY1 + laneH / 2); ctx.fillText("truth", L - 6, laneY2 + laneH / 2);
  for (const ev of evs) {
    const a = Math.max(ev.t_start, tStart), b = Math.min(ev.t_end ?? tEnd, tEnd);
    if (b <= a) continue;
    ctx.fillStyle = colors["--critical"];
    roundRect(ctx, X(a), laneY1, Math.max(X(b) - X(a), 3), laneH, 4); ctx.fill();
    drawLaneText(ctx, ev.label ? `${ev.label}` : "…", X(a), X(b), laneY1, laneH, "#ffffff");
  }
  for (const iv of labelIntervals(tEnd)) {
    if (iv.label === "empty") continue;
    const a = Math.max(iv.t0, tStart), b = Math.min(iv.t1, tEnd);
    if (b <= a) continue;
    ctx.fillStyle = labelColor(iv.label);
    roundRect(ctx, X(a), laneY2, Math.max(X(b) - X(a), 3), laneH, 4); ctx.fill();
    drawLaneText(ctx, iv.label, X(a), X(b), laneY2, laneH, iv.label === "other" ? "#0b0b0b" : "#ffffff");
  }
  // crosshair
  if (tlHover && tlHover.x >= L && tlHover.x <= L + pw) {
    const t = tStart + ((tlHover.x - L) / pw) * TL_SPAN_S;
    let best = null;
    for (const p of pts) if (!best || Math.abs(p.t - t) < Math.abs(best.t - t)) best = p;
    ctx.strokeStyle = colors["--axis"]; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(Math.round(tlHover.x) + 0.5, T); ctx.lineTo(Math.round(tlHover.x) + 0.5, T + ph); ctx.stroke();
    if (best && best.fused !== null) {
      ctx.fillStyle = colors["--text-primary"]; ctx.strokeStyle = colors["--surface-1"]; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(X(best.t), Y(best.fused), 4.5, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      const labs = labelIntervals(tEnd).filter((iv) => iv.t0 <= best.t && iv.t1 >= best.t).map((iv) => iv.label);
      const ev = evs.find((e) => e.t_start <= best.t && (e.t_end ?? tEnd) >= best.t);
      const top = [];
      for (const [k, Lk] of S.links) { const zz = Lk.z.find((q) => Math.abs(q[0] - best.t) < 0.15); if (zz) top.push([k, zz[1]]); }
      top.sort((a, b) => b[1] - a[1]);
      showTip(tlHover.cx, tlHover.cy, `<div class="tt-title">${fmtTime(best.t)}</div>` + row("yard score", fmt(best.fused, 1)) +
        top.slice(0, 3).map(([k, z]) => row(k, fmt(z, 1))).join("") +
        row("detection", ev ? `#${ev.id} ${ev.label || "(open)"}` : "–") + row("truth", labs.join(", ") || "–"));
    }
  }
}
function roundRect(ctx, x, y, w, h, r) {
  r = Math.min(r, w / 2, h / 2);
  ctx.beginPath(); ctx.moveTo(x + r, y); ctx.arcTo(x + w, y, x + w, y + h, r); ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r); ctx.arcTo(x, y, x + w, y, r); ctx.closePath();
}
function drawLaneText(ctx, text, a, b, y, h, ink) {
  ctx.font = "11px system-ui, sans-serif";
  const tw = ctx.measureText(text).width;
  if (b - a < tw + 10) return; // doesn't fit: tooltip carries it
  ctx.fillStyle = ink; ctx.textAlign = "left"; ctx.textBaseline = "middle";
  ctx.fillText(text, a + 5, y + h / 2 + 0.5);
}

// ---------------------------------------------------------------------------
// links
// ---------------------------------------------------------------------------
const linkCards = new Map();
function renderLinks() {
  const host = $("links");
  const keys = [...S.links.keys()].sort((a, b) => (a.startsWith("R") === b.startsWith("R") ? a.localeCompare(b) : a.startsWith("R") ? 1 : -1));
  for (const key of keys) {
    const L = S.links.get(key);
    if (!L.info.key) continue;
    let card = linkCards.get(key);
    if (!card) {
      const el = document.createElement("div");
      el.className = "link";
      el.innerHTML = `<div class="lhead"><span class="lname"></span><span class="lstate"></span></div><div class="lsub"></div>
        <canvas class="wf" aria-label="amplitude waterfall"></canvas><canvas class="zs" aria-label="motion z"></canvas>`;
      host.appendChild(el);
      card = { el, name: el.querySelector(".lname"), state: el.querySelector(".lstate"), sub: el.querySelector(".lsub"),
        wf: el.querySelector("canvas.wf"), zs: el.querySelector("canvas.zs"), hover: null };
      card.zs.addEventListener("mousemove", (e) => { const r = card.zs.getBoundingClientRect(); card.hover = { x: e.clientX - r.left, cx: e.clientX, cy: e.clientY }; dirty = true; });
      card.zs.addEventListener("mouseleave", () => { card.hover = null; hideTip(); dirty = true; });
      linkCards.set(key, card);
    }
    const i = L.info;
    card.el.classList.toggle("off", i.considered === false || i.age_s > 3);
    card.name.textContent = key;
    card.state.textContent = i.active ? "● over threshold" : i.calibrated ? "quiet" : `calibrating ${Math.round((i.calib || 0) * 100)}%`;
    card.state.className = "lstate" + (i.active ? " active" : "");
    card.sub.textContent = `${i.family} · ${fmt(i.rate_hz, 0)} Hz · RSSI ${fmt(i.rssi, 0)} dBm · z ${fmt(i.z, 1)}` +
      (i.loss !== null && i.loss !== undefined ? ` · loss ${fmt(i.loss * 100, 1)}%` : "") + ` · ${i.ltf || "?"} ${i.n_sc || 0} sc`;
    drawWaterfall(card.wf, L);
    drawSpark(card, L);
  }
  // table view
  const rows = keys.map((k) => S.links.get(k).info).filter((i) => i.key);
  $("link-table").innerHTML = `<table><thead><tr><th>link</th><th>family</th><th>rate Hz</th><th>RSSI</th><th>loss</th><th>z</th><th>z var / decorr / pca</th><th>state</th><th>frames</th><th>skipped</th><th>LTF</th></tr></thead><tbody>` +
    rows.map((i) => `<tr><td>${esc(i.key)}</td><td>${esc(i.family)}</td><td>${fmt(i.rate_hz, 1)}</td><td>${fmt(i.rssi, 0)}</td>
      <td>${i.loss === null ? "–" : fmt(i.loss * 100, 1) + "%"}</td><td>${fmt(i.z, 1)}</td>
      <td>${fmt(i.zs?.var, 1)} / ${fmt(i.zs?.decorr, 1)} / ${fmt(i.zs?.pca, 1)}</td>
      <td>${i.active ? "over threshold" : i.calibrated ? "quiet" : "calibrating"}</td><td>${i.frames}</td><td>${i.skipped}</td><td>${esc(i.ltf)} (${i.n_sc})</td></tr>`).join("") +
    `</tbody></table>`;
}
function drawWaterfall(cv, L) {
  const [ctx, w, h] = sizeCanvas(cv);
  ctx.fillStyle = colors["--div-mid"]; ctx.fillRect(0, 0, w, h);
  const cols = L.wf;
  if (!cols.length) return;
  const K = cols[cols.length - 1].length;
  const cw = w / WF_COLS, rh = h / K;
  const x0 = w - cols.length * cw;
  for (let c = 0; c < cols.length; c++) {
    const col = cols[c];
    for (let k = 0; k < col.length; k++) {
      const v = Math.max(-1, Math.min(1, col[k] / 0.25));
      if (Math.abs(v) < 0.04) continue;
      ctx.fillStyle = div(v);
      ctx.fillRect(x0 + c * cw, h - (k + 1) * rh, cw + 0.6, rh + 0.6);
    }
  }
}
function drawSpark(card, L) {
  const [ctx, w, h] = sizeCanvas(card.zs);
  ctx.clearRect(0, 0, w, h);
  const tEnd = S.t, t0 = tEnd - Z_SPAN_S;
  const zOn = S.cfg ? S.cfg.z_on : 4;
  const pts = L.z;
  const yMax = Math.max(zOn * 1.8, ...pts.map((p) => p[1] ?? 0));
  const yMin = Math.min(-2, ...pts.map((p) => p[1] ?? 0));
  const X = (t) => ((t - t0) / Z_SPAN_S) * w, Y = (v) => 3 + (1 - (v - yMin) / (yMax - yMin)) * (h - 6);
  ctx.strokeStyle = colors["--grid"]; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(0, Math.round(Y(0)) + 0.5); ctx.lineTo(w, Math.round(Y(0)) + 0.5); ctx.stroke();
  ctx.strokeStyle = colors["--axis"];
  ctx.beginPath(); ctx.moveTo(0, Math.round(Y(zOn)) + 0.5); ctx.lineTo(w, Math.round(Y(zOn)) + 0.5); ctx.stroke();
  ctx.strokeStyle = colors["--series-1"]; ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.lineCap = "round";
  ctx.beginPath();
  let first = true;
  for (const [t, z] of pts) { if (z === null) continue; if (first) { ctx.moveTo(X(t), Y(z)); first = false; } else ctx.lineTo(X(t), Y(z)); }
  ctx.stroke();
  if (card.hover && pts.length) {
    const t = t0 + (card.hover.x / w) * Z_SPAN_S;
    let best = pts[0];
    for (const p of pts) if (Math.abs(p[0] - t) < Math.abs(best[0] - t)) best = p;
    ctx.fillStyle = colors["--series-1"]; ctx.strokeStyle = colors["--surface-1"]; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.arc(X(best[0]), Y(best[1]), 4.5, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    showTip(card.hover.cx, card.hover.cy, `<div class="tt-title">${esc(L.info.key)}</div>` + row(fmtTime(best[0]), "z " + fmt(best[1], 1)) + row("threshold", String(zOn)));
  }
}

// ---------------------------------------------------------------------------
// side panels
// ---------------------------------------------------------------------------
function buildLabelButtons() {
  const host = $("label-buttons");
  host.innerHTML = "";
  for (const lab of S.labels) {
    const b = document.createElement("button");
    b.dataset.label = lab;
    b.innerHTML = `<span class="key" style="background:${lab === "empty" ? "transparent" : labelColor(lab)};border:1px solid ${colors["--axis"]}"></span>${esc(lab)}`;
    b.addEventListener("click", async () => {
      const on = S.labelsActive.some((e) => e.label === lab && (e.source === "dashboard"));
      await post("/api/label", { label: lab, state: on ? "stop" : "start", note: $("note").value });
    });
    host.appendChild(b);
  }
}
function renderSide() {
  for (const b of $("label-buttons").querySelectorAll("button")) {
    const lab = b.dataset.label;
    const on = S.labelsActive.some((e) => e.label === lab);
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  }
  // protocol
  const p = S.protocol || {};
  let html = "";
  if (p.state === "running") {
    html = `<div>${esc(p.name)} · step ${p.index + 1} of ${p.n_steps}${p.label ? ` · labeling <b>${esc(p.label)}</b>` : ""}</div>
      <div class="step">${esc(p.step)}</div><div class="instr">${esc(p.instructions || "")}</div>
      <div class="count">${p.remaining_s !== null && p.remaining_s !== undefined ? Math.ceil(p.remaining_s) + " s" : "press Next when done"}</div>
      ${p.next ? `<div>next: ${esc(p.next)}</div>` : ""}`;
  } else if (p.state && p.state !== "idle") {
    html = `<div>${esc(p.name || "")} · ${esc(p.state)}${p.n_steps ? ` · ${p.n_steps} steps` : ""}</div>`;
  } else html = `<div>Load a protocol to run a scripted, auto-labeled session.</div>`;
  $("proto-status").innerHTML = html;
  // events
  const evs = [...(S.current ? [{ ...S.current, live: true }] : []), ...S.events.slice().reverse()].slice(0, 15);
  $("events").innerHTML = evs.length ? evs.map((e) => `<div class="ev${e.live ? " live" : ""}">
      <div class="ev-top"><span class="ev-label"><span class="key" style="background:${e.live ? colors["--critical"] : labelColor(e.label)}"></span>${e.live ? "in progress" : esc(e.label || "?")}</span>
      <span class="sub">${fmtTime(e.t_start)}${e.live ? "" : ` · ${fmt(e.duration_s, 1)} s`}</span></div>
      <div class="sub">peak z ${fmt(e.peak_z, 1)}${e.confidence ? ` · conf ${fmt(e.confidence * 100, 0)}%` : ""}${e.loc ? ` · at (${fmt(e.loc[0], 1)}, ${fmt(e.loc[1], 1)}) m` : ""}</div>
      <div class="sub">${esc((e.links_active || []).join(" "))}</div></div>`).join("") : `<div class="hint">No detections yet.</div>`;
  // header
  const st = $("status");
  const anyCal = [...S.links.values()].some((L) => L.info.calibrated);
  const calib = [...S.links.values()].map((L) => L.info.calib || 0);
  let cls = "offline", icon = "○", text = "No data";
  if (!S.connected) { text = "Disconnected"; }
  else if (S.active) { cls = "detecting"; icon = "●"; text = "Detecting"; }
  else if (!anyCal && calib.length) { cls = "calibrating"; icon = "◐"; text = `Calibrating ${Math.round(100 * Math.max(...calib))}%`; }
  else if (anyCal) { cls = "quiet"; icon = "✓"; text = "Quiet"; }
  st.className = "status " + cls;
  st.querySelector(".status-icon").textContent = icon;
  st.querySelector(".status-text").textContent = text;
  $("fused").textContent = fmt(S.fused, 1);
  $("meta").textContent = `${S.links.size} links · ${fmt(S.fps, 0)} frames/s · ${fmtTime(S.t)}`;
  const rec = $("btn-rec");
  rec.classList.toggle("on", !!S.recording);
  rec.textContent = S.recording ? `■ Stop (${S.recording.frames} frames)` : "● Record";
}
function renderNodes() {
  const ids = Object.keys(S.nodes).sort((a, b) => a - b);
  const nodeRows = ids.map((id) => {
    const n = S.nodes[id];
    const age = n.seen ? (Date.now() / 1000 - n.seen) : null;
    return `<tr><td>N${esc(id)}</td><td>${esc(n.name || "")}</td><td>${esc(n.via || "")}</td><td>${esc(n.ip || "")}</td><td>${esc(n.mode || "")}</td>
      <td>${esc(n.band || "")} ch${esc(n.ch ?? "")}</td><td>${fmt(n.ap_rssi, 0)}</td><td>${esc(n.sound_hz ?? "")} / ${esc(n.ping_hz ?? "")}</td>
      <td>${esc(n.frames ?? "")}</td><td>${esc(n.dropped ?? "")}</td><td>${esc(n.fw || "")}</td><td>${age === null ? "–" : fmt(age, 0) + " s"}</td></tr>`;
  }).join("");
  const srcRows = S.sources.map((s) => `<tr><td colspan="2">${esc(s.type)}</td><td colspan="4">${esc(s.bind || s.port || s.session || s.scenario || "")}</td>
      <td colspan="2">${esc(s.frames)} frames</td><td colspan="2">${esc(s.bad)} bad</td><td colspan="2">${esc(s.error || (s.alive ? "running" : "stopped"))}</td></tr>`).join("");
  $("nodes").innerHTML = `<table><thead><tr><th>node</th><th>name</th><th>via</th><th>ip</th><th>mode</th><th>radio</th><th>AP RSSI</th><th>sound / ping Hz</th><th>frames</th><th>dropped</th><th>fw</th><th>seen</th></tr></thead>
    <tbody>${nodeRows || `<tr><td colspan="12" class="muted">No nodes announced yet.</td></tr>`}${srcRows}</tbody></table>`;
  $("log").textContent = S.logs.map((l) => `${fmtTime(l.t)} ${l.kind}: ${typeof l.msg === "string" ? l.msg : JSON.stringify(l.msg)}`).join("\n");
}

// ---------------------------------------------------------------------------
// wiring
// ---------------------------------------------------------------------------
async function loadProtocols() {
  try {
    const list = await (await fetch("/api/protocols")).json();
    $("proto-select").innerHTML = list.map((p) => `<option value="${esc(p.path)}">${esc(p.name || p.file)}${p.total_s ? ` (${Math.round(p.total_s / 60)} min)` : ""}</option>`).join("");
    const loaded = (S.protocol || {}).path;
    if (loaded) for (const o of $("proto-select").options) if (loaded.endsWith(o.value.split("/").pop())) o.selected = true;
  } catch (e) { /* ignore */ }
}
function wire() {
  $("btn-cal").addEventListener("click", () => { if (confirm("Re-learn the baseline now? The yard should be empty for the next ~30 s.")) post("/api/calibrate"); });
  $("btn-rec").addEventListener("click", async () => {
    if (S.recording) { await post("/api/record", { action: "stop" }); return; }
    const name = prompt("Session name", "session");
    if (!name) return;
    const tagStr = prompt("Tags (key=value, comma separated), e.g. band=2g,height=1.0,layout=A", "") || "";
    const tags = Object.fromEntries(tagStr.split(",").map((s) => s.trim()).filter(Boolean).map((s) => s.split("=").map((x) => x.trim())).map(([k, v]) => [k, v ?? ""]));
    await post("/api/record", { action: "start", name, tags });
  });
  $("btn-marker").addEventListener("click", () => { post("/api/marker", { note: $("note").value || "marker" }); $("note").value = ""; });
  $("btn-proto-load").addEventListener("click", () => post("/api/protocol", { action: "load", path: $("proto-select").value }));
  $("btn-proto-start").addEventListener("click", () => post("/api/protocol", { action: "start" }));
  $("btn-proto-next").addEventListener("click", () => post("/api/protocol", { action: "next" }));
  $("btn-proto-abort").addEventListener("click", () => post("/api/protocol", { action: "abort" }));
  const tl = $("timeline");
  tl.addEventListener("mousemove", (e) => { const r = tl.getBoundingClientRect(); tlHover = { x: e.clientX - r.left, cx: e.clientX, cy: e.clientY }; dirty = true; });
  tl.addEventListener("mouseleave", () => { tlHover = null; hideTip(); dirty = true; });
  window.addEventListener("resize", () => { dirty = true; });
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { readColors(); buildMap(); MAP.linkEls.clear(); buildLabelButtons(); dirty = true; });
}
function connect() {
  const es = new EventSource("/api/stream");
  es.onopen = () => { S.connected = true; dirty = true; };
  es.onmessage = (e) => { S.connected = true; applySnap(JSON.parse(e.data)); };
  es.onerror = () => { S.connected = false; dirty = true; };
}
let lastDraw = 0;
function loop(ts) {
  if (dirty && ts - lastDraw > 90) {
    dirty = false; lastDraw = ts;
    renderMap(); renderTimeline(); renderLinks(); renderSide();
  }
  requestAnimationFrame(loop);
}
async function init() {
  readColors();
  wire();
  const st = await (await fetch("/api/state")).json();
  applyState(st);
  renderNodes();
  loadProtocols();
  connect();
  setInterval(refreshSlow, 3000);
  requestAnimationFrame(loop);
}
init();
