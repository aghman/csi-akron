# Experiment design: detecting people and animals in a yard with Wi-Fi CSI

This document defines what the experiment is trying to learn, how the hardware is
arranged, which variables are changed, how sessions are run and labeled, and how
results are scored. The software in this repo exists to execute this plan.

## 1. Questions

| # | Question | Answered by |
|---|----------|-------------|
| Q1 | Can CSI from ESP32-C5 links detect a **person** moving in an outdoor yard? At what distance from a link, and with how many false alarms per hour? | Phases 1, 2, 5 |
| Q2 | Can it detect **animals** (dog-sized, cat-sized, wildlife), and can it tell them apart from people? | Phases 3, 5 |
| Q3 | Which configuration works best: 2.4 vs 5 GHz, router links vs node-to-node links, sounding rate, node height, node placement? | Phase 4 |
| Q4 | How robust is it to wind, rain, time of day, indoor activity near the router and other Wi-Fi traffic? | Phases 1, 5 |

Working hypotheses (to confirm or reject, not assumptions):

* H1: A walking adult who crosses within about 1 m of a node-to-node link is detected on most crossings.
  Detection gets much weaker beyond about 2-3 m from every link, because outdoors there are few
  reflecting surfaces to carry the disturbance to the receiver.
* H2: Dogs over roughly 15 kg are detectable near links, especially with nodes mounted low (0.3-0.5 m).
  Cats and squirrels are mostly below the noise floor.
* H3: People and dogs differ in perturbation size, RSSI shadowing depth and gait spectrum enough
  for a simple classifier to beat chance clearly. It will not be perfect.
* H4: Wind moving vegetation inside the links' Fresnel zones is the main source of false alarms.

## 2. Hardware

| Item | Role |
|------|------|
| 3 × Seeed XIAO ESP32-C5 with the included U.FL antennas | Sensing nodes N1, N2, N3: CSI receivers *and* sounding transmitters |
| ASUS ZenWiFi AX (XT8) AiMesh | Access point for all nodes. Opportunistic CSI source (router → node links). Carries the data back to the host |
| Laptop (macOS) on the same LAN | Runs `csi-akron`: ingest, recording, detection, dashboard |
| USB-C power banks or outdoor USB supplies | Node power in the yard |
| Non-metallic weather cover (plastic box or zip bag) and a stake or post | Node mounting. Keep the antenna vertical and the same orientation on every node |
| Optional: phone or camera trap | Ground truth for unattended and animal sessions |

## 3. Sensing topology

```
                      far fence
   ┌──────────────────────────────────────────────┐
   │   N2 ●━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━● N3   │      ━━  node↔node ESP-NOW links (6 directed)
   │       ┃╲                             ╱┃       │      ┈┈  router→node links (3)
   │       ┃  ╲        sensing area     ╱  ┃       │
   │       ┃    ╲                     ╱    ┃       │
   │       ┃      ╲                 ╱      ┃       │
   │       ┃        ╲             ╱        ┃       │
   │       ┃          ━━━━● N1━━━          ┃       │
   │        ┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┊┈┈┈┈┈┈┈┈┈┈┈┈┈┈        │
   └────────────────────────[R]───────────────────┘  house wall (XT8 node at a yard-facing window)
```

Every node runs the same firmware and produces two kinds of links:

1. **Router links (R→Nk).** Each node associates with the XT8 node nearest the yard and pings the
   gateway at a fixed rate (default 50 Hz). CSI is captured from the router's replies.
   Cost: nothing extra to deploy. Risks: you don't control the router's transmit rate, beamforming
   or power. The path also starts *inside the house*, so indoor activity near the router shows up
   on these links.
2. **Peer links (Ni→Nj).** Each node broadcasts a small ESP-NOW "sounding" frame at a fixed rate
   (default 50 Hz, fixed PHY rate HT20 MCS0, no retries). The other two nodes capture its CSI.
   Three nodes give 6 directed links, i.e. 3 node pairs each measured in both directions. The two
   directions should agree (reciprocity), which is a useful sanity check.

All nodes stay associated with the router. That keeps ESP-NOW on the router's channel and lets
CSI stream to the host over UDP. Every sounding frame carries `(tx_node, seq)`. Two receivers that
caught the same frame have measured the same instant, which lines up the links in time.

Firmware modes: `both` (default), `router` (router links only), `mesh` (peer links only) and
`standalone` (no router: fixed channel, serial output, for bench tests or a router-free control).

### Placement guidance

* **Links must cross the area you care about.** The strongest response comes when a target
  is inside the first Fresnel zone of a link. At the link midpoint the zone radius is
  `r = √(λ·d/4)`: 0.68 m for a 15 m link at 2.4 GHz and 0.47 m at 5 GHz.
