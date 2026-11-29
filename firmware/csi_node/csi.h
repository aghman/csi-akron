// CSI capture: classifies each CSI report as router / peer / other and hands it to the
// output task through a fixed pool of slots (no allocation in the Wi-Fi task).
#pragma once
#include <Arduino.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include "wire.h"

#define CSI_POOL_SIZE 48

struct CsiSlot {
  csi_frame_hdr_t hdr;
  int8_t data[CSI_MAX_LEN];
};

struct CsiStats {
  uint32_t frames;       // frames queued for output
  uint32_t dropped;      // frames dropped because the pool was full
  uint32_t ap;           // frames from the associated AP
  uint32_t peer;         // sounding frames from other nodes
  uint32_t other;        // frames from other transmitters (accept_other)
  uint32_t ignored;      // CSI reports filtered out
};

bool csi_begin();                          // call after Wi-Fi has started
void csi_set_ap_bssid(const uint8_t *bssid);  // nullptr = not associated
void csi_get_stats(CsiStats &out);
uint32_t csi_peer_count(uint8_t tx_node);  // sounding frames received from one peer
uint32_t csi_peer_gaps(uint8_t tx_node);   // missing sounding seq numbers from one peer

// Output side: take a filled slot (blocking up to `wait`), then give it back.
bool csi_take(uint8_t *slot_index, TickType_t wait);
CsiSlot *csi_slot(uint8_t slot_index);
void csi_release(uint8_t slot_index);
