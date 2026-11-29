#include "output.h"
#include "config.h"
#include "csi.h"
#include "net.h"
#include "wire.h"
#include <mbedtls/base64.h>
#include <stdarg.h>

static SemaphoreHandle_t s_serial_mtx = nullptr;
static uint8_t s_buf[1460];        // fits one Ethernet-MTU UDP datagram
static unsigned char s_b64[1960];  // base64 of s_buf (4 * ceil(1460 / 3) + 1)
static size_t s_pos = sizeof(csi_batch_hdr_t);
static uint16_t s_n = 0;
static uint32_t s_first_ms = 0;
static uint32_t s_batch_no = 0;
static uint32_t s_batches = 0;  // stats only
static uint32_t s_unrouted = 0;

static bool serial_ok() { return g_cfg.serial_stream && (bool)Serial; }

void serial_line(const char *prefix, const char *body) {
  if (!s_serial_mtx) return;
  xSemaphoreTake(s_serial_mtx, portMAX_DELAY);
  Serial.write((const uint8_t *)prefix, strlen(prefix));
  Serial.write((const uint8_t *)body, strlen(body));
  Serial.write('\n');
  xSemaphoreGive(s_serial_mtx);
}

void serial_logf(const char *fmt, ...) {
  char msg[200];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(msg, sizeof(msg), fmt, ap);
  va_end(ap);
  serial_line("# ", msg);
}

static void flush_batch() {
  if (s_n == 0) return;
  CsiStats st;
  csi_get_stats(st);
  csi_batch_hdr_t *h = (csi_batch_hdr_t *)s_buf;
  memcpy(h->magic, MAGIC_BATCH, 4);
  h->ver = WIRE_VERSION;
  h->node_id = node_id();
  h->n_frames = s_n;
  h->batch_no = s_batch_no++;
  h->uptime_ms = millis();
  h->dropped = st.dropped + s_unrouted;

  bool delivered = false;
  if (g_cfg.udp_stream && net_send_data(s_buf, s_pos)) delivered = true;
  if (serial_ok()) {
    size_t olen = 0;
    if (mbedtls_base64_encode(s_b64, sizeof(s_b64), &olen, s_buf, s_pos) == 0) {
      s_b64[olen] = '\0';
      serial_line("CSIB ", (const char *)s_b64);
      delivered = true;
    }
  }
  if (delivered) s_batches++;
  else s_unrouted += s_n;
  s_pos = sizeof(csi_batch_hdr_t);
  s_n = 0;
}

static void output_task(void *arg) {
  (void)arg;
  for (;;) {
    uint8_t idx;
    if (csi_take(&idx, pdMS_TO_TICKS(10))) {
      CsiSlot *slot = csi_slot(idx);
      size_t fsz = sizeof(csi_frame_hdr_t) + slot->hdr.csi_len;
      if (s_pos + fsz > sizeof(s_buf)) flush_batch();
      if (s_pos + fsz <= sizeof(s_buf)) {
        memcpy(s_buf + s_pos, &slot->hdr, sizeof(csi_frame_hdr_t));
        memcpy(s_buf + s_pos + sizeof(csi_frame_hdr_t), slot->data, slot->hdr.csi_len);
        s_pos += fsz;
        if (s_n++ == 0) s_first_ms = millis();
      }
      csi_release(idx);
    }
    // Flush at least every 40 ms so the host sees a smooth stream.
    if (s_n && (s_n >= 24 || millis() - s_first_ms >= 40)) flush_batch();
  }
}

void output_begin() {
  if (!s_serial_mtx) s_serial_mtx = xSemaphoreCreateMutex();
  static TaskHandle_t task = nullptr;
  if (!task) xTaskCreate(output_task, "csi_out", 6144, nullptr, 4, &task);
}

uint32_t output_batches() { return s_batches; }
uint32_t output_unrouted() { return s_unrouted; }