* Start with the triangle above: N1 near the house, N2 and N3 at the far corners, each 8-20 m apart.
  Put the XT8 node, or an AiMesh satellite, at a yard-facing window. Low-E glass and brick reduce
  router-link SNR a lot.
* **Height** is an experiment variable. Use 1.0 m for people. Try 0.3-0.5 m for animals, which puts
  a dog's torso in the Fresnel zone.
* Keep links clear of trees and shrubs where you can (see H4). Note vegetation inside links in the session notes.
* Measure node positions in meters relative to a corner of the house and record them in
  `config/yard.toml`. The dashboard map and localization use them.

## 4. Variables

| Kind | Variable | Levels |
|------|----------|--------|
| Independent | Band | 2.4 GHz (default: better range and wall penetration), 5 GHz (more sensitive to small motion, shorter range) |
| Independent | Link family | router only, peer only, both |
| Independent | Sounding / ping rate | 25, 50, 100 Hz |
| Independent | Node height | 0.3 m, 1.0 m |
| Independent | Layout | A (triangle), B (a line of nodes along a path, e.g. a gate) |
| Independent | Target | empty, person walk / jog / stand / crouch, dog, cat, wildlife (opportunistic), person + dog |
| Controlled | Channel | fixed, not Auto (e.g. 2.4 GHz ch 1/6/11, 5 GHz ch 36-48) |
| Controlled | Bandwidth | 20 MHz |
| Controlled | Router features | beamforming off, roaming assistant off, airtime fairness off (see `HARDWARE_SETUP.md`) |
| Controlled | Node PHY | node associates as 802.11n (HT), never 802.11ax, so router frames always carry HT/legacy CSI |
| Controlled | TX power, antenna orientation | fixed for the whole campaign |
| Recorded covariates | Weather (wind, rain, temperature), people indoors near the router, time of day | session notes and tags |
| Dependent | See §7 (metrics) | |

## 5. Session protocol

Each recording is a **session**: a directory with raw frames, metadata, ground-truth labels and
detector output (see `docs/PROTOCOL.md`). Scripted sessions follow a protocol file in `protocols/`.
The dashboard steps through it (open it on a phone in the yard). Every step is labeled
automatically with host-clock timestamps.

| Phase | Purpose | Protocol file | Notes |
|-------|---------|---------------|-------|
| 0. Bring-up | Every node streams. Both link families appear. Rates, loss and CSI layout are as expected | `protocols/bringup.toml` | On the bench first, then in place. Run `csi-akron inspect` on the session |
| 1. Baseline | Empty-yard noise floor | `protocols/baseline.toml` | At least 3 × 10 min at different times of day, including one windy day. Nobody in the yard. Note indoor activity |
| 2. Scripted person | Detection vs distance and activity | `protocols/person_walks.toml` | Cross each link at its midpoint. Walk parallel to a link at 0/1/2/4 m. Enter and exit. Stand still, crouch, jog. ≥5 repetitions per item |
| 3. Animal | Dog detection and person-vs-dog separation | `protocols/animal.toml` | The handler stands still *outside* the sensing area, or is indoors, while the dog moves on a long lead or free-roams. Otherwise the handler's motion contaminates the label. Video is strongly recommended |
| 4. Configuration sweep | Answer Q3 | repeat a subset of phase 2 (and 3) | One variable at a time. Re-run a 5 min baseline after every change. Tag each session (`band=5g`, `height=0.3`, ...) |
| 5. Unattended | False alarms per hour, weather, wildlife | free-running `csi-akron record` | 24-72 h. A camera trap gives ground truth for whatever the detector flags |

Ground-truth labels are intervals `(t_start, t_end, label, note)`. The label set is `empty`, `person`,
`animal`, `person+animal` and `other`, with an optional free-text note such as "dog, 25 kg" or "walk N2→N3".
Labels come from the protocol runner, the dashboard label buttons, or are added afterwards from
video review (`events.jsonl` is plain JSON lines).

## 6. Signal processing and detection

```
 frames ──► decode CSI ──► per-link conditioning ──► motion features ──► baseline z-scores ──► per-link detection ──► fusion ──► events ──► classify + localize
            (LTF split,     (|H|, per-packet         (1 s windows,      (robust median/MAD,   (hysteresis)          (k-of-n
             null masking)   AGC normalization,       0.2 s hop)         slow adaptation               links agree)
                             outlier rejection,
                             resample to fs)
```

