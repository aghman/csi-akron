#include "radio.h"
#include "config.h"
#include "wire.h"
#include <esp_now.h>
#include <esp_wifi.h>
#include "ping/ping_sock.h"

// ---------------------------------------------------------------------------
// ESP-NOW sounding. Broadcast frames are not ACKed or retried, so every frame is
// one clean channel measurement at a fixed PHY rate (HT20 MCS0 by default).
// ---------------------------------------------------------------------------
static const uint8_t BCAST[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};
static volatile bool s_sound_on = false;
static volatile uint16_t s_sound_hz = 0;
static uint32_t s_sent = 0, s_errors = 0;  // stats only; 32-bit stores are atomic
static TaskHandle_t s_sound_task = nullptr;

static void sound_task(void *arg) {
  (void)arg;
  sounding_payload_t p;
  memcpy(p.magic, MAGIC_SOUND, 4);
  p.tx_node = node_id();
  p.ver = WIRE_VERSION;
  p.seq = 0;
  TickType_t last = xTaskGetTickCount();
  for (;;) {
    uint16_t hz = s_sound_hz;
    if (!s_sound_on || hz == 0) {
      vTaskDelay(pdMS_TO_TICKS(50));
      last = xTaskGetTickCount();
      continue;
    }
    TickType_t period = pdMS_TO_TICKS(1000 / hz);
    if (period == 0) period = 1;
    xTaskDelayUntil(&last, period);
    p.rate_hz = hz;
    p.seq++;
    p.uptime_ms = millis();
    if (esp_now_send(BCAST, (const uint8_t *)&p, sizeof(p)) == ESP_OK) s_sent++;
    else s_errors++;
  }
}

bool sounder_begin() {
  esp_err_t err = esp_now_init();
  if (err != ESP_OK) {
    log_e("esp_now_init: %s", esp_err_to_name(err));
    return false;
  }
  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, BCAST, 6);
  peer.channel = 0;  // 0 = whatever channel the STA is on (the AP's channel when associated)
  peer.ifidx = WIFI_IF_STA;
  peer.encrypt = false;
  err = esp_now_add_peer(&peer);
  if (err != ESP_OK && err != ESP_ERR_ESPNOW_EXIST) {
    log_e("esp_now_add_peer: %s", esp_err_to_name(err));
    return false;
  }
  esp_now_rate_config_t rc = {};
  rc.phymode = g_cfg.bw == 40 ? WIFI_PHY_MODE_HT40 : WIFI_PHY_MODE_HT20;
  rc.rate = WIFI_PHY_RATE_MCS0_LGI;
  rc.ersu = false;
  rc.dcm = false;
  err = esp_now_set_peer_rate_config(BCAST, &rc);
  if (err != ESP_OK) log_w("esp_now_set_peer_rate_config: %s (using default rate)", esp_err_to_name(err));

  s_sound_hz = g_cfg.sound_hz;
  if (!s_sound_task) {
    // Above the Arduino loop (1) so console work never delays sounding.
    xTaskCreate(sound_task, "sound", 3072, nullptr, 5, &s_sound_task);
  }
  return s_sound_task != nullptr;
}

void sounder_enable(bool on) { s_sound_on = on; }
void sounder_set_rate(uint16_t hz) { s_sound_hz = hz; }
uint32_t sounder_sent() { return s_sent; }
uint32_t sounder_errors() { return s_errors; }

// ---------------------------------------------------------------------------
// Gateway ping: makes the router transmit to us at a steady rate. CSI comes from
// the echo replies (and anything else the AP sends us).
// ---------------------------------------------------------------------------
static esp_ping_handle_t s_ping = nullptr;
static uint32_t s_replies = 0, s_timeouts = 0;

static void on_ping_success(esp_ping_handle_t h, void *args) {
  (void)h;
  (void)args;
  s_replies++;
}
static void on_ping_timeout(esp_ping_handle_t h, void *args) {
  (void)h;
  (void)args;
  s_timeouts++;
}

bool pinger_start(IPAddress gw, uint16_t hz) {
  pinger_stop();
  if (hz == 0 || gw == IPAddress((uint32_t)0)) return false;
  esp_ping_config_t pc = ESP_PING_DEFAULT_CONFIG();
  IP_ADDR4(&pc.target_addr, gw[0], gw[1], gw[2], gw[3]);
  pc.count = ESP_PING_COUNT_INFINITE;
  pc.interval_ms = hz >= 1000 ? 1 : 1000 / hz;
  pc.timeout_ms = 1000;
  pc.data_size = 1;
  pc.task_stack_size = 3072;
  esp_ping_callbacks_t cbs = {};
  cbs.on_ping_success = on_ping_success;
  cbs.on_ping_timeout = on_ping_timeout;
  if (esp_ping_new_session(&pc, &cbs, &s_ping) != ESP_OK) {
    s_ping = nullptr;
    log_e("esp_ping_new_session failed");
    return false;
  }
  esp_ping_start(s_ping);
  return true;
}

void pinger_stop() {
  if (s_ping) {
    esp_ping_stop(s_ping);
    esp_ping_delete_session(s_ping);
    s_ping = nullptr;
  }
}

bool pinger_running() { return s_ping != nullptr; }
uint32_t pinger_replies() { return s_replies; }
uint32_t pinger_timeouts() { return s_timeouts; }
