# Workplan and detailed design

This document turns the experiment in [DESIGN.md](DESIGN.md) into a plan of work. It covers
what is still missing before the boards go outside, the field sessions that only a person can
run, the analysis that answers Q1-Q4, and how coding agents pick up and finish the parts they can do.

Every work package (WP) that an agent can do is a bead in the project's beads database
(prefix `csi`). The field sessions are beads too, labeled `human`, so that agent work which needs
real data is blocked until that data exists. The bead index in §8 maps WP numbers to bead ids.

## 1. Where things stand (2026-11-29)

| Area | State | Evidence |
|------|-------|----------|
| Host package (`src/csiakron`) | Feature-complete for the design: ingest, recording, detector, dashboard, evaluation, training, simulator | `uv run pytest -q`: 32 passed |
| Firmware (`firmware/csi_node`) | Compiles for the XIAO ESP32-C5. **Never run on a board** | `firmware/build.sh compile`: 1,058,569 B (31% of a 3,342,336 B app slot), 88,944 B RAM |
| Hardware | Not flashed, router not configured, nothing in the yard | README "Status and limitations" |
| Data | Simulated only | |

Measured on a simulated 300 s, 9-link session (`simulate --scenario random --duration 300`):

* 132,368 frames (441 frames/s), **39 MB** on disk. That is about 470 MB/h, 11 GB/day and
  **34 GB for a 72 h unattended run**.
* `analyze` takes 3.7 s, about 80× real time. One detector configuration over 72 h is
  therefore about **55 min**, and `evaluate --compare "all;peer;router"` about 2.7 h.

### 1.1 Gaps found in review

These are the reasons for the M1 work packages. Each is small on its own, and together they
decide whether the field data can answer the questions.

| # | Gap | Where | Consequence | WP |
|---|-----|-------|-------------|----|
| 1 | Every frame gets the **datagram arrival time** as `host_ts`. All frames in a CSIB batch (up to 4 frames with 256-byte CSI, at most 40 ms) share it, and uplink jitter moves it further. `rx_ts_us` (node clock) is recorded but never used | `ingest.py` (`decode_datagram(data, now)`), same for serial | Samples land in the wrong 20 ms bin. Spectral features (2-15 Hz bands, centroid) used by the classifier are smeared, and latency is biased. The size of the effect is unmeasured | 1.1, 1.2 |
| 2 | Simulated sessions stamp each frame at its exact time (`sim.py` `_frame`: `host_ts = t0 + t + 0.004`) | `sim.py` | The development loop never sees gap 1, so tuning on sim is optimistic | 1.2 |
| 3 | Ground-truth labels carry geometry only as free text (`note = "parallel N2-N3 offset 1m"`) | `protocols/*.toml`, `store.Label` | DESIGN §7 "recall vs distance from the nearest link" cannot be computed. Q1 and H1 are unanswerable as written | 1.6, 1.7 |
| 4 | Evaluation has no stratification by tag or condition, no temporal IoU (listed in DESIGN §7), and no confidence intervals | `evaluate.py` | Phase 4 (Q3) needs per-tag comparisons. With ≥5 repetitions per item, recall without a CI is misleading | 1.7 |
| 5 | Every parameter change re-decodes and re-featurizes all frames | `detect.py`, `evaluate.py` | Threshold tuning on phase 1 and 5 data is too slow to do properly (55 min per config per 72 h) | 1.8 |
| 6 | One unbounded `frames.bin` per session, no disk guard, no node-health log | `store.py` | A 72 h run writes one 34 GB file. A full disk or a sleeping laptop silently ends the run | 1.9 |
| 7 | Firmware has no watchdog, no reset-reason reporting and no stall detection. It relies on `WiFi.setAutoReconnect` | `net.cpp`, `csi_node.ino` | A node that hangs in the yard stays dead until someone notices | 1.3 |
| 8 | Firmware updates need USB | `build.sh` | Every firmware fix during the campaign means taking the nodes down and losing the placement | 1.4 |
| 9 | Bring-up is checked by reading `inspect` output by eye | `cli.py cmd_inspect` | Pass/fail criteria live only in HARDWARE_SETUP.md. Problems are easy to miss and agents cannot gate on them | 1.5 |
| 10 | The dashboard has no authentication, and phase 2-3 need it on the LAN (`--host 0.0.0.0`) for the phone remote | `server.py` | Anyone on the network can start and stop recordings, write labels and send node commands | 1.11 |
| 11 | No tool to bring video or camera-trap labels in, or to list detections that still need review | none | Phases 3 and 5 depend on video ground truth | 4.2 |
| 12 | No CI | none | The wire-format contract test only protects what someone remembers to run | 1.12 |

## 2. Milestones and gates

The campaign alternates between agent work (code and analysis) and **field gates** (a person
with the hardware). An agent never does a gate. It prepares for one and analyzes its data.

