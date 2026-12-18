#include "probe_protocol.h"

#include <math.h>
#include <stdio.h>

static const uint32_t kStandardBauds[] = {
    1200, 2400, 4800, 9600, 14400, 19200, 38400, 57600,
    115200, 230400, 460800, 500000, 921600, 1000000, 1500000, 2000000
};

uint16_t probe_modbus_crc16(const uint8_t* data, size_t len) {
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < len; ++i) {
        crc ^= data[i];
        for (int b = 0; b < 8; ++b) {
            if (crc & 0x0001) {
                crc = (uint16_t)((crc >> 1) ^ 0xA001);
            } else {
                crc >>= 1;
            }
        }
    }
    return crc;
}

bool probe_modbus_verify_crc(const uint8_t* frame, size_t len) {
    if (frame == NULL || len < 4) {
        return false;
    }
    const uint16_t expected = probe_modbus_crc16(frame, len - 2);
    const uint16_t got = (uint16_t)frame[len - 2] | ((uint16_t)frame[len - 1] << 8);
    return expected == got;
}

uint32_t probe_baud_from_pulse_ns(uint32_t min_pulse_ns) {
    if (min_pulse_ns == 0) {
        return 0;
    }
    const double baud = 1000000000.0 / (double)min_pulse_ns;
    if (baud > (double)UINT32_MAX) {
        return 0;
    }
    return (uint32_t)llround(baud);
}

uint32_t probe_snap_baud(uint32_t raw_baud, float max_err_pct, float* out_err_pct) {
    if (raw_baud == 0) {
        if (out_err_pct) *out_err_pct = 100.0f;
        return 0;
    }
    uint32_t best_baud = 0;
    float best_err = 1e9f;
    const size_t n = sizeof(kStandardBauds) / sizeof(kStandardBauds[0]);
    for (size_t i = 0; i < n; ++i) {
        const uint32_t cand = kStandardBauds[i];
        const float err = fabsf((float)raw_baud - (float)cand) * 100.0f / (float)cand;
        if (err < best_err) {
            best_err = err;
            best_baud = cand;
        }
    }
    if (out_err_pct) {
        *out_err_pct = best_err;
    }
    if (best_err <= max_err_pct) {
        return best_baud;
    }
    return 0;
}

void probe_format_hex(const uint8_t* data, size_t len, char* out, size_t out_cap) {
    if (out == NULL || out_cap == 0) {
        return;
    }
    static const char kHex[] = "0123456789ABCDEF";
    size_t pos = 0;
    for (size_t i = 0; i < len && pos + 2 < out_cap; ++i) {
        out[pos++] = kHex[(data[i] >> 4) & 0x0F];
        out[pos++] = kHex[data[i] & 0x0F];
    }
    out[pos] = '\0';
}
