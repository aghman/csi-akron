// Signal generation: ESP-NOW sounding (peer links) and gateway ping (router links).
#pragma once
#include <Arduino.h>

// --- ESP-NOW sounding ------------------------------------------------------
bool sounder_begin();             // after Wi-Fi start; creates the broadcast peer and the TX task
void sounder_enable(bool on);     // only sound while associated (or in standalone mode)
void sounder_set_rate(uint16_t hz);
uint32_t sounder_sent();
uint32_t sounder_errors();

// --- Gateway ping ------------------------------------------------------------
bool pinger_start(IPAddress gateway, uint16_t hz);
void pinger_stop();
bool pinger_running();
uint32_t pinger_replies();
uint32_t pinger_timeouts();
