// Output task: batches CSI frames into CSIB datagrams for UDP and USB serial.
// Also owns the serial lock so log lines, replies and data lines never interleave.
#pragma once
#include <Arduino.h>

void output_begin();
uint32_t output_batches();
uint32_t output_unrouted();   // frames that had nowhere to go (no subscriber, no USB host)

void serial_line(const char *prefix, const char *body);  // writes "<prefix><body>\n" atomically
void serial_logf(const char *fmt, ...);                   // writes "# <message>\n"
