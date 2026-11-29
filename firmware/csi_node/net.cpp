#include "net.h"
#include "config.h"
#include "csi.h"
#include "radio.h"
#include "wire.h"
#include <WiFi.h>
#include <esp_wifi.h>
#include <lwip/sockets.h>

static command_handler_t s_on_command = nullptr;
static status_provider_t s_status = nullptr;

static int s_tx = -1;   // unbound socket used for data, announces and replies
static int s_rx = -1;   // bound to WIRE_NODE_PORT for CSUB / CCMD

static portMUX_TYPE s_mux = portMUX_INITIALIZER_UNLOCKED;
static uint32_t s_sub_ip = 0;     // network byte order
static uint16_t s_sub_port = 0;
static uint32_t s_sub_until = 0;  // millis()

static bool s_assoc = false;
static uint32_t s_last_attempt = 0;
static uint32_t s_last_announce = 0;
static uint8_t s_bssid[6] = {0};
static uint8_t s_ap_channel = 0;
static int8_t s_ap_rssi = 0;
static uint32_t s_send_fail = 0;

static bool standalone() { return g_cfg.mode == MODE_STANDALONE; }
static bool want_ping() { return g_cfg.mode == MODE_BOTH || g_cfg.mode == MODE_ROUTER; }
static bool want_sound() { return g_cfg.mode != MODE_ROUTER; }

static void open_sockets() {
  if (s_tx < 0) {
    s_tx = socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);
    int yes = 1;
    if (s_tx >= 0) setsockopt(s_tx, SOL_SOCKET, SO_BROADCAST, &yes, sizeof(yes));
  }
  if (s_rx < 0) {
    s_rx = socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);
    if (s_rx >= 0) {
      sockaddr_in a = {};
      a.sin_family = AF_INET;
      a.sin_port = htons(WIRE_NODE_PORT);
      a.sin_addr.s_addr = htonl(INADDR_ANY);
      if (bind(s_rx, (sockaddr *)&a, sizeof(a)) != 0) {
        close(s_rx);
        s_rx = -1;
      } else {
        fcntl(s_rx, F_SETFL, O_NONBLOCK);
      }
    }
  }
}

static void send_to(uint32_t ip, uint16_t port, const char *magic, const String &body) {
  if (s_tx < 0) return;
  static uint8_t buf[1024];
  size_t n = body.length();
  if (n > sizeof(buf) - 4) n = sizeof(buf) - 4;
  memcpy(buf, magic, 4);
  memcpy(buf + 4, body.c_str(), n);
  sockaddr_in to = {};
  to.sin_family = AF_INET;
  to.sin_port = htons(port);
  to.sin_addr.s_addr = ip;
  sendto(s_tx, buf, n + 4, 0, (sockaddr *)&to, sizeof(to));
}

static long json_int(const char *s, const char *key, long dflt) {
  const char *p = strstr(s, key);
  if (!p) return dflt;
  p = strchr(p + strlen(key), ':');
  if (!p) return dflt;
  return strtol(p + 1, nullptr, 10);
}

static void poll_control() {
  if (s_rx < 0) return;
  static char buf[512];
  for (int i = 0; i < 4; i++) {
    sockaddr_in from = {};
    socklen_t fl = sizeof(from);
    int n = recvfrom(s_rx, buf, sizeof(buf) - 1, 0, (sockaddr *)&from, &fl);
    if (n < 4) return;
    buf[n] = '\0';
    uint32_t ip = from.sin_addr.s_addr;
    uint16_t sport = ntohs(from.sin_port);
    if (memcmp(buf, MAGIC_SUB, 4) == 0) {
      long port = json_int(buf + 4, "\"port\"", sport);
      long ttl = json_int(buf + 4, "\"ttl\"", 15);
      if (port <= 0 || port > 65535) port = sport;
      if (ttl < 1) ttl = 1;
      if (ttl > 300) ttl = 300;
      taskENTER_CRITICAL(&s_mux);
      s_sub_ip = ip;
      s_sub_port = (uint16_t)port;
      s_sub_until = millis() + (uint32_t)ttl * 1000;
      taskEXIT_CRITICAL(&s_mux);
      send_to(ip, sport, MAGIC_REPLY, "{\"ok\":true,\"subscribed\":true,\"ttl\":" + String(ttl) + "}");
    } else if (memcmp(buf, MAGIC_CMD, 4) == 0 && s_on_command) {
      String reply = s_on_command(String(buf + 4));
      send_to(ip, sport, MAGIC_REPLY, reply);
    }
  }
}

