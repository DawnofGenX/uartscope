#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/// Compute Modbus RTU CRC-16 (polynomial 0xA001, init 0xFFFF).
uint16_t probe_modbus_crc16(const uint8_t* data, size_t len);

/// Verify a complete Modbus RTU frame (len >= 4, trailing 2 bytes are CRClo, CRChi).
bool probe_modbus_verify_crc(const uint8_t* frame, size_t len);

/// Snap a measured raw baudrate (from minimum pulse width) to the closest standard
/// UART baudrate within max_err_pct (e.g. 5.0%). Returns 0 if no standard baud matches.
uint32_t probe_snap_baud(uint32_t raw_baud, float max_err_pct, float* out_err_pct);

/// Compute raw baudrate from minimum observed pulse width in nanoseconds.
uint32_t probe_baud_from_pulse_ns(uint32_t min_pulse_ns);

/// Format a byte buffer as uppercase hex into `out` (needs >= len*2 + 1 bytes).
void probe_format_hex(const uint8_t* data, size_t len, char* out, size_t out_cap);

#ifdef __cplusplus
}
#endif
