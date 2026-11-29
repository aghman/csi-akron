#include "config.h"
#include "wire.h"
#include <Preferences.h>
#include <esp_mac.h>

#if __has_include("secrets.h")
#include "secrets.h"  // optional, gitignored: #define DEFAULT_SSID "..." / DEFAULT_PASS "..."
#endif
#ifndef DEFAULT_SSID
#define DEFAULT_SSID ""
#endif
#ifndef DEFAULT_PASS
#define DEFAULT_PASS ""
#endif

static const uint32_t CFG_MAGIC = 0x43534931;  // bump when NodeConfig layout changes
NodeConfig g_cfg;

void config_defaults(NodeConfig &c) {
  memset(&c, 0, sizeof(c));
  c.id = 0;
  strlcpy(c.ssid, DEFAULT_SSID, sizeof(c.ssid));
  strlcpy(c.pass, DEFAULT_PASS, sizeof(c.pass));
  c.band = BAND_2G;
  c.mode = MODE_BOTH;
  c.channel = 6;
  c.sound_hz = 50;
  c.ping_hz = 50;
  c.bw = 20;
  c.phy_ax = 0;
  c.txpwr = 0;
  c.serial_stream = 1;
  c.udp_stream = 1;
  c.port = WIRE_HOST_PORT;
  c.promisc = 1;
  c.force_lltf = 0;
  c.accept_other = 0;
  c.led = 2;  // Seeed's XIAO ESP32-C5 blink example drives the user LED low for ON
}

bool config_load() {
  config_defaults(g_cfg);
  Preferences p;
  if (!p.begin("csinode", true)) return false;
  bool ok = false;
  if (p.getULong("magic", 0) == CFG_MAGIC && p.getBytesLength("cfg") == sizeof(NodeConfig)) {
    ok = p.getBytes("cfg", &g_cfg, sizeof(NodeConfig)) == sizeof(NodeConfig);
  }
  p.end();
  if (!ok) config_defaults(g_cfg);
  return ok;
}

bool config_save() {
  Preferences p;
  if (!p.begin("csinode", false)) return false;
  bool ok = p.putBytes("cfg", &g_cfg, sizeof(NodeConfig)) == sizeof(NodeConfig);
  ok = ok && p.putULong("magic", CFG_MAGIC) > 0;
  p.end();
  return ok;
}

void config_factory_reset() {
  Preferences p;
  if (p.begin("csinode", false)) {
    p.clear();
    p.end();
  }
  config_defaults(g_cfg);
}

const char *mode_name(uint8_t m) {
  switch (m) {
    case MODE_BOTH: return "both";
    case MODE_ROUTER: return "router";
    case MODE_MESH: return "mesh";
    case MODE_STANDALONE: return "standalone";
  }
  return "?";
}

const char *band_name(uint8_t b) {
  switch (b) {
    case BAND_2G: return "2g";
    case BAND_5G: return "5g";
    case BAND_AUTO: return "auto";
  }
  return "?";
}

uint8_t node_id() {
  if (g_cfg.id) return g_cfg.id;
  uint8_t mac[6] = {0};
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  return (uint8_t)(mac[5] % 250) + 1;
}

String json_escape(const char *s) {
  String out;
  for (; *s; s++) {
    char ch = *s;
    if (ch == '"' || ch == '\\') {
      out += '\\';
      out += ch;
    } else if ((uint8_t)ch < 0x20) {
      char buf[8];
      snprintf(buf, sizeof(buf), "\\u%04x", ch);
      out += buf;
    } else {
      out += ch;
    }
  }
  return out;
}