static void announce() {
  if (s_tx < 0 || !s_status) return;
  IPAddress ip = WiFi.localIP(), mask = WiFi.subnetMask();
  uint32_t bc = ((uint32_t)ip & (uint32_t)mask) | ~(uint32_t)mask;
  send_to(bc, WIRE_HOST_PORT, MAGIC_HELLO, s_status());
}

static void on_associated() {
  wifi_ap_record_t ap = {};
  if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
    memcpy(s_bssid, ap.bssid, 6);
    s_ap_channel = ap.primary;
    s_ap_rssi = ap.rssi;
    csi_set_ap_bssid(s_bssid);
  }
  open_sockets();
  if (want_ping()) pinger_start(WiFi.gatewayIP(), g_cfg.ping_hz);
  sounder_enable(want_sound());
  s_last_announce = 0;  // announce right away
}

static void on_disassociated() {
  csi_set_ap_bssid(nullptr);
  pinger_stop();
  sounder_enable(false);
  s_ap_channel = 0;
}

static void connect_now() {
  uint8_t mac[6];
  bool lock = g_cfg.bssid[0] && parse_mac(g_cfg.bssid, mac);
  WiFi.begin(g_cfg.ssid, g_cfg.pass, 0, lock ? mac : nullptr, true);
  s_last_attempt = millis();
}

void net_begin(command_handler_t on_command, status_provider_t status) {
  s_on_command = on_command;
  s_status = status;

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);  // starts the driver (Arduino sets band mode AUTO here)
  WiFi.setSleep(false);
  esp_wifi_set_ps(WIFI_PS_NONE);

  wifi_band_mode_t bm;
  if (standalone()) bm = g_cfg.channel > 14 ? WIFI_BAND_MODE_5G_ONLY : WIFI_BAND_MODE_2G_ONLY;
  else if (g_cfg.band == BAND_5G) bm = WIFI_BAND_MODE_5G_ONLY;
  else if (g_cfg.band == BAND_AUTO) bm = WIFI_BAND_MODE_AUTO;
  else bm = WIFI_BAND_MODE_2G_ONLY;
  esp_err_t err = esp_wifi_set_band_mode(bm);
  if (err != ESP_OK) log_e("set_band_mode: %s", esp_err_to_name(err));

  // Associate as 802.11n unless told otherwise: the router then sends us HT/legacy
  // PPDUs, whose CSI layout is documented and stable.
  wifi_protocols_t pr = {};
  pr.ghz_2g = WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N | (g_cfg.phy_ax ? WIFI_PROTOCOL_11AX : 0);
  pr.ghz_5g = WIFI_PROTOCOL_11A | WIFI_PROTOCOL_11N | (g_cfg.phy_ax ? (WIFI_PROTOCOL_11AC | WIFI_PROTOCOL_11AX) : 0);
  err = esp_wifi_set_protocols(WIFI_IF_STA, &pr);
  if (err != ESP_OK) log_e("set_protocols: %s", esp_err_to_name(err));

  wifi_bandwidths_t bw = {};
  bw.ghz_2g = g_cfg.bw == 40 ? WIFI_BW_HT40 : WIFI_BW_HT20;
  bw.ghz_5g = g_cfg.bw == 40 ? WIFI_BW_HT40 : WIFI_BW_HT20;
  err = esp_wifi_set_bandwidths(WIFI_IF_STA, &bw);
  if (err != ESP_OK) log_e("set_bandwidths: %s", esp_err_to_name(err));

  if (g_cfg.txpwr > 0) esp_wifi_set_max_tx_power((int8_t)(g_cfg.txpwr * 4));

  csi_begin();
  if (want_sound()) sounder_begin();

  if (standalone()) {
    wifi_second_chan_t sc = WIFI_SECOND_CHAN_NONE;
    if (g_cfg.bw == 40) sc = (g_cfg.channel <= 7 || g_cfg.channel == 36 || g_cfg.channel == 44) ? WIFI_SECOND_CHAN_ABOVE : WIFI_SECOND_CHAN_BELOW;
    esp_wifi_set_channel(g_cfg.channel, sc);
    sounder_enable(true);
  } else if (g_cfg.ssid[0]) {
    WiFi.setAutoReconnect(true);
    connect_now();
  }
}

