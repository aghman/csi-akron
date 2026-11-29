#!/usr/bin/env bash
# Build / flash / monitor the csi_node firmware with arduino-cli.
#
#   firmware/build.sh compile
#   firmware/build.sh upload /dev/cu.usbmodem1101
#   firmware/build.sh monitor /dev/cu.usbmodem1101
#   firmware/build.sh ports
#
# Needs the esp32 Arduino core >= 3.3.5 (ESP-IDF 5.5): arduino-cli core install esp32:esp32
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKETCH="$HERE/csi_node"
BUILD="$HERE/build"
FQBN="${FQBN:-esp32:esp32:XIAO_ESP32C5:CDCOnBoot=cdc,PartitionScheme=default_8MB}"

cmd="${1:-compile}"
case "$cmd" in
  compile)
    arduino-cli compile --fqbn "$FQBN" --build-path "$BUILD" --warnings default "$SKETCH"
    ;;
  upload)
    port="${2:?usage: build.sh upload <port>}"
    arduino-cli compile --fqbn "$FQBN" --build-path "$BUILD" "$SKETCH"
    arduino-cli upload --fqbn "$FQBN" --input-dir "$BUILD" -p "$port" "$SKETCH"
    ;;
  monitor)
    port="${2:?usage: build.sh monitor <port>}"
    arduino-cli monitor -p "$port" -c baudrate=921600
    ;;
  ports)
    arduino-cli board list
    ;;
  *)
    echo "unknown command: $cmd (compile | upload <port> | monitor <port> | ports)" >&2
    exit 2
    ;;
esac