bool parse_mac(const char *s, uint8_t out[6]) {
  unsigned v[6];
  if (sscanf(s, "%x:%x:%x:%x:%x:%x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) != 6) return false;
  for (int i = 0; i < 6; i++) {
    if (v[i] > 255) return false;
    out[i] = (uint8_t)v[i];
  }
  return true;
}

static bool parse_bool(const String &v, uint8_t *out) {
  String s = v;
  s.toLowerCase();
  if (s == "1" || s == "on" || s == "true" || s == "yes") { *out = 1; return true; }
  if (s == "0" || s == "off" || s == "false" || s == "no") { *out = 0; return true; }
  return false;
}

static bool parse_int(const String &v, long lo, long hi, long *out) {
  if (v.length() == 0) return false;
  char *end = nullptr;
  long x = strtol(v.c_str(), &end, 10);
  if (!end || *end != '\0' || x < lo || x > hi) return false;
  *out = x;
  return true;
}

static bool valid_channel(long ch) {
  if (ch >= 1 && ch <= 14) return true;
  static const long ch5[] = {36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124,
                             128, 132, 136, 140, 144, 149, 153, 157, 161, 165};
  for (long c : ch5) if (c == ch) return true;
  return false;
}

String config_set(const String &key, const String &value, bool *needs_reboot) {
  long n = 0;
  uint8_t b = 0;
  *needs_reboot = false;
  if (key == "id") {
    if (!parse_int(value, 0, 254, &n)) return "id must be 0..254";
    g_cfg.id = (uint8_t)n;
    *needs_reboot = true;
  } else if (key == "name") {
    strlcpy(g_cfg.name, value.c_str(), sizeof(g_cfg.name));
  } else if (key == "ssid") {
    if (value.length() > 32) return "ssid too long";
    strlcpy(g_cfg.ssid, value.c_str(), sizeof(g_cfg.ssid));
    *needs_reboot = true;
  } else if (key == "pass") {
    if (value.length() > 64) return "pass too long";
    strlcpy(g_cfg.pass, value.c_str(), sizeof(g_cfg.pass));
    *needs_reboot = true;
  } else if (key == "bssid") {
    uint8_t mac[6];
    if (value.length() && value != "none" && !parse_mac(value.c_str(), mac)) return "bssid must be aa:bb:cc:dd:ee:ff or none";
    strlcpy(g_cfg.bssid, value == "none" ? "" : value.c_str(), sizeof(g_cfg.bssid));
    *needs_reboot = true;
  } else if (key == "band") {
    if (value == "2g") g_cfg.band = BAND_2G;
    else if (value == "5g") g_cfg.band = BAND_5G;
    else if (value == "auto") g_cfg.band = BAND_AUTO;
    else return "band must be 2g|5g|auto";
    *needs_reboot = true;
  } else if (key == "mode") {
    if (value == "both") g_cfg.mode = MODE_BOTH;
    else if (value == "router") g_cfg.mode = MODE_ROUTER;
    else if (value == "mesh") g_cfg.mode = MODE_MESH;
    else if (value == "standalone") g_cfg.mode = MODE_STANDALONE;
    else return "mode must be both|router|mesh|standalone";
    *needs_reboot = true;
  } else if (key == "ch" || key == "channel") {
    if (!parse_int(value, 1, 165, &n) || !valid_channel(n)) return "invalid channel";
    g_cfg.channel = (uint8_t)n;
    *needs_reboot = true;
  } else if (key == "sound_hz") {
    if (!parse_int(value, 0, 500, &n)) return "sound_hz must be 0..500";
    g_cfg.sound_hz = (uint16_t)n;
  } else if (key == "ping_hz") {
    if (!parse_int(value, 0, 500, &n)) return "ping_hz must be 0..500";
    g_cfg.ping_hz = (uint16_t)n;
  } else if (key == "bw") {
    if (!parse_int(value, 20, 40, &n) || (n != 20 && n != 40)) return "bw must be 20|40";
    g_cfg.bw = (uint8_t)n;
    *needs_reboot = true;
  } else if (key == "phy") {
    if (value == "n") g_cfg.phy_ax = 0;
    else if (value == "ax") g_cfg.phy_ax = 1;
    else return "phy must be n|ax";
    *needs_reboot = true;
  } else if (key == "txpwr") {
    if (!parse_int(value, 0, 20, &n)) return "txpwr must be 0..20 dBm (0 = default)";
    g_cfg.txpwr = (int8_t)n;
    *needs_reboot = true;
  } else if (key == "serial") {
    if (!parse_bool(value, &b)) return "serial must be 0|1";
    g_cfg.serial_stream = b;
  } else if (key == "udp") {
    if (!parse_bool(value, &b)) return "udp must be 0|1";
    g_cfg.udp_stream = b;
  } else if (key == "host") {
    IPAddress ip;
    if (value.length() && value != "none" && !ip.fromString(value)) return "host must be an IPv4 address or none";
    strlcpy(g_cfg.host, value == "none" ? "" : value.c_str(), sizeof(g_cfg.host));
  } else if (key == "port") {
    if (!parse_int(value, 1, 65535, &n)) return "port must be 1..65535";
    g_cfg.port = (uint16_t)n;
  } else if (key == "promisc") {
    if (!parse_bool(value, &b)) return "promisc must be 0|1";
    g_cfg.promisc = b;
    *needs_reboot = true;
  } else if (key == "force_lltf") {
    if (!parse_bool(value, &b)) return "force_lltf must be 0|1";
    g_cfg.force_lltf = b;
    *needs_reboot = true;
  } else if (key == "accept_other") {
    if (!parse_bool(value, &b)) return "accept_other must be 0|1";
    g_cfg.accept_other = b;
  } else if (key == "led") {
    if (!parse_int(value, 0, 2, &n)) return "led must be 0 (off), 1 (active-high), 2 (active-low)";
    g_cfg.led = (uint8_t)n;
  } else {
    return "unknown key";
  }
  return "";
}

String config_to_json(bool mask_secrets) {
  String j = "{";
  j += "\"id\":" + String(g_cfg.id);
  j += ",\"effective_id\":" + String(node_id());
  j += ",\"name\":\"" + json_escape(g_cfg.name) + "\"";
  j += ",\"ssid\":\"" + json_escape(g_cfg.ssid) + "\"";
  j += ",\"pass\":\"" + (mask_secrets ? String(g_cfg.pass[0] ? "***" : "") : json_escape(g_cfg.pass)) + "\"";
  j += ",\"bssid\":\"" + json_escape(g_cfg.bssid) + "\"";
  j += ",\"band\":\"" + String(band_name(g_cfg.band)) + "\"";
  j += ",\"mode\":\"" + String(mode_name(g_cfg.mode)) + "\"";
  j += ",\"ch\":" + String(g_cfg.channel);
  j += ",\"sound_hz\":" + String(g_cfg.sound_hz);
  j += ",\"ping_hz\":" + String(g_cfg.ping_hz);
  j += ",\"bw\":" + String(g_cfg.bw);
  j += ",\"phy\":\"" + String(g_cfg.phy_ax ? "ax" : "n") + "\"";
  j += ",\"txpwr\":" + String(g_cfg.txpwr);
  j += ",\"serial\":" + String(g_cfg.serial_stream);
  j += ",\"udp\":" + String(g_cfg.udp_stream);
  j += ",\"host\":\"" + json_escape(g_cfg.host) + "\"";
  j += ",\"port\":" + String(g_cfg.port);
  j += ",\"promisc\":" + String(g_cfg.promisc);
  j += ",\"force_lltf\":" + String(g_cfg.force_lltf);
  j += ",\"accept_other\":" + String(g_cfg.accept_other);
  j += ",\"led\":" + String(g_cfg.led);
  j += "}";
  return j;
}
