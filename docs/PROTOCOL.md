# Wire protocol and file formats

Source of truth: `firmware/csi_node/wire.h` (C) and `src/csiakron/wire.py` (Python).
`tests/test_wire.py` fails if the two disagree on struct sizes, field order, magics or ports.
Everything is little-endian.

## Ports and datagrams

| Direction | Port | First 4 bytes | Payload |
|-----------|------|---------------|---------|
| node → LAN broadcast | 5566 | `CSIH` | JSON status ("hello"), every 2 s |
| node → subscriber | 5566 | `CSIB` | batch of CSI frames (binary, below) |
| node → sender | (reply) | `CSIR` | JSON command reply |
| host → node | 5567 | `CSUB` | `{"port": 5566, "ttl": 15}`: stream to me for `ttl` seconds |
| host → node | 5567 | `CCMD` | a command line, e.g. `set sound_hz 100` |

Discovery: the host listens on 5566. When it hears a node's `CSIH`, it sends `CSUB` to that node's
IP on 5567 and renews it every 5 s. A node streams to the most recent subscriber until the
subscription expires. A fixed `host` setting on the node bypasses this.

## CSIB batch

| offset | size | field |
|--------|------|-------|
| 0 | 4 | magic `CSIB` |
| 4 | 1 | version (1) |
| 5 | 1 | node id |
| 6 | 2 | number of frames |
| 8 | 4 | batch number (gaps = lost datagrams) |
| 12 | 4 | node uptime (ms) |
| 16 | 4 | cumulative frames dropped on the node |
| 20 | … | frames |

Batches are at most 1460 bytes and are flushed at least every 40 ms.

## Frame (36-byte header + CSI)

| offset | size | field | notes |
|--------|------|-------|-------|
| 0 | 1 | ver | 1 |
| 1 | 1 | hdr_len | 36. Readers skip extra header bytes from newer firmware |
| 2 | 2 | csi_len | bytes of CSI after the header |
| 4 | 1 | rx_node | receiving node id |
| 5 | 1 | src_kind | 0 other, 1 AP (router link), 2 peer sounding |
| 6 | 1 | tx_node | sounding transmitter id (peer links), else 0 |
| 7 | 1 | flags | bit0 first word invalid, bit1 12-bit raw (force-LLTF), bit2 group-addressed |
| 8 | 6 | src_mac | |
| 14 | 1 | rssi | dBm, signed |
| 15 | 1 | noise_floor | dBm, signed |
| 16 | 1 | channel | primary |
| 17 | 1 | second | secondary channel (HT40), else 0 |
| 18 | 1 | rx_format | `cur_bb_format`: 0 11b, 1 11g/a, 2 HT, 3 VHT, 4 HE-SU … |
| 19 | 1 | rate | |
| 20 | 2 | sig_len | |
| 22 | 2 | reserved | |
| 24 | 4 | tx_seq | sounding sequence number (peer), 802.11 sequence number (AP) |
| 28 | 4 | rx_ts_us | receiver-local µs timestamp (wraps every ~71 min) |
| 32 | 4 | frame_no | per-node output counter |
| 36 | csi_len | CSI | int8 pairs: **imaginary, then real**, per subcarrier |

CSI layout as decoded by `layout.py`: 64-subcarrier LTF segments in FFT order (0..31, −32..−1),
concatenated L-LTF, HT-LTF, STBC-HT-LTF. A 256-byte buffer is L-LTF + HT-LTF (HT20). Occupied
subcarriers: L-LTF ±1..26 (52), HT-LTF ±1..28 (56).

## Sounding frame (ESP-NOW payload)

`SND1`, tx_node (u8), version (u8), rate_hz (u16), seq (u32), uptime_ms (u32). That's 16 bytes,
broadcast at HT20 MCS0 with no ACK and no retries. Receivers find the magic inside the action-frame
body and report `tx_node` and `seq`.

## Serial output (USB, 921600 baud nominal)

| line | meaning |
|------|---------|
| `CSIB <base64>` | a CSIB batch, as above |
| `CSIH {json}` | status, every 2 s |
| `RES {json}` | reply to a command line typed into the port |
| `# text` | log |

Commands, over serial or `CCMD`: `help`, `status`, `get`, `set <key> <value>`, `save`, `reboot`,
`factory`. The keys are listed in `HARDWARE_SETUP.md`. `get` masks the Wi-Fi password.

## Session directory

```
sessions/20261129-101500_person-walks/
  meta.json          {"name", "created", "tags", "notes", "site": {...}, "nodes": {...}, "n_frames", "t_first", "t_last", ...}
  frames.bin         "CSR1" then records: <f8 arrival_ts><u2 len><frame bytes>
  events.jsonl       ground truth and markers
  detections.jsonl   events the live detector produced
```

### Frame times

`frames.bin` stores the host time each frame arrived (its datagram's receive time, shared by all
frames of a batch and shifted by uplink delay). Readers recover each frame's time from the node's
own counter, `rx_ts_us`, by default (`Session.iter_frames(clock="fit")`, `src/csiakron/clock.py`):

* Per node, `rx_ts_us` is unwrapped to 64 bits (it wraps every 71.6 min).
* The lower envelope of arrival time minus node time is fitted over a sliding 120 s window,
  giving a clock offset and drift.
* A reboot (`frame_no` falls back, or the counter jumps out of step with arrival time) restarts
  the fit.

The live pipeline runs the same recovery after recording, so live and offline agree. Recovered
times keep the uplink's smallest delay, a constant of a few ms per node that no host-side method
can separate from clock offset.

`clock = "arrival"` in `[detection]`, or `--clock arrival`, uses the arrival times instead.
`inspect` reports per node:

* the counter's zero time (its offset), the drift in ppm and the fit residual;
* the uplink delay distribution;
* for soundings heard by two receivers, the time difference per receiver pair, which should be
  near zero.

`events.jsonl` lines:

```json
{"t": 1764440100.12, "kind": "label", "label": "person", "state": "start", "note": "cross N2-N3", "source": "protocol", "actor": "protocol"}
{"t": 1764440112.40, "kind": "label", "label": "person", "state": "stop",  "source": "protocol", "actor": "protocol"}
{"t": 1764440200.00, "kind": "marker", "note": "neighbor mowing"}
{"kind": "interval", "label": "animal", "t0": 1764440300.0, "t1": 1764440340.5, "note": "deer, from camera trap"}
```

Labels are `empty`, `person`, `animal`, `person+animal` and `other`. Start/stop pairs match on
(label, actor). Append `interval` lines after reviewing video to add or correct ground truth.
`analyze`, `evaluate` and `train` read them.
