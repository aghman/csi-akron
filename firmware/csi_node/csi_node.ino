// csi-akron sensing node for the Seeed XIAO ESP32-C5.
//
// Every node captures Wi-Fi CSI and, depending on `mode`, also generates the traffic
// it measures:
//   both       - ping the gateway (router links) + ESP-NOW sounding (peer links)  [default]
//   router     - ping the gateway only
//   mesh       - ESP-NOW sounding only (still associates for the UDP uplink)
//   standalone - no AP; fixed channel; ESP-NOW sounding; USB serial output only
//
// CSI leaves the node as CSIB batches (docs/PROTOCOL.md) over UDP to the host that
// subscribed, and/or as base64 lines on USB serial. Configure over serial:
//   set id 1 / set ssid MyNet / set pass secret / save / reboot
// See docs/HARDWARE_SETUP.md.

#include <WiFi.h>
#include <esp_mac.h>
#include "config.h"
#include "csi.h"
#include "net.h"
#include "output.h"
#include "radio.h"
#include "wire.h"

static String s_line;
static uint32_t s_last_hello = 0;
static uint32_t s_reboot_at = 0;

// ---------------------------------------------------------------------------
// Status
// ---------------------------------------------------------------------------
String status_json() {
  uint8_t mac[6];
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  char macs[18];
  snprintf(macs, sizeof(macs), "%02x:%02x:%02x:%02x:%02x:%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  CsiStats st;
  csi_get_stats(st);

  String j = "{";
  j += "\"id\":" + String(node_id());
  j += ",\"name\":\"" + json_escape(g_cfg.name) + "\"";
  j += ",\"mac\":\"" + String(macs) + "\"";
  j += ",\"fw\":\"" CSI_FW_VERSION "\"";
  j += ",\"mode\":\"" + String(mode_name(g_cfg.mode)) + "\"";
  j += ",\"band\":\"" + String(band_name(g_cfg.band)) + "\"";
  j += ",\"bw\":" + String(g_cfg.bw);
  j += ",\"phy\":\"" + String(g_cfg.phy_ax ? "ax" : "n") + "\"";
  j += net_status_fields();
  j += ",\"up_ms\":" + String(millis());
  j += ",\"heap\":" + String(ESP.getFreeHeap());
  j += ",\"sound_hz\":" + String(g_cfg.sound_hz);
  j += ",\"ping_hz\":" + String(g_cfg.ping_hz);
  j += ",\"frames\":" + String(st.frames);
  j += ",\"dropped\":" + String(st.dropped);
  j += ",\"unrouted\":" + String(output_unrouted());
  j += ",\"ap\":" + String(st.ap);
  j += ",\"peer\":" + String(st.peer);
  j += ",\"other\":" + String(st.other);
  j += ",\"batches\":" + String(output_batches());
  j += ",\"snd_ok\":" + String(sounder_sent());
  j += ",\"snd_err\":" + String(sounder_errors());
  j += ",\"ping_ok\":" + String(pinger_replies());
  j += ",\"ping_to\":" + String(pinger_timeouts());
  j += ",\"peers\":{";
  bool first = true;
  for (int tx = 1; tx < 256; tx++) {
    uint32_t n = csi_peer_count((uint8_t)tx);
    if (!n) continue;
    if (!first) j += ",";
    first = false;
    j += "\"" + String(tx) + "\":{\"n\":" + String(n) + ",\"gaps\":" + String(csi_peer_gaps((uint8_t)tx)) + "}";
  }
  j += "}}";
  return j;
}

// ---------------------------------------------------------------------------
// Commands (USB serial lines and CCMD datagrams). Replies are one JSON object.
// ---------------------------------------------------------------------------
static String ok(const String &extra = "") { return "{\"ok\":true" + extra + "}"; }
static String err(const String &msg) { return "{\"ok\":false,\"error\":\"" + json_escape(msg.c_str()) + "\"}"; }

String exec_command(const String &raw) {
  String line = raw;
  line.trim();
  if (line.length() == 0) return ok();
  int sp = line.indexOf(' ');
  String cmd = sp < 0 ? line : line.substring(0, sp);
  String rest = sp < 0 ? "" : line.substring(sp + 1);
  rest.trim();
  cmd.toLowerCase();

  if (cmd == "help") {
    return ok(",\"cmds\":[\"status\",\"get\",\"set <key> <value>\",\"save\",\"reboot\",\"factory\"],"
              "\"keys\":[\"id\",\"name\",\"ssid\",\"pass\",\"bssid\",\"band\",\"mode\",\"ch\",\"sound_hz\",\"ping_hz\","
              "\"bw\",\"phy\",\"txpwr\",\"serial\",\"udp\",\"host\",\"port\",\"promisc\",\"force_lltf\","
              "\"accept_other\",\"led\"]");
  }
  if (cmd == "status") return ok(",\"status\":" + status_json());
  if (cmd == "get") return ok(",\"config\":" + config_to_json(true));
  if (cmd == "set") {
    int sp2 = rest.indexOf(' ');
    String key = sp2 < 0 ? rest : rest.substring(0, sp2);
    String val = sp2 < 0 ? "" : rest.substring(sp2 + 1);
    key.toLowerCase();
    bool reboot = false;
    String e = config_set(key, val, &reboot);
    if (e.length()) return err(e);
    // Live-applicable settings
    if (key == "sound_hz") sounder_set_rate(g_cfg.sound_hz);
    if (key == "ping_hz") net_restart_ping();
    return ok(",\"key\":\"" + json_escape(key.c_str()) + "\",\"reboot_required\":" + String(reboot ? "true" : "false"));
  }
  if (cmd == "save") return config_save() ? ok() : err("nvs write failed");
  if (cmd == "reboot") {
    s_reboot_at = millis() + 300;
    return ok(",\"rebooting\":true");
  }
  if (cmd == "factory") {
    config_factory_reset();
    s_reboot_at = millis() + 300;
    return ok(",\"rebooting\":true");
  }
  return err("unknown command: " + cmd);
}

static void console_loop() {
  while (Serial.available()) {
    int c = Serial.read();
    if (c < 0) break;
    if (c == '\r') continue;
    if (c == '\n') {
      String reply = exec_command(s_line);
      serial_line("RES ", reply.c_str());
      s_line = "";
    } else if (s_line.length() < 200) {
      s_line += (char)c;
    }
  }
}

// ---------------------------------------------------------------------------
// LED: fast blink = not associated, double blip = associated without a host,
// single blip every 2 s = streaming to a host (or standalone).
// ---------------------------------------------------------------------------
static void led_write(bool on) {
  if (g_cfg.led == 0) return;
  digitalWrite(LED_BUILTIN, (g_cfg.led == 2) ? !on : on);
}

static void led_loop() {
  if (g_cfg.led == 0) return;
  uint32_t t = millis();
  bool on;
  if (g_cfg.mode != MODE_STANDALONE && !net_associated()) {
    on = (t / 125) % 2;
  } else if (g_cfg.mode != MODE_STANDALONE && !net_has_route() && !(bool)Serial) {
    uint32_t p = t % 2000;
    on = p < 60 || (p > 200 && p < 260);
  } else {
    on = (t % 2000) < 60;
  }
  led_write(on);
}

void setup() {
  Serial.setTxBufferSize(8192);
  Serial.begin(921600);
  output_begin();  // creates the serial lock; the task idles until CSI starts
  config_load();
  if (g_cfg.led) pinMode(LED_BUILTIN, OUTPUT);
  led_write(false);
  delay(300);

  serial_logf("csi_node %s id=%u mode=%s band=%s", CSI_FW_VERSION, node_id(), mode_name(g_cfg.mode),
              band_name(g_cfg.band));
  if (g_cfg.mode != MODE_STANDALONE && !g_cfg.ssid[0]) {
    serial_logf("no ssid configured: send 'set ssid <name>', 'set pass <pw>', 'save', 'reboot'");
  }
  net_begin(exec_command, status_json);
}

void loop() {
  console_loop();
  net_loop();
  led_loop();
  uint32_t now = millis();
  if (now - s_last_hello >= 2000) {
    s_last_hello = now;
    if ((bool)Serial) serial_line("CSIH ", status_json().c_str());
  }
  if (s_reboot_at && (int32_t)(now - s_reboot_at) > 0) ESP.restart();
  delay(2);
}
