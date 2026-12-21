#include "../main/probe_protocol.h"

#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

int main(void) {
    // 1. Modbus RTU CRC-16 known vector: 01 03 02 00 0A -> CRC 0x3987 (lo=0x87, hi=0x39? let's verify)
    // Standard Modbus frame: [0x01, 0x03, 0x00, 0x00, 0x00, 0x02] -> CRC 0x0BC4 (lo=0xC4, hi=0x0B)
    uint8_t req[8] = {0x01, 0x03, 0x00, 0x00, 0x00, 0x02, 0xC4, 0x0B};
    assert(probe_modbus_crc16(req, 6) == 0x0BC4);
    assert(probe_modbus_verify_crc(req, 8) == true);

    // Corrupt 1 bit -> must fail
    req[7] ^= 0x01;
    assert(probe_modbus_verify_crc(req, 8) == false);

    // 0x0A and 0xFF9C payloads
    uint8_t frame_0a[7] = {0x01, 0x03, 0x02, 0x00, 0x0A, 0x00, 0x00};
    uint16_t c1 = probe_modbus_crc16(frame_0a, 5);
    frame_0a[5] = (uint8_t)(c1 & 0xFF);
    frame_0a[6] = (uint8_t)(c1 >> 8);
    assert(probe_modbus_verify_crc(frame_0a, 7) == true);

    // 2. Auto-baud pulse-width to standard baud snapping
    float err = 0.0f;
    // 115200 bps -> 8680.55 ns/bit; RMT 100ns ticks -> 8700 ns -> 114943 bps -> snaps to 115200 (<0.25%)
    uint32_t raw_115k = probe_baud_from_pulse_ns(8700);
    uint32_t snap_115k = probe_snap_baud(raw_115k, 5.0f, &err);
    assert(snap_115k == 115200);
    assert(err < 0.5f);

    // 9600 bps -> 104166 ns -> 104200 ns -> snaps to 9600
    uint32_t raw_9600 = probe_baud_from_pulse_ns(104200);
    assert(probe_snap_baud(raw_9600, 5.0f, &err) == 9600);
    assert(err < 0.5f);

    // 921600 bps -> 1085 ns -> 1100 ns -> 909091 bps -> snaps to 921600 (~1.36%)
    uint32_t raw_921k = probe_baud_from_pulse_ns(1100);
    assert(probe_snap_baud(raw_921k, 5.0f, &err) == 921600);
    assert(err < 2.0f);

    // Garbage baud (e.g. 33333 bps) -> returns 0
    assert(probe_snap_baud(33333, 5.0f, &err) == 0);

    // 3. Hex formatting
    char hex[16];
    uint8_t bytes[3] = {0x01, 0x0A, 0xFF};
    probe_format_hex(bytes, 3, hex, sizeof(hex));
    assert(strcmp(hex, "010AFF") == 0);

    printf("ALL probe_protocol host tests PASSED\n");
    return 0;
}