```
M1 pre-field hardening (agents, now) ────────────────────────────────┐
   1.1 clock  1.2 sim uplink  1.3 fw robust  1.4 OTA  1.5 bring-up check│
   1.6 label attrs  1.7 report  1.8 feature cache  1.9 long runs       │
   1.10 planner  1.11 dashboard auth  1.12 CI  1.13 runbook  1.14 catalog
                                                                      │
G0 flash + bench bring-up + install (human) ──► M2 bring-up analysis ──┤ (2.1, 2.2)
G1 baselines (human) ──────────────────────────► M3 noise floor, thresholds (3.1)
G2 person walks (human, needs 1.6) ────────────► M4 person detection, Q1 (4.1)
G3 animal sessions + video (human) ────────────► M4 animal + classifier, Q2 (4.2, 4.3)
G4 config sweep (human, needs 5.1 plan) ───────► M5 configuration, Q3 (5.2)
G5 unattended 24-72 h (human, needs 1.3, 1.9) ─► M6 robustness, Q4 (6.1, 6.2)
                                                  M7 findings report (7.1)
```

| Milestone | Exit criterion |
|-----------|----------------|
| M1 Pre-field hardening | Each WP closed before the gate or analysis that needs it: 1.6 before G2, 1.3 and 1.9 before G5, 1.5 before the G0 analysis, 1.7 and 1.8 before M3-M4. Nothing in M1 blocks G0 |
| G0 Bring-up (human) | All 9 links stream from the yard positions. A bring-up session is recorded on the bench and one in place |
| M2 Bring-up analysis | `inspect --check` passes, or the failures are understood and recorded as decisions (LTF, band, mode) |
| G1 Baselines (human) | ≥3 × 10 min empty-yard sessions at different times of day, ≥1 windy |
| M3 Noise floor | Thresholds chosen for a target false-alarm rate. Problem links identified |
| G2-G3 Scripted sessions (human) | Person-walk protocol ≥5 reps per item. Animal protocol with video |
| M4 Detection and classification | Q1 and Q2 answered with CIs. Decision on the classifier |
| G4 Sweep (human) | One-variable-at-a-time sessions per the sweep plan |
| M5 Configuration | Q3 answered |
| G5 Unattended (human) | ≥24 h continuous, camera trap running |
| M6 Robustness | Q4 answered. H4 accepted or rejected |
| M7 Findings | `docs/FINDINGS.md` answers Q1-Q4 and H1-H4 with evidence |

G0 doesn't wait for M1: bring-up on the bench is the most informative next step and needs only
the current firmware. Most of M1 changes how data is processed, not what is recorded, so it can
land after the data. The exceptions are gated: 1.6 (labels written during G2-G3), 1.11 (phone
remote at G2), and 1.3 and 1.9 (needed for G5).

## 3. Agent operating model

### 3.1 Labels

| Label | Meaning |
|-------|---------|
| `agent` | An agent can do it end to end: code, tests, docs, analysis of recorded data |
| `human` | Field work for the experimenter. Agents never claim these. They exist as blockers |
| `needs-hardware` | An agent writes and compile-checks it. Final verification is a bench step a person runs, listed in the bead's acceptance criteria |
| `host`, `firmware`, `sim`, `analysis`, `dashboard`, `docs`, `ci` | Area |
| `m1` … `m7` | Milestone |

Agents find work with:

```bash
bd ready --label agent
```

### 3.2 Workflow for one bead

1. `bd show <id>` and read the WP section here that it points to.
2. `bd update <id> --claim`.
3. Work on a branch named `claude/<id>-<slug>` in its own worktree. Keep to the files the WP names.
   If the work needs a file another in-progress bead owns (§3.4), coordinate through bead notes.
4. Quality gates: `uv run pytest -q` always. `firmware/build.sh compile` for any firmware change.
   Add tests for new behavior. Tests run against simulated sessions, never against `sessions/`.
5. Update the docs the change touches: PROTOCOL.md for wire or file formats, HARDWARE_SETUP.md for
   node keys, README for commands.
6. Close with a reason that says what was verified and what was not, for example "bench step for
   a person still open". File follow-ups as new beads with `--deps discovered-from:<id>`.
7. Git and Dolt sync follow the conservative profile: no commit, push or `bd dolt push` unless the
   user asks. The handoff lists changed files, the tests run, and the proposed commands.

### 3.3 Invariants every change must keep

* **Wire contract.** `firmware/csi_node/wire.h` and `src/csiakron/wire.py` change together, and
  `tests/test_wire.py` keeps passing. Bump the version byte for incompatible changes. Readers skip
  unknown header bytes, so prefer appending fields.
* **Live equals offline.** The live dashboard and `analyze` run the same detector on the same frames
  and produce the same events. Any new stage (clock recovery, caching) runs in both paths.
* **Old sessions stay readable.** Raw data is never rewritten. New derived data goes in new files
  next to it. Bump `meta.json` `format` when the layout changes, and keep reading format 1.
