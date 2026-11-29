#include "csi.h"
#include "config.h"
#include <esp_wifi.h>

#if !CONFIG_SOC_WIFI_HE_SUPPORT || CONFIG_SOC_WIFI_MAC_VERSION_NUM != 3
#error "csi_node targets the ESP32-C5 (Wi-Fi MAC v3). Other chips use different CSI/rx_ctrl structs."
#endif

static CsiSlot s_pool[CSI_POOL_SIZE];
static QueueHandle_t s_free_q = nullptr;   // indices of empty slots
static QueueHandle_t s_ready_q = nullptr;  // indices of filled slots, in arrival order

static volatile bool s_have_bssid = false;
static uint8_t s_bssid[6];
static uint8_t s_self_id = 0;
static uint32_t s_frame_no = 0;
static CsiStats s_stats;
static uint32_t s_peer_count[256];
static uint32_t s_peer_last_seq[256];
static uint32_t s_peer_gaps[256];

static const sounding_payload_t *find_sounding(const uint8_t *p, uint16_t n) {
  // The ESP-NOW vendor element puts user data ~15 bytes into the action frame body.
  // Scan a small window for our magic instead of relying on that offset.
  if (!p || n < sizeof(sounding_payload_t)) return nullptr;
  uint16_t lim = n - sizeof(sounding_payload_t);
  if (lim > 48) lim = 48;
  for (uint16_t i = 0; i <= lim; i++) {
    if (p[i] == 'S' && memcmp(p + i, MAGIC_SOUND, 4) == 0) return (const sounding_payload_t *)(p + i);
  }
  return nullptr;
}

static void csi_cb(void *ctx, wifi_csi_info_t *info) {
  (void)ctx;
  if (!info || !info->buf || info->len == 0) return;

  uint8_t kind;
  uint8_t tx_node = 0;
  uint32_t seq = info->rx_seq;
  if (s_have_bssid && memcmp(info->mac, s_bssid, 6) == 0) {
    kind = SRC_AP;
  } else {
    const sounding_payload_t *sp = find_sounding(info->payload, info->payload_len);
    if (sp) {
      kind = SRC_PEER;
      tx_node = sp->tx_node;
      memcpy(&seq, (const uint8_t *)sp + offsetof(sounding_payload_t, seq), sizeof(seq));
      if (tx_node == s_self_id) {  // should not happen, but never report ourselves
        s_stats.ignored++;
        return;
      }
    } else if (g_cfg.accept_other) {
      kind = SRC_OTHER;
    } else {
      s_stats.ignored++;
      return;
    }
  }

  uint8_t idx;
  if (xQueueReceive(s_free_q, &idx, 0) != pdTRUE) {
    s_stats.dropped++;
    return;
  }
  CsiSlot &slot = s_pool[idx];
  const wifi_pkt_rx_ctrl_t &rx = info->rx_ctrl;
  uint16_t len = info->len > CSI_MAX_LEN ? CSI_MAX_LEN : info->len;

  csi_frame_hdr_t &h = slot.hdr;
  h.ver = WIRE_VERSION;
  h.hdr_len = sizeof(csi_frame_hdr_t);
  h.csi_len = len;
  h.rx_node = s_self_id;
  h.src_kind = kind;
  h.tx_node = tx_node;
  h.flags = (info->first_word_invalid ? FLAG_FIRST_WORD_INVALID : 0) |
            (g_cfg.force_lltf ? FLAG_RAW_12BIT : 0) | (rx.is_group ? FLAG_GROUP_ADDR : 0);
  memcpy(h.src_mac, info->mac, 6);
  h.rssi = (int8_t)rx.rssi;
  h.noise_floor = (int8_t)rx.noise_floor;
  h.channel = (uint8_t)rx.channel;
  h.second = (uint8_t)rx.second;
  h.rx_format = (uint8_t)rx.cur_bb_format;
  h.rate = (uint8_t)rx.rate;
  h.sig_len = (uint16_t)rx.sig_len;
  h.reserved = 0;
  h.tx_seq = seq;
  h.rx_ts_us = (uint32_t)rx.timestamp;
  h.frame_no = s_frame_no++;
  memcpy(slot.data, info->buf, len);

  if (xQueueSend(s_ready_q, &idx, 0) != pdTRUE) {  // cannot happen: queues have equal depth
    xQueueSend(s_free_q, &idx, 0);
    s_stats.dropped++;
    return;
  }
  s_stats.frames++;
  if (kind == SRC_AP) {
    s_stats.ap++;
  } else if (kind == SRC_PEER) {
    s_stats.peer++;
    uint32_t last = s_peer_last_seq[tx_node];
    if (s_peer_count[tx_node] && seq > last + 1 && seq - last < 100000) s_peer_gaps[tx_node] += seq - last - 1;
    s_peer_last_seq[tx_node] = seq;
    s_peer_count[tx_node]++;
  } else {
    s_stats.other++;
  }
}

