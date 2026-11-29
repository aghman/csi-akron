# Hardware setup

This covers flashing the three XIAO ESP32-C5 boards, configuring the ZenWiFi AX, placing the
nodes, and the bench checks to run before going outside.

## 1. Toolchain

The firmware is an Arduino sketch built with `arduino-cli`. It needs esp32 core **3.3.5 or newer**,
which brings ESP-IDF 5.5 with C5 support and CSI enabled. Core 3.3.12 compiles it cleanly.

```bash
arduino-cli core update-index
```

```bash
arduino-cli core install esp32:esp32
```

```bash
firmware/build.sh compile
```

The host tools are a Python package managed with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

## 2. Flash each board

1. **Attach the included antenna to the U.FL connector first.** Don't transmit without an antenna.
2. Connect the board over USB-C and find its port:
   ```bash
   firmware/build.sh ports
   ```
3. Flash it:
   ```bash
   firmware/build.sh upload /dev/cu.usbmodem1101
   ```
   If the upload can't connect, hold **BOOT**, tap **RESET**, release **BOOT**, then retry.

Optional: to bake Wi-Fi credentials into the build instead of setting them per board, create
`firmware/csi_node/secrets.h`. The file is gitignored.

```c
#define DEFAULT_SSID "YardSense"
#define DEFAULT_PASS "your-password"
```

## 3. Provision each board

Every node needs a unique `id` (1, 2, 3), matching `[[nodes]]` in `config/yard.toml`. Settings
are applied in a safe order, saved to flash (NVS), and the board reboots:

```bash
uv run csi-akron provision /dev/cu.usbmodem1101 id=1 name=n1-patio ssid=YardSense pass=your-password band=2g
```

Check it:

```bash
uv run csi-akron node /dev/cu.usbmodem1101 status
```

All settings (`csi-akron node <port> help` lists them):

| key | default | meaning |
|-----|---------|---------|
| `id` | from MAC | node id 1-254. **Set it explicitly.** |
| `name` | | label shown on the dashboard |
| `ssid`, `pass` | | network to join |
| `bssid` | | lock to one AiMesh node (`aa:bb:cc:dd:ee:ff`, or `none`) |
| `band` | `2g` | `2g`, `5g` or `auto` |
| `mode` | `both` | `both` (router + peer links), `router`, `mesh`, `standalone` (no AP, serial only) |
| `ch` | 6 | channel for `standalone` mode |
| `sound_hz` | 50 | ESP-NOW sounding rate (peer links). Applied live |
| `ping_hz` | 50 | gateway ping rate (router links). Applied live |
| `bw` | 20 | 20 or 40 MHz |
| `phy` | `n` | `n` = associate as 802.11n so router frames carry HT/legacy CSI. `ax` allows Wi-Fi 6 |
| `txpwr` | 0 | max TX power in dBm, 0 = driver default. Keep it fixed for the whole campaign |
| `serial`, `udp` | 1, 1 | where CSI goes (serial only while a USB host is attached) |
| `host`, `port` | auto, 5566 | fixed host IP instead of auto-discovery |
| `promisc` | 1 | promiscuous receive, so every peer sounding frame is seen |
| `force_lltf` | 0 | C5 12-bit forced-LLTF mode (experimental) |
| `accept_other` | 0 | also emit CSI from unknown transmitters |
| `led` | 2 | user LED (GPIO27): 0 off, 1 active-high, 2 active-low |

LED patterns: fast blink = not associated. Double blip = associated, no host subscribed yet.
Single blip every 2 s = streaming.

## 4. ZenWiFi AX (XT8) settings

Menu names differ between Asuswrt versions, so treat these as what to look for rather than exact
paths. Note down what you change so you can restore it after the campaign.

| Setting | Recommendation | Why |
|---------|----------------|-----|
| Network for the nodes | The main network, or a dedicated 2.4 GHz SSID. **If you use a Guest / IoT network, the laptop must be on the same one, or "Access Intranet" must be on.** | Nodes stream UDP to the laptop. Client isolation silently blocks it |
| 2.4 GHz control channel | Fixed (1, 6 or 11), not Auto | Channel changes reset every baseline |
| 2.4 GHz channel bandwidth | 20 MHz | Matches the nodes' HT20 configuration |
| Roaming assistant (Professional tab) | Disable, or set it below the nodes' RSSI (e.g. −85 dBm) | The default (≈ −70 dBm) kicks weak clients, i.e. yard nodes |
| Explicit Beamforming / Universal Beamforming | Disable during experiments | Beamforming changes the router→node channel estimate whenever its steering updates |
| Airtime Fairness, Target Wake Time | Disable | Keep the router's transmit timing regular |
| AiMesh | Lock nodes to one AiMesh node with `bssid=` (the BSSID of its 2.4 GHz radio) | Roaming between mesh nodes changes the router-link geometry |
| DHCP | Reserve addresses for the three nodes (optional) | Stable IPs in logs |

For 5 GHz experiments: use the 5 GHz-1 band (channels 36-48), set the nodes to `band=5g`, and
remember the XT8 uses 5 GHz-2 for backhaul by default. The ESP-IDF docs don't confirm that ESP-NOW
works on 5 GHz channels on the C5. The bring-up protocol checks whether peer links appear. If they
don't, run 5 GHz sessions with `mode=router`.

## 5. Bench check (before going outside)

1. One board over USB, no network needed:
   ```bash
   uv run csi-akron live --serial /dev/cu.usbmodem1101 --open
   ```
   With a single node in `mode=both` you see `R->N1` once it associates. To see peer links on the bench,
   connect two boards: `--serial` can be given more than once.
2. All boards on Wi-Fi:
   ```bash
   uv run csi-akron nodes
   ```
   lists every node's IP, channel, AP RSSI and counters. Then start the dashboard on UDP:
   ```bash
   uv run csi-akron live --open
   ```
3. Run the **Bring-up check** protocol from the dashboard while recording, then:
   ```bash
   uv run csi-akron inspect sessions/<that-session>
   ```
   Check per link: rate ≈ `sound_hz` / `ping_hz`, sounding loss under a few %, and the CSI layouts seen.
   The decoder expects `HT len=256 [lltf,htltf]` for both families. If a link shows something else
   (for example `len=128 [htltf]` is fine, while `[seg0,seg1]` means an unknown layout), note it.
   Detection still works on generic segments, but tell the analysis which LTF to use (`ltf` in the config).

## 6. Placement in the yard

* Measure each node's position (meters from a house corner) and enter it in `config/yard.toml`.
  Start from `config/yard.example.toml`.
* Mounting: a stake or post, antenna **vertical**, the same orientation and height on every node.
  Start at 1.0 m; 0.3-0.5 m is an experiment variable for animals.
* Keep metal (fences, gutters, metal boxes) away from the antenna. A plastic box or bag is fine for rain.
* Power: each node draws roughly 0.5 W with Wi-Fi always on (no power save). Measure yours. Some
  power banks switch off at low load, so test for an hour on the bench first.
* The XT8 node used as the router-link source belongs at a yard-facing window. Low-E glass and
  brick cost a lot of signal. Record its position as `[router]`.
* Avoid links running through shrubs and trees where possible. Note the ones that do: wind will
  show up on them (see the simulator's tree link in `csi-akron live --sim`).
