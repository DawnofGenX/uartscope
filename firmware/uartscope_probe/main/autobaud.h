#pragma once

#include "esp_err.h"
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint32_t detected_baud;
    uint32_t raw_baud;
    uint32_t min_pulse_ns;
    float error_pct;
} autobaud_result_t;

/// Measure the baudrate on `rx_gpio` using the ESP32 RMT RX peripheral (100 ns resolution).
/// Waits up to `timeout_ms` for an edge burst. Returns ESP_OK on a valid lock.
esp_err_t autobaud_measure_rmt(int rx_gpio, uint32_t timeout_ms, autobaud_result_t* out);

#ifdef __cplusplus
}
#endif