bool csi_begin() {
  s_self_id = node_id();
  if (!s_free_q) {
    s_free_q = xQueueCreate(CSI_POOL_SIZE, sizeof(uint8_t));
    s_ready_q = xQueueCreate(CSI_POOL_SIZE, sizeof(uint8_t));
    if (!s_free_q || !s_ready_q) return false;
    for (uint8_t i = 0; i < CSI_POOL_SIZE; i++) xQueueSend(s_free_q, &i, 0);
  }

  if (g_cfg.promisc) {
    wifi_promiscuous_filter_t filt = {};
    filt.filter_mask = WIFI_PROMIS_FILTER_MASK_MGMT | WIFI_PROMIS_FILTER_MASK_DATA;
    esp_wifi_set_promiscuous_filter(&filt);
    if (esp_wifi_set_promiscuous(true) != ESP_OK) log_e("promiscuous mode failed");
  }

  wifi_csi_config_t cfg = {};
  cfg.enable = 1;
  cfg.acquire_csi_legacy = 1;       // L-LTF: present in legacy *and* HT frames -> consistent router links
  cfg.acquire_csi_force_lltf = g_cfg.force_lltf ? 1 : 0;
  cfg.acquire_csi_ht20 = 1;         // HT-LTF of HT20 frames (ESP-NOW sounding uses HT20 MCS0)
  cfg.acquire_csi_ht40 = 1;
  cfg.acquire_csi_vht = 0;
  cfg.acquire_csi_su = g_cfg.phy_ax ? 1 : 0;  // HE-LTF only if we let the router talk 802.11ax to us
  cfg.acquire_csi_mu = 0;
  cfg.acquire_csi_dcm = 0;
  cfg.acquire_csi_beamformed = 0;
  cfg.acquire_csi_he_stbc_mode = 2;
  cfg.val_scale_cfg = 0;
  cfg.dump_ack_en = 0;
  cfg.lltf_bit_mode = 0;
  esp_err_t err = esp_wifi_set_csi_config(&cfg);
  if (err != ESP_OK) {
    log_e("esp_wifi_set_csi_config: %s", esp_err_to_name(err));
    return false;
  }
  err = esp_wifi_set_csi_rx_cb(csi_cb, nullptr);
  if (err != ESP_OK) {
    log_e("esp_wifi_set_csi_rx_cb: %s", esp_err_to_name(err));
    return false;
  }
  err = esp_wifi_set_csi(true);
  if (err != ESP_OK) {
    log_e("esp_wifi_set_csi: %s", esp_err_to_name(err));
    return false;
  }
  return true;
}

void csi_set_ap_bssid(const uint8_t *bssid) {
  if (bssid) {
    s_have_bssid = false;
    memcpy(s_bssid, bssid, 6);
    s_have_bssid = true;
  } else {
    s_have_bssid = false;
  }
}

void csi_get_stats(CsiStats &out) { out = s_stats; }
uint32_t csi_peer_count(uint8_t tx_node) { return s_peer_count[tx_node]; }
uint32_t csi_peer_gaps(uint8_t tx_node) { return s_peer_gaps[tx_node]; }

bool csi_take(uint8_t *slot_index, TickType_t wait) {
  if (!s_ready_q) {  // not initialised yet: behave like an empty queue, don't spin
    vTaskDelay(wait ? wait : 1);
    return false;
  }
  return xQueueReceive(s_ready_q, slot_index, wait) == pdTRUE;
}
CsiSlot *csi_slot(uint8_t slot_index) { return &s_pool[slot_index]; }
void csi_release(uint8_t slot_index) { xQueueSend(s_free_q, &slot_index, 0); }