* **Decode.** Each subcarrier is an int8 imaginary/real pair. The buffer is split into LTF segments
  (L-LTF, HT-LTF) from its length and PPDU format. Words flagged invalid are masked, and null and
  guard subcarriers are dropped. The router mixes legacy and HT frames, so links default to the L-LTF,
  which both frame types carry.
* **Conditioning.** Amplitude only: phase from a single antenna carries a random per-packet offset
  that we cannot remove reliably. Each packet is normalized by its mean amplitude to cancel AGC gain
  steps. Hampel outlier rejection follows, then resampling to a uniform grid.
* **Features (per link, per window):**
  * `var`: mean over subcarriers of the temporal standard deviation of normalized amplitude. This is the main motion score.
  * `decorr`: 1 − mean correlation between each packet and the window mean (similar to esp-radar's "wander").
  * `pca`: energy of the first principal component.
  * Spectral band energies of the first PC (0.3-2, 2-6, 6-15 Hz) and centroid, used for gait and classification.
  * `rssi` mean and drop against the baseline, i.e. body shadowing.
* **Baseline.** Each feature becomes a robust z-score against an empty-yard baseline (median and
  1.4826·MAD). The baseline comes from an explicit calibration and then adapts slowly (time constant
  about 10 min) only while nothing is detected, so it follows wind and temperature drift without
  absorbing targets.
* **Detection.** Per link: hysteresis, on at `z ≥ 4` for 2 windows and off at `z < 2` for 5 windows.
  Fusion: the yard score is the k-th largest link z-score (default k = 2). An event therefore needs
  two links to agree, which suppresses single-link glitches. Links can be included or excluded by
  family, e.g. drop router links when the house is busy.
* **Localization (coarse).** Radio-tomographic style: each link spreads its z-score over an
  ellipse-shaped weight around its line, and the sum over links gives a heat map of the yard. With
  9 links this indicates a region, not a precise position.
* **Classification.** Per event, features such as duration, peak and mean z, number of links, RSSI
  drop and spectral shape feed (a) an uncalibrated heuristic baseline and (b) a classifier trained on
  labeled sessions. The trained classifier is either the built-in softmax regression or a
  random forest when scikit-learn is installed. Person vs animal (Q2) is the hardest part of the
  study. Treat the heuristic as a placeholder until phase 2 and 3 data exist.

## 7. Metrics

* **Detection (event level):** recall = ground-truth intervals overlapped by a detection; precision;
  **false alarms per hour** during `empty` intervals; detection latency, i.e. time from label start to
  event start; and temporal IoU.
* **By condition:** recall vs distance from the nearest link, by target, band, link family and height.
  `csi-akron evaluate --compare "all;peer;router"` answers the link-family question on the same recordings.
* **Classification:** confusion matrix and balanced accuracy for person / animal, with
  **leave-one-session-out** cross-validation so the model is never tested on the session it was trained on.
* **Signal quality:** packets per second and loss per link (sounding `seq` gaps = over-the-air loss,
  `frame_no` gaps = uplink loss), RSSI, and the baseline z-score spread.

## 8. Risks and confounders

| Risk | Mitigation |
|------|------------|
| Wind and vegetation cause false alarms | Slow baseline adaptation, k-of-n fusion, keep links clear of foliage, log the wind, run windy baselines |
| Router behavior: rate adaptation, beamforming, band steering, AiMesh roaming, roaming assistant kicking weak clients | Fixed channel and 20 MHz, beamforming off, roaming assistant off, lock BSSID on nodes, node forced to 802.11n, peer links as the controlled reference |
| Indoor activity near the router disturbs router links | Put the router or satellite at a window, note indoor activity, evaluate with `--links peer` |
| AGC gain steps | Per-packet amplitude normalization. RSSI kept as a separate feature |
| C5 CSI layout differs from the generic table in the ESP-IDF docs (the docs page warns it is not updated for the C5) | Decoder keys on buffer length and PPDU format, masks nulls statistically, and `csi-akron inspect` reports the layouts seen during bring-up |
| ESP-NOW on 5 GHz channels on the C5 is not confirmed by the docs | Bring-up step checks that peer links appear when associated on 5 GHz. Otherwise use router links only on 5 GHz |
| Shared airtime: up to 3 × (sounding + ping) | 50 Hz defaults ≈ 6% airtime on a 20 MHz 2.4 GHz channel. Use a dedicated IoT SSID or channel if the home network suffers |
| Handler contaminates animal labels | Handler still and outside the area, or indoors. Video review |
| Clock alignment with video | Host clock is the reference. Show a clock (e.g. time.is) to the camera at the start of each session |
| Privacy | Sense only your own property. Links that cross a neighbor's yard or a public path will detect people there too |