void net_loop() {
  if (standalone() || !g_cfg.ssid[0]) return;
  bool now_assoc = WiFi.status() == WL_CONNECTED && (uint32_t)WiFi.localIP() != 0;
  if (now_assoc && !s_assoc) on_associated();
  if (!now_assoc && s_assoc) on_disassociated();
  s_assoc = now_assoc;

  uint32_t now = millis();
  if (!s_assoc && now - s_last_attempt > 20000) {
    WiFi.disconnect();
    connect_now();
  }
  if (s_assoc) {
    poll_control();
    if (now - s_last_announce >= 2000) {
      s_last_announce = now;
      wifi_ap_record_t ap = {};
      if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
        s_ap_rssi = ap.rssi;
        s_ap_channel = ap.primary;
        if (memcmp(ap.bssid, s_bssid, 6) != 0) {  // roamed to another AiMesh node
          memcpy(s_bssid, ap.bssid, 6);
          csi_set_ap_bssid(s_bssid);
        }
      }
      announce();
    }
  }
}

void net_restart_ping() {
  if (!s_assoc) return;
  if (want_ping()) pinger_start(WiFi.gatewayIP(), g_cfg.ping_hz);
  else pinger_stop();
}

bool net_associated() { return s_assoc; }

bool net_has_route() {
  if (!s_assoc || s_tx < 0) return false;
  if (g_cfg.host[0]) return true;
  taskENTER_CRITICAL(&s_mux);
  bool ok = s_sub_ip != 0 && (int32_t)(s_sub_until - millis()) > 0;
  taskEXIT_CRITICAL(&s_mux);
  return ok;
}

bool net_send_data(const uint8_t *buf, size_t len) {
  if (!s_assoc || s_tx < 0) return false;
  uint32_t ip = 0;
  uint16_t port = 0;
  if (g_cfg.host[0]) {
    IPAddress a;
    if (!a.fromString(g_cfg.host)) return false;
    ip = (uint32_t)a;
    port = g_cfg.port;
  } else {
    taskENTER_CRITICAL(&s_mux);
    bool ok = s_sub_ip != 0 && (int32_t)(s_sub_until - millis()) > 0;
    ip = s_sub_ip;
    port = s_sub_port;
    taskEXIT_CRITICAL(&s_mux);
    if (!ok) return false;
  }
  sockaddr_in to = {};
  to.sin_family = AF_INET;
  to.sin_port = htons(port);
  to.sin_addr.s_addr = ip;
  int r = sendto(s_tx, buf, len, 0, (sockaddr *)&to, sizeof(to));
  if (r != (int)len) {
    s_send_fail++;
    return false;
  }
  return true;
}

String net_status_fields() {
  char mac[18];
  snprintf(mac, sizeof(mac), "%02x:%02x:%02x:%02x:%02x:%02x", s_bssid[0], s_bssid[1], s_bssid[2], s_bssid[3],
           s_bssid[4], s_bssid[5]);
  String sub = "";
  taskENTER_CRITICAL(&s_mux);
  uint32_t ip = s_sub_ip;
  uint16_t port = s_sub_port;
  bool live = ip && (int32_t)(s_sub_until - millis()) > 0;
  taskEXIT_CRITICAL(&s_mux);
  if (g_cfg.host[0]) sub = String(g_cfg.host) + ":" + String(g_cfg.port);
  else if (live) sub = IPAddress(ip).toString() + ":" + String(port);

  String j;
  j += ",\"assoc\":" + String(s_assoc ? "true" : "false");
  j += ",\"ip\":\"" + (s_assoc ? WiFi.localIP().toString() : String("")) + "\"";
  j += ",\"bssid\":\"" + String(s_assoc ? mac : "") + "\"";
  j += ",\"ch\":" + String(standalone() ? g_cfg.channel : s_ap_channel);
  j += ",\"ap_rssi\":" + String(s_assoc ? s_ap_rssi : 0);
  j += ",\"sub\":\"" + sub + "\"";
  j += ",\"udp_fail\":" + String(s_send_fail);
  return j;
}
