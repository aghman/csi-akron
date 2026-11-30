# csi-akron

Experiments in detecting people and animals outdoors with Wi-Fi channel state information (CSI),
using three Seeed XIAO ESP32-C5 boards and an ASUS ZenWiFi AX (XT8) mesh.

* **[docs/DESIGN.md](docs/DESIGN.md)** - the experiment: questions, topology, variables, session protocol, metrics, risks
* **[docs/HARDWARE_SETUP.md](docs/HARDWARE_SETUP.md)** - flash and provision the boards, router settings, placement, bench checks
* **[docs/PROTOCOL.md](docs/PROTOCOL.md)** - wire format, node commands, session file format
* **[docs/WORKPLAN.md](docs/WORKPLAN.md)** - workplan, detailed design of the remaining work, and the beads (`bd ready --label agent`) that track it

## How it works

Each node runs the same firmware (`firmware/csi_node`) and both **generates** and **measures** Wi-Fi traffic:

* **Router links (R→Nk).** The node pings the XT8 at 50 Hz and captures CSI from the replies.
* **Peer links (Ni→Nj).** The node broadcasts a 50 Hz ESP-NOW "sounding" frame at a fixed rate.
  The other nodes capture its CSI.

Three nodes plus the router give up to 9 links across the yard. CSI streams to the laptop over the
same Wi-Fi (UDP, auto-discovered) or over USB. The host package (`src/csiakron`) records sessions,
runs the detector (per-link motion z-scores → k-of-n fusion → events → localization and
person/animal classification), serves a live dashboard, and scores results against ground-truth labels.

A built-in **simulator** produces frames in the exact firmware format, so everything can be run
and tuned before the boards are outside.

## Quick start: no hardware

```bash
uv sync
```

```bash
uv run csi-akron live --sim scenarios/example.toml --open
```

That opens the dashboard on a simulated yard: a person crosses, another stops mid-yard, a dog
wanders, a cat passes, and someone moves around indoors. You get the map with link activity and a
location heat map, the fused yard score with detections and ground truth, per-link amplitude
waterfalls, and the protocol runner.

Offline workflow on simulated data:

```bash
uv run csi-akron simulate --scenario random --count 5 --duration 600 --out sessions/sim
```

```bash
uv run csi-akron evaluate sessions/sim --compare "all;peer;router"
```

```bash
uv run csi-akron train sessions/sim --out model.json --cv
```

```bash
uv run csi-akron plot sessions/sim/<session>
```

## With the boards

```bash
firmware/build.sh upload /dev/cu.usbmodem1101
```

```bash
uv run csi-akron provision /dev/cu.usbmodem1101 id=1 name=n1-patio ssid=YardSense pass=secret
```

```bash
cp config/yard.example.toml config/yard.toml
```

Edit `config/yard.toml` with your measured positions, then:

```bash
uv run csi-akron nodes
```

```bash
uv run csi-akron live --open
```

To use a phone in the yard as the labeling and protocol remote, bind to the LAN:
`--host 0.0.0.0`. The dashboard has no authentication, so only do this on a network you trust.

## Commands

| command | what it does |
|---------|--------------|
| `live` | dashboard on nodes (`--udp`, default), USB (`--serial PORT`), `--sim [scenario]` or `--replay SESSION`. `--record NAME` records |
| `record NAME` | headless recording (add `--dashboard` for the UI) |
| `nodes` | list nodes announcing on the LAN |
| `node TARGET CMD` | send one command to a node over serial or UDP (`status`, `get`, `set sound_hz 100`, …) |
| `provision TARGET k=v …` | set keys, save, reboot |
| `simulate` | write simulated sessions, or `--udp HOST:PORT` to emulate nodes on the network |
| `inspect SESSION` | per-link rate, loss, RSSI and CSI layouts. Per node: clock drift, uplink delay, and timing agreement between receivers. The bring-up check |
| `analyze SESSION…` | run the detector offline. Print events and metrics against labels. `--clock arrival` uses datagram arrival times instead of the recovered node clock |
| `evaluate SESSION…` | compare link sets (e.g. router vs peer) on the same recordings |
| `train SESSION…` | train the person/animal/none classifier (`--cv` = leave-one-session-out) |
| `plot SESSION` | overview, per-link waterfall, map and link-quality PNGs |
| `protocols` | list or `--show` the scripted session protocols in `protocols/` |

## Repository layout

```
firmware/csi_node/      Arduino sketch for the XIAO ESP32-C5 (ESP-IDF 5.5 APIs); firmware/build.sh
src/csiakron/           host package
  wire.py layout.py     frame format, CSI buffer -> subcarriers
  ingest.py live.py     UDP / serial / replay / sim sources, live pipeline
  clock.py              per-node clock recovery from the nodes' µs counters
  dsp.py detect.py      conditioning, features, baselines, detection, fusion, events
  rti.py classify.py    localization heat map, event classification
  evaluate.py           metrics against ground truth
  sim.py emulate.py     yard channel simulator, UDP node emulator
  server.py web/        dashboard (stdlib HTTP + SSE, vanilla JS)
  plots.py cli.py
config/                 site geometry and detection parameters
protocols/              scripted session protocols (auto-labeled)
scenarios/              simulator scenarios
tests/                  pytest suite (includes a firmware/host wire-format contract test)
```

## Status and limitations

* The firmware compiles for the XIAO ESP32-C5 (arduino-esp32 3.3.12 / ESP-IDF 5.5.5) but has
  **not yet run on the boards**. The first hardware session should be the bring-up protocol.
* The ESP-IDF CSI docs aren't fully updated for the C5. The decoder handles the documented
  layouts and degrades to generic segments. `inspect` shows what the boards actually report.
* The simulator is a physics-lite model for development and placement planning. Its detection
  rates are not predictions.
* The person-vs-animal classifier starts as an uncalibrated heuristic. Real accuracy needs labeled
  phase 2-3 sessions and `csi-akron train`.

## Development

```bash
uv run pytest -q
```

```bash
firmware/build.sh compile
```