* **Store raw, derive the rest.** Record what arrived (arrival timestamps, raw frames). Corrections
  such as clock recovery are applied when reading, so they can be improved and re-run.
* **No data or location leaves the machine** without the user's explicit approval. That includes
  weather lookups by coordinates (WP 6.2).
* **Simulator numbers are not results.** Sim is for exercising code and comparing designs. Findings
  come from field data.
* `sessions/`, `reports/` and trained models (`model.json`, `models/`, `*.pkl`) stay out of git. They are gitignored.

### 3.4 Parallel work and file ownership

| WP | Main files | Conflicts with |
|----|-----------|----------------|
| 1.1 clock recovery | new `clock.py`, `ingest.py`, `store.py` (reader), `live.py` | 1.9 (`store.py`): do 1.1 first, or agree on the reader API in notes |
| 1.2 sim uplink | `sim.py`, `emulate.py`, `scenarios/` | 1.6 (sim label attrs, small) |
| 1.3 firmware robustness | `firmware/csi_node/*.cpp`, `nodecfg.py` | 1.4 (`csi_node.ino`, `net.cpp`): do in sequence |
| 1.5 bring-up check | `cli.py` (`inspect`), new `checks.py` | |
| 1.6 label attrs | `protocols.py`, `store.py` (`Label`), `protocols/*.toml`, `sim.py` (labels) | 1.9 (`store.py`, different classes) |
| 1.7 report | `evaluate.py`, new `report.py`, `cli.py` | 1.8 (`evaluate.py`) |
| 1.8 feature cache | `detect.py`, new `cache.py`, `evaluate.py` | 1.7 |
| 1.9 long runs | `store.py` (writer, segments), `live.py`, `cli.py` (`record`) | 1.1, 1.6 |
| 1.11 dashboard | `server.py`, `web/*` | |

Safe to run in parallel from the start: 1.2, 1.3, 1.5, 1.6, 1.8, 1.10, 1.11, 1.12, 1.13, 1.14,
4.2 and 6.2, as long as 1.8 and 1.7 don't both have `evaluate.py` open at once. Then 1.1 (after 1.2
for its sim check), 1.7 (after 1.6), 1.4 (after 1.3) and 1.9 (after 1.1).

## 4. Detailed design: M1 pre-field hardening

### WP 1.1 Per-node clock recovery

**Problem.** See gap 1. The node already stamps every frame with `rx_ts_us`, the receiver's
µs counter, which is exact but in node time, 32 bits wide, wrapping every 71.6 min and restarting
on reboot.

**Design.** A new module `clock.py` with one `NodeClock` per `rx_node`:

* **Unwrap.** Extend `rx_ts_us` to 64 bits by tracking wraps. Each step is taken modulo 2³², with as
  many whole wraps added as the arrival-time step calls for. A **reboot** resets the fit and adds a
  marker. It shows when `frame_no` falls back, or when the node step and the arrival step disagree
  by more than 3 s.
  *As built:* this differs from the first design, which used the batch's `uptime_ms`. That field
  never reaches the frame stream and is not in `frames.bin`, so live and offline could not agree
  on it. A backward step under 1 s that arrives within 1 s is a reordered frame. It is mapped, but
  not used for fitting.
* **Fit.** Model `host = a + b · node_s`. Arrival delay is never negative, so the lower envelope of
  `arrival − node_s` estimates the offset. Keep the minimum per 2 s bucket over a sliding 120 s
  window, and fit `a` and `b` to those minima with least squares. Crystal error is tens of ppm,
  which is tens of ms per hour, so drift must be tracked and not only the offset.
* **Output.** `host_ts = a + b · node_s`, clamped to at most the arrival time and monotonic per node.
  Until the fit has 10 s of data, frames are flagged as unfitted.
  *As built:* during those 10 s, frames use the running minimum of `arrival − node_s`, not the
  arrival time. That is never later than arrival, and it avoids a jump when the fit takes over.
  The recovered time keeps the uplink's smallest delay. That is a constant few ms per node, which
  timestamps alone cannot separate from clock offset.
* **Placement.** A `ClockRecovery` stage between the sources and the detector, in `live.Pipeline`
  (before `detector.push`) and in `Session.iter_frames(clock="fit")`. The default becomes `fit`,
  with `clock="arrival"` available for comparison. Recording is unchanged: `frames.bin` keeps arrival
  times, following "store raw, derive the rest".
* **Cross-check.** Frames with the same `(tx_node, tx_seq)` heard by two receivers were measured at
  the same instant. Their recovered times should agree within a few ms. Report that residual per
  node pair in `inspect` and in the bring-up check (WP 1.5).

**Interfaces.** `clock.ClockRecovery.push(frame) -> frame` (sets `host_ts`, keeps `arrival_ts`).
`Frame` gains an `arrival_ts` attribute that is not part of the wire format. `inspect` prints the
offset, drift in ppm and residual per node.

