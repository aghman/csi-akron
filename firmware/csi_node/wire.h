// Wire format shared with the host (src/csiakron/wire.py). See docs/PROTOCOL.md.
// All multi-byte fields are little-endian. Keep this file and wire.py in lock-step.
#pragma once
#include <stdint.h>
#include <assert.h>

#define CSI_FW_VERSION "0.1.0"

#define WIRE_VERSION 1
#define WIRE_HOST_PORT 5566   // nodes -> host: CSIB batches, CSIH announces, CSIR replies
#define WIRE_NODE_PORT 5567   // host -> node: CSUB subscribe, CCMD command

// Datagram magics (first 4 bytes of every UDP datagram; also serial line prefixes).
#define MAGIC_BATCH "CSIB"
#define MAGIC_HELLO "CSIH"
#define MAGIC_REPLY "CSIR"
#define MAGIC_SUB   "CSUB"
#define MAGIC_CMD   "CCMD"
#define MAGIC_SOUND "SND1"

// Largest CSI buffer the C5 can report (HT40 + STBC per the ESP-IDF table is 612 bytes).
#define CSI_MAX_LEN 640

enum src_kind_t : uint8_t {
  SRC_OTHER = 0,  // frame from some other transmitter (only with accept_other)
  SRC_AP = 1,     // frame from the associated AP (router link)
  SRC_PEER = 2,   // ESP-NOW sounding frame from another csi_node (peer link)
};

enum frame_flags_t : uint8_t {
  FLAG_FIRST_WORD_INVALID = 1 << 0,  // first 4 bytes of the CSI buffer are invalid (C5 HW limitation)
  FLAG_RAW_12BIT = 1 << 1,           // force_lltf mode: buffer holds 12-bit samples in 16-bit words
  FLAG_GROUP_ADDR = 1 << 2,          // frame was group (broadcast/multicast) addressed
};

// One CSI measurement. Followed immediately by csi_len bytes of int8 (imag, real) pairs.
typedef struct __attribute__((packed)) {
  uint8_t ver;          // WIRE_VERSION
  uint8_t hdr_len;      // sizeof(csi_frame_hdr_t); lets the host skip fields it doesn't know
  uint16_t csi_len;     // bytes of CSI that follow
  uint8_t rx_node;      // node id of the receiver (this node)
  uint8_t src_kind;     // src_kind_t
  uint8_t tx_node;      // node id of the sounding transmitter (SRC_PEER), else 0
  uint8_t flags;        // frame_flags_t
  uint8_t src_mac[6];   // transmitter MAC
  int8_t rssi;          // dBm
  int8_t noise_floor;   // dBm
  uint8_t channel;      // primary channel
  uint8_t second;       // secondary channel (HT40), 0 if none
  uint8_t rx_format;    // rx_ctrl.cur_bb_format: 0=11b 1=11g/a 2=HT 3=VHT 4=HE-SU 5=HE-MU ...
  uint8_t rate;         // rx_ctrl.rate
  uint16_t sig_len;     // MPDU length
  uint16_t reserved;    // 0
  uint32_t tx_seq;      // SRC_PEER: sounding sequence number; otherwise 802.11 sequence number
  uint32_t rx_ts_us;    // rx_ctrl.timestamp: receiver-local microseconds (wraps ~71 min)
  uint32_t frame_no;    // per-node counter of frames handed to the output queue
} csi_frame_hdr_t;
static_assert(sizeof(csi_frame_hdr_t) == 36, "csi_frame_hdr_t must be 36 bytes");

// UDP datagram / serial line carrying several frames.
typedef struct __attribute__((packed)) {
  char magic[4];        // "CSIB"
  uint8_t ver;          // WIRE_VERSION
  uint8_t node_id;      // sender node id
  uint16_t n_frames;    // frames that follow
  uint32_t batch_no;    // per-node batch counter (gaps = lost datagrams)
  uint32_t uptime_ms;   // node uptime when the batch was sent
  uint32_t dropped;     // cumulative frames dropped on the node (queue full / no route)
} csi_batch_hdr_t;
static_assert(sizeof(csi_batch_hdr_t) == 20, "csi_batch_hdr_t must be 20 bytes");

// ESP-NOW sounding payload broadcast by every node in mesh/both/standalone modes.
typedef struct __attribute__((packed)) {
  char magic[4];        // "SND1"
  uint8_t tx_node;      // sender node id
  uint8_t ver;          // WIRE_VERSION
  uint16_t rate_hz;     // configured sounding rate
  uint32_t seq;         // increments by one per sounding frame
  uint32_t uptime_ms;   // sender uptime
} sounding_payload_t;
static_assert(sizeof(sounding_payload_t) == 16, "sounding_payload_t must be 16 bytes");
