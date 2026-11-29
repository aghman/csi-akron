// Node configuration, persisted in NVS. Set over USB serial or UDP with `set <key> <value>`.
#pragma once
#include <Arduino.h>

enum NodeMode : uint8_t {
  MODE_BOTH = 0,        // router links (ping the AP) + peer links (ESP-NOW sounding)
  MODE_ROUTER = 1,      // router links only
  MODE_MESH = 2,        // peer links only (still associates for the UDP uplink)
  MODE_STANDALONE = 3,  // no AP: fixed channel, ESP-NOW sounding, USB serial output only
};

enum BandSel : uint8_t { BAND_2G = 0, BAND_5G = 1, BAND_AUTO = 2 };

struct NodeConfig {
  uint8_t id;             // 1..254. 0 = derive from MAC
  char name[24];          // free-form label
  char ssid[33];
  char pass[65];
  char bssid[18];         // optional "aa:bb:cc:dd:ee:ff": lock to one AiMesh node
  uint8_t band;           // BandSel
  uint8_t mode;           // NodeMode
  uint8_t channel;        // standalone-mode channel (1-13, 36-165)
  uint16_t sound_hz;      // ESP-NOW sounding rate (0 = off)
  uint16_t ping_hz;       // gateway ping rate (0 = off)
  uint8_t bw;             // 20 or 40 MHz
  uint8_t phy_ax;         // 0 = associate as 802.11n (default, HT CSI), 1 = allow 802.11ax
  int8_t txpwr;           // max TX power dBm (0 = driver default)
  uint8_t serial_stream;  // 1 = CSI batches on USB serial (only while a USB host is attached)
  uint8_t udp_stream;     // 1 = CSI batches over UDP to the subscriber / fixed host
  char host[40];          // fixed host IPv4 ("" = auto-discovery via announce + subscribe)
  uint16_t port;          // host data port
  uint8_t promisc;        // 1 = promiscuous RX (needed to see every peer frame)
  uint8_t force_lltf;     // 1 = C5 force-LLTF 12-bit mode (experimental)
  uint8_t accept_other;   // 1 = also emit CSI from unknown transmitters (SRC_OTHER)
  uint8_t led;            // 0 = off, 1 = active-high, 2 = active-low
};

extern NodeConfig g_cfg;

void config_defaults(NodeConfig &c);
bool config_load();
bool config_save();
void config_factory_reset();

// Apply `set key value`. Returns "" on success or an error message.
// *needs_reboot is set when the change only takes effect after `save` + `reboot`.
String config_set(const String &key, const String &value, bool *needs_reboot);
String config_to_json(bool mask_secrets);

const char *mode_name(uint8_t m);
const char *band_name(uint8_t b);
uint8_t node_id();      // effective id (derived from MAC if cfg.id == 0)
String json_escape(const char *s);
bool parse_mac(const char *s, uint8_t out[6]);