**Acceptance.**
* Unit tests: wrap, reboot, constant delay, delay with exponential jitter, 50 ppm drift.
* On a WP 1.2 sim session with realistic uplink, recovered `host_ts` is within ±2 ms (p95) of the
  true time, against tens of ms for arrival time.
* Detector band features on that session match the ideal-clock session within a tolerance stated in
  the test. The arrival-time baseline is reported alongside, which gives the effect size of gap 1.
* Live and offline produce identical events on a replayed session.

*Status (csi-5bb):* implemented in `clock.py`, with tests in `tests/test_clock.py`. WP 1.2's
simulator uplink is not built yet, so the session checks use a test-local emulation with WP 1.2's
parameters:

* 40 ms or 4-frame batches;
* 3 ms + Exp(8 ms) delay;
* 0.2% stalls of 150 ms.

Measured on that emulation:

| Measure | Recovered | Arrival time |
|---|---|---|
| Timing spread, p95 | 0.08 ms | 21 ms |
| Constant bias | 3.1 ms (the base latency) | — |
| Receiver cross-check, p95 | 0.1 ms | 34 ms |
| Band features, worst link | 0.006 | 0.08 |

The band-feature reference is the ideal clock shifted by the 3.1 ms bias. A constant shift alone
moves the band features of one link by about 0.05 through bin phase.

When WP 1.2 lands, switch these tests to the simulator's `[uplink]`.

### WP 1.2 Simulator uplink realism

**Problem.** Gap 2. Sim sessions have ideal timestamps, so nothing downstream is tested against
what UDP ingest really produces.

**Design.** Add an `[uplink]` table to scenarios with defaults that match the firmware: `batch_ms = 40`,
`batch_bytes = 1460` (both flush rules), `delay_ms = 3`, `jitter_ms = 8` (exponential),
`stall_p = 0.002` per batch with `stall_ms = 150` (Wi-Fi retries and power-save bursts), and
`batch_loss = 0.002`. `Simulator.frames(uplink=True)` groups each receiver's frames into batches by
the firmware rules and stamps all frames in a batch with the batch's simulated arrival time.
`rx_ts_us` keeps the per-node clock offset the sim already models, plus a drift of ±30 ppm per node.
Frames carry their true time on a sim-only attribute, so WP 1.1 can be scored. `emulate.py` reuses
the same batching code. `simulate --ideal-clock` keeps the old behavior.

**Acceptance.** A test that frames in one batch share a timestamp. Batch sizes follow both flush
rules. Existing tests pass, with ideal clock where they depend on exact timing. The README notes the
change.

### WP 1.3 Firmware robustness for multi-day runs (`needs-hardware`)

**Design.**
* Task watchdog (`esp_task_wdt`) on the output and network tasks, 10 s timeout.
* **Stall detection.** If associated but no CSI frame for 60 s, restart CSI and promiscuous mode.
  If it is still stalled 60 s later, reboot.
* Wi-Fi reconnect with exponential backoff (1 s to 60 s) that keeps the BSSID lock. Count reconnects.
* Persist a boot counter and `esp_reset_reason()` in NVS.
* New hello fields: `boot`, `reset_reason`, `reconnects`, `min_heap`, `pool_low` (lowest number of
  free CSI pool slots), `stalls`. The hello is JSON, so the host only needs to display them:
  `nodes` columns and the dashboard node table.
* Document the new keys in HARDWARE_SETUP.md.

**Acceptance.** Compiles. Host tests pass. A bench procedure in the bead for a person: power-cycle
the router and check that the node rejoins within 2 min; check that the hello shows `reset_reason`
after a reset.

### WP 1.4 Firmware update over the LAN (`needs-hardware`)

**Design.** ArduinoOTA on port 3232, enabled only when the NVS key `ota_pass` is set and accepted
only with that password. Don't sound or ping while an update runs. The default 8 MB partition table
already has two app slots (the sketch uses 31% of one). Add `firmware/build.sh ota <ip>` (espota via
arduino-cli) and document it.

**Acceptance.** Compiles with the default partition scheme. The password is never printed by `get`.
Bench step for a person: update a node over Wi-Fi twice and check that the version string changes.

### WP 1.5 Automated bring-up check

**Design.** A new `checks.py` and `csi-akron inspect SESSION --check [--json out.json]`. Exit code 0
on pass, 1 on failure. Each check reports a value, a threshold and pass/warn/fail:

| Check | Pass |
|-------|------|
| All expected links present (6 peer + 3 router in `mode=both`, from `meta.nodes` hellos) | all present |
| Per-link rate vs the node's configured `sound_hz` / `ping_hz` | within ±10% |
| Sounding loss (`tx_seq` gaps) | < 5% (warn above 2%) |
| Uplink loss (`frame_no` and batch gaps) | < 1% |
| CSI layout signature | the expected `HT len=256 [lltf,htltf]`, otherwise warn with what was seen |
| `first_word_invalid` rate | reported (the C5 sets it often) |
| RSSI median and spread per link | > −85 dBm, and spread under 15 dB on a still bench |
| Response: during the protocol's "wave at Nk" steps, every link touching Nk rises | z ≥ 4 on each of those links |
| Reciprocity: correlation of the `var` feature time series of Ni→Nj and Nj→Ni over the wave steps | r > 0.5 |
| Clock fit residual (WP 1.1, when available) | < 5 ms p95 |

