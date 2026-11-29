// Wi-Fi association, UDP uplink, host discovery/subscription and remote commands.
#pragma once
#include <Arduino.h>

typedef String (*command_handler_t)(const String &line);
typedef String (*status_provider_t)();

void net_begin(command_handler_t on_command, status_provider_t status);
void net_loop();
void net_restart_ping();        // re-apply ping_hz while associated
bool net_associated();
bool net_has_route();           // subscriber (or fixed host) known
bool net_send_data(const uint8_t *buf, size_t len);
String net_status_fields();     // JSON fragment beginning with ','