**Acceptance.** Passes on a clean sim session. Fails with a clear message on sim sessions with
injected faults: one node missing, 10% loss, a different layout. Fault injection can be scenario
keys added in this WP.

### WP 1.6 Structured ground-truth attributes

**Design.**
* Protocol steps gain an `attrs` table, for example
  `attrs = { link = "N2-N3", offset_m = 1.0, activity = "walk", target = "adult" }`. The runner copies
  it into the label start event: `{"kind": "label", ..., "attrs": {...}}`.
* `interval` lines accept `attrs` too.
* `store.Label` gains `attrs: dict`, filled from either form.
* **Vocabulary.** `activity` ∈ walk, jog, stand, crouch, enter, exit, roam. `target` ∈ adult, child,
  dog, cat, wildlife, … . `link` is "Ni-Nj" or "R-Ni". `offset_m` is the perpendicular distance from
  the link line, 0 for a crossing. `size_kg` is optional.
* **Legacy notes.** A parser that maps existing notes ("cross N2-N3 midpoint", "parallel N2-N3 offset
  1m", "stand still center") to attrs, so sessions recorded before this change are still stratifiable.
* **Simulator.** Labels carry `target` and the actor's minimum distance to each link during the
  interval (`dist_m` per link, `min_dist_m`). That gives the evaluator exact geometry on sim data.
* Update `protocols/person_walks.toml` and `protocols/animal.toml` so that every labeled step has
  attrs. Session-level conditions stay as tags. Document the tag vocabulary (`band`, `height`,
  `layout`, `mode`, `sound_hz`, `wind`, `indoor`) in PROTOCOL.md.

**Acceptance.** Protocol loading rejects unknown attr keys, the same way it rejects unknown step
keys. The legacy-note parser is tested on every note in the current protocols. `protocols --show`
displays attrs.

### WP 1.7 Stratified evaluation and report

**Design.** A new `report.py` and `csi-akron report SESSIONS --by offset_m,activity --by-tag band,height --links "all;peer" --out reports/<name>/`.

* **Metrics per stratum.** Recall with a Wilson 95% CI, false alarms per hour with a Poisson 95% CI,
  latency median and IQR, **temporal IoU** (event vs label interval, from DESIGN §7), and number of targets.
* **Distance.** `min_dist_m` when present (sim), else `offset_m` (protocol). Bins: 0, (0,1], (1,2], (2,4], >4 m.
* **Link selectivity.** For crossings of link X, the fraction of events where X was among the active
  links. This shows whether each link senses its own Fresnel zone.
* **Output.** `report.json` (machine-readable, for agents), `report.md` (tables), and PNGs when
  matplotlib is installed: recall vs distance with CI bars per link family, FA/h by tag.
* `evaluate --compare` stays and shares the scoring code.

**Acceptance.** Unit tests for Wilson and Poisson intervals, IoU and binning. On simulated person
walks, the report reproduces and recall falls with distance. The report states that sim results are
not predictions.

### WP 1.8 Feature cache and fast parameter sweeps

**Design.** Split the detector into two stages.

* **Front end** (expensive, once per session): decode, clock recovery, conditioning and per-link
  features at 5 Hz. Written to `<session>/cache/features-<key>.npz`. `key` is a hash of `ltf`, `fs`,
  `window_s`, `hop_s`, `spec_window_s`, the clock mode and a front-end code version constant.
  Per link it holds time, var, decorr, pca, rssi, bands, centroid, and the link's subcarriers and LTF.
* **Back end** (cheap): baselines, hysteresis, fusion, events, RTI and classification, replayed from
  cached features. Baseline updates depend on the detection state, so the back end replays the
  baseline. It is the only part that depends on thresholds.
* `Detector` uses both stages internally, so live and offline share the code. `run_offline(...,
  cache=True)` reads the cache or builds it.
* `csi-akron sweep SESSIONS --grid "z_on=3,4,5;fusion_k=1,2,3;feature=var,combo;links=all,peer"`
  prints a table and writes `sweep.json` plus a recall vs FA/h Pareto plot.

**Acceptance.** A regression test that events from the cache replay are identical to the streaming
detector on several sim sessions. A second run of a cached session is ≥20× faster. Cache
invalidation is tested by changing `window_s`.

### WP 1.9 Long-run recording

**Design.**
* `SessionWriter` rotates frames into segments `frames-0000.bin`, `frames-0001.bin`, … every
  `--segment-min` (default 60). A legacy single `frames.bin` still reads. `Session.iter_frames()`
  chains the segments. `find_sessions` matches either layout. Bump meta `format` to 2.
* Optional `--compress` gzips closed segments in a background thread. The reader opens `.bin.gz`
  transparently. Measure the ratio on sim and real data and document it.
* **Disk guard.** Check free space every minute. Warn at 20 GB, and at 5 GB stop recording raw
  frames, keep detections, and add a marker.
* **Health log.** `nodes.jsonl` gets each node's hello every 30 s plus the host's uplink-loss
  counters. That gives availability and the reboot and reconnect history (WP 1.3).
* **Resilience.** A source that errors (for example UDP rebind after the network drops) restarts
  with backoff, and the gap is a marker.
* **Keep awake.** `record --keep-awake` runs `caffeinate -i -w <pid>` on macOS.
* README gets a storage table: about 470 MB/h for 9 links at 50 Hz.

**Acceptance.** A fast-emulated 2.5 h run produces 3 segments and reads back as one session. `analyze`
on it matches an unsegmented run. Disk-guard and health-log tests.

### WP 1.10 Placement planner

**Design.** `csi-akron plan [--config] [--band 2g|5g] [--out plan.png]`. For each 0.25 m cell of the
yard: the number of links whose first Fresnel ellipsoid (at the node height) covers it, and the distance
to the nearest link. Summary: the share of the yard within 1 m of ≥1 and ≥2 links. The second
matters because fusion needs k = 2 links. `--sim` adds the expected per-cell z for a walking person
from the simulator, labeled as a model. Compare layout A (triangle) and B (line) from two configs.

**Acceptance.** A PNG and summary for `config/yard.example.toml`. Fresnel radius in tests matches
DESIGN §3 (0.68 m at 15 m, 2.4 GHz).

### WP 1.11 Dashboard for field use

**Design.**
* **Token auth.** When bound to a non-loopback address, generate a random token at start and print
  the URL with `?token=…`. Every endpoint (pages, SSE, control POSTs) requires the token as a query
  parameter or cookie and answers 401 without it. Loopback needs no token unless `--token` is given.
* **Phone layout** for the protocol runner: large Next, Pause and label buttons, the current step's
  instructions in large type, a countdown.
* A connection-lost banner when SSE drops.
* Screen Wake Lock while a protocol runs.

**Acceptance.** Server tests for 401 without a token and 200 with it, including SSE. A screenshot of
the phone layout from the `dashboard-sim` preview at 375 px width.

### WP 1.12 Continuous integration

GitHub Actions: `uv sync` then `uv run pytest -q` on macOS and Linux. A second job installs
arduino-cli with the esp32 core (cached) and runs `firmware/build.sh compile`. The workflow file is
written by an agent. Pushing it is the user's call.

### WP 1.13 Field runbook

`docs/RUNBOOK.md` with one checklist per gate (G0-G5): what to bring, router state, the commands in
order, the tags to set, what to write in notes, showing a clock to the camera, the post-session
`inspect --check`, and copying data off the laptop. It is written from DESIGN §5 and
HARDWARE_SETUP.md and links to them rather than repeating them.

### WP 1.14 Session catalog

`csi-akron catalog [ROOT] [--csv out.csv]`: one row per session with name, start, duration, tags,
label counts by class, links seen, segments, notes and whether `--check` passed. Agents use it to
select sessions for analysis. Reads `meta.json` and `events.jsonl` only, so it is fast.

## 5. Detailed design: analysis milestones (after field gates)

Each analysis bead writes its numbers and figures to `reports/<wp>/` (gitignored) and its
conclusions to `docs/FINDINGS.md` (in git). Each conclusion names the sessions it rests on, so the
result can be traced and re-run.

### WP 2.1 Bring-up analysis and decisions (after G0)

Run `inspect --check` on the bench and in-place bring-up sessions. Record decisions as beads of type
`decision`, with rationale in their notes:

* which LTF to use for each link family, and whether `layout.py` needs a new layout
* whether router frames arrive as HT or legacy
* whether ESP-NOW works on 5 GHz on the C5 (the DESIGN §8 risk)
* measured rate, loss, RSSI and clock drift, and whether 50 Hz is sustainable

Update `config/yard.example.toml` defaults and the DESIGN §8 risk table with what was learned.
Fix decoder problems found on real data as new beads.

### WP 2.2 Calibrate the simulator against field data (after G1; refined after G2)

Fit the simulator's impairment parameters (`SNR_CAP_DB`, `AMP_JITTER`, AGC step, loss, uplink) so that
empty-yard feature distributions per link family match the baselines (median and MAD of log `var`
and `decorr`). After G2, check the size of person-crossing z-scores too. Report the fit quality. This
makes the planner (WP 1.10) and sim-based tuning more realistic, but sim results still aren't results.

### WP 3.1 Noise floor and thresholds (after G1)

* Per-link baseline distributions by time of day and wind.
* False alarms per hour at the defaults.
* A `sweep` (WP 1.8) over `z_on`, `min_on`, `fusion_k` and `feature` to find settings that meet a
  target rate, for example ≤1 false alarm per hour on baselines.
* Find links that are consistently noisy (vegetation, H4 early evidence) and propose excluding them
  or moving the nodes.
* Output: the recommended `[detection]` block and the evidence.

### WP 4.1 Person detection (Q1, H1) (after G2)

Run `report` on the person-walk sessions with the WP 3.1 thresholds. Recall vs offset distance
per link family with CIs, by activity (walk, jog, stand, crouch), latency, and link selectivity.
H1 is accepted if recall at 0-1 m is clearly above recall beyond 2-3 m and most crossings are detected.
Write the Q1 section of FINDINGS.md.

### WP 4.2 Video and camera-trap ground truth (tooling, can start now)

* `csi-akron labels import SESSION FILE.csv --clock-offset S`. The CSV holds `start,end,label,note`
  in camera time. The offset comes from a photo of a clock (DESIGN §8), or from `--sync "camera_time=host_time"`.
  Appends `interval` lines with `source: "video"` and attrs (WP 1.6). Never edits existing lines.
  A correction is a new line with `supersedes`.
* `csi-akron labels review SESSION --out review.csv` lists every detection with no matching label,
  and every label with no detection, in both host and camera time, as a checklist for a person
  going through the video.
* Test on sim sessions with labels removed and re-imported.

### WP 4.3 Animal detection and person-vs-animal classification (Q2, H2, H3) (after G2, G3)

* Animal recall by size class and node height.
* Build the event dataset from G2 and G3 sessions. Train softmax and forest models with
  leave-one-session-out CV. Report the confusion matrix, balanced accuracy with a CI, and feature
  importance.
* If needed, add features and test them the same way: gait cadence (spectral peak), track speed and
  extent from the RTI track, per-link-normalized size.
* Decide whether a trained model replaces the heuristic as the dashboard default. Record it as a
  decision bead.

### WP 5.1 Sweep plan (after WP 4.1)

From the Q1 results, pick the subset of protocol items that separated configurations best. Write
the G4 session list: one variable at a time, the node commands for each configuration
(`csi-akron node <ip> set band 5g`, …), the required tags, and a 5 min baseline after each change. It
goes in the G4 bead and RUNBOOK.md.

### WP 5.2 Configuration comparison (Q3) (after G4)

`report --by-tag band,mode,sound_hz,height,layout`, using paired comparisons against the baseline
recorded right after each change. Answer which band, link family, rate, height and layout work best,
with CIs, and note where the data can't tell them apart.

### WP 6.1 Unattended robustness (Q4, H4) (after G5)

* False alarms per hour over 24-72 h by hour of day and against wind and rain.
* Indoor activity against router-link alarms, using `--links peer` vs `router`.
* Node availability from `nodes.jsonl`.
* Wildlife detections cross-checked against the camera trap through `labels review`.
* Accept or reject H4.

### WP 6.2 Weather covariates (opt-in)

`csi-akron weather import FILE.csv` reads an hourly wind, gust and rain CSV the user downloads from a
weather service and attaches it to sessions as covariates. An automatic fetch by coordinates would
send the site's location to a third party. It is only built behind a config flag the user turns on,
and an agent asks before running it.

### WP 7.1 Findings report (after all analysis WPs)

`docs/FINDINGS.md`: Q1-Q4 answers, H1-H4 accepted or rejected with the evidence, a recommended
configuration, limitations (site-specific, small n, weather seen), and what to try next.

## 6. Risks to the plan

| Risk | Effect on the plan | Mitigation |
|------|--------------------|------------|
| Real C5 CSI layout or rates differ from what the code expects | M2 turns into decoder work | 1.5 makes it visible on day one. 2.1 owns the fix |
| ESP-NOW doesn't work on 5 GHz | Q3 band comparison covers router links only | Already planned as a fallback (DESIGN §8). 5.1 plans for it |
| Gap 1 turns out to matter a lot | Live detection before 1.1 lands has worse features | Recordings keep raw arrival times and `rx_ts_us`, so 1.1 applies to them retroactively. Run 1.2 early to size it |
| Too few repetitions for tight CIs | Q1 and Q3 conclusions are weak | 1.7 shows CIs. 5.1 spends repetitions where CIs are widest |
| Animal sessions are hard to stage | Q2 and H3 rest on little data | Video and camera trap (4.2). Pool G3 and G5 wildlife |
| Agent work conflicts in shared files | Merge pain | Ownership table §3.4. One writer per file at a time |

## 7. Out of scope

* Phase-based CSI processing. DESIGN §6 deliberately uses amplitude only.
* More than three nodes or other boards.
* Cloud services or remote dashboards.

## 8. Bead index

Created 2026-11-29. "Waits on" lists blocking dependencies only. Coordination links (`related`) are
in each bead. Parent-child links put each bead under its epic.

| WP | Bead | Pri | Labels | Title | Waits on |
|----|------|-----|--------|-------|----------|
| epic | `csi-8qc` | P1 | agent | **M1 Pre-field tooling and hardening** |  |
| 1.1 | `csi-5bb` | P1 | agent | Per-node clock recovery from rx_ts_us | 1.2 `csi-j0j` |
| 1.2 | `csi-j0j` | P1 | agent | Simulator: emulate firmware batching and uplink jitter |  |
| 1.3 | `csi-80q` | P2 | agent, needs-hardware | Firmware robustness for multi-day runs |  |
| 1.4 | `csi-7ej` | P2 | agent, needs-hardware | Firmware update over the LAN (OTA) | 1.3 `csi-80q` |
| 1.5 | `csi-e4k` | P1 | agent | Automated bring-up check (inspect --check) |  |
| 1.6 | `csi-auq` | P1 | agent | Structured ground-truth attributes (label attrs) |  |
| 1.7 | `csi-90m` | P1 | agent | Stratified evaluation and report (csi-akron report) | 1.6 `csi-auq` |
| 1.8 | `csi-1gu` | P1 | agent | Feature cache and fast parameter sweeps |  |
| 1.9 | `csi-07p` | P2 | agent | Long-run recording: segments, disk guard, health log | 1.1 `csi-5bb` |
| 1.10 | `csi-m7l` | P3 | agent | Placement planner (csi-akron plan) |  |
| 1.11 | `csi-bq9` | P1 | agent | Dashboard field use: token auth and phone layout |  |
| 1.12 | `csi-2vd` | P2 | agent | CI: pytest and firmware compile on GitHub Actions |  |
| 1.13 | `csi-5ds` | P2 | agent | Field runbook (docs/RUNBOOK.md) |  |
| 1.14 | `csi-98r` | P3 | agent | Session catalog (csi-akron catalog) |  |
| 4.2 | `csi-v2l` | P2 | agent | Video and camera-trap ground-truth tools (labels import/review) |  |
| 6.2 | `csi-0hw` | P3 | agent | Weather covariates import (opt-in) |  |
| epic | `csi-wpc` | P1 | human | **Field campaign gates G0-G5 (human)** |  |
| G0 | `csi-4yy` | P1 | human | G0: flash, provision, router setup, bench and in-place bring-up |  |
| G1 | `csi-v2g` | P1 | human | G1: empty-yard baselines | G0 `csi-4yy`, 2.1 `csi-06r` |
| G2 | `csi-916` | P1 | human | G2: scripted person-walk sessions | G1 `csi-v2g`, 1.6 `csi-auq`, 1.11 `csi-bq9` |
| G3 | `csi-jan` | P2 | human | G3: animal sessions with video | G1 `csi-v2g`, 1.6 `csi-auq` |
| G4 | `csi-bc8` | P2 | human | G4: configuration sweep sessions | 5.1 `csi-z31` |
| G5 | `csi-wvv` | P2 | human | G5: unattended 24-72 h run | G1 `csi-v2g`, 1.3 `csi-80q`, 1.9 `csi-07p` |
| epic | `csi-vry` | P2 | agent | **Analysis and findings M2-M7** |  |
| 2.1 | `csi-06r` | P1 | agent | Bring-up analysis and decisions (LTF, band, rates) | G0 `csi-4yy`, 1.5 `csi-e4k` |
| 2.2 | `csi-rwb` | P3 | agent | Calibrate the simulator against field data | G1 `csi-v2g` |
| 3.1 | `csi-aon` | P1 | agent | Noise floor and detection thresholds from baselines | G1 `csi-v2g`, 1.8 `csi-1gu`, 1.7 `csi-90m` |
| 4.1 | `csi-i89` | P1 | agent | Person detection vs distance and activity (Q1, H1) | G2 `csi-916`, 3.1 `csi-aon`, 1.7 `csi-90m` |
| 4.3 | `csi-b7d` | P2 | agent | Animal detection and person-vs-animal classifier (Q2, H2, H3) | G2 `csi-916`, G3 `csi-jan`, 4.2 `csi-v2l`, 1.7 `csi-90m` |
| 5.1 | `csi-z31` | P2 | agent | Configuration sweep plan for G4 | 4.1 `csi-i89` |
| 5.2 | `csi-mn4` | P2 | agent | Configuration comparison (Q3) | G4 `csi-bc8`, 1.7 `csi-90m` |
| 6.1 | `csi-d68` | P2 | agent | Unattended robustness (Q4, H4) | G5 `csi-wvv`, 4.2 `csi-v2l`, 1.8 `csi-1gu` |
| 7.1 | `csi-f40` | P2 | agent | Findings report (docs/FINDINGS.md) | 2.1 `csi-06r`, 3.1 `csi-aon`, 4.1 `csi-i89`, 4.3 `csi-b7d`, 5.2 `csi-mn4`, 6.1 `csi-d68` |

## 9. Working with the beads

```bash
bd ready --label agent
```

```bash
bd show <id>
```

```bash
bd graph <epic-id>
```

```bash
bd blocked
```
