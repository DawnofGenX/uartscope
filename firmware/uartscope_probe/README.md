# UARTScope Hardware Probe (ESP-IDF v5.5)

ESP32 FreeRTOS firmware turning an ESP32 into a hardware-timed UART + Modbus-RTU probe for `uartscope`.

## Features
- **Hardware Auto-Baud (`autobaud.c`)**: Uses the ESP32 RMT RX peripheral at 10 MHz (`100 ns` resolution) on `GPIO16` to measure minimum bit pulse width and snap to standard baudrates (`1200`–`2000000` bps).
- **Gap-Delimited Modbus-RTU / UART Sniffer (`main.c`)**: Uses `UART_NUM_1` (`RX=GPIO16`, `TX=GPIO17`) with hardware RX idle timeout (`4` symbols ≈ 3.5T) so binary frames containing `0x0A` or invalid UTF-8 (`0xFF 0x9C`) are framed intact and CRC-16 verified (`0xA001`).
- **Live Telemetry & Fault Injection**: Emits `KEY:VALUE` metrics every 2s (`BAUD`, `RX_BYTES`, `FRAMES_OK`, `FRAMES_CRC_ERR`, `OVF`, `HEAP_FREE`) and accepts `CMD:PING`, `CMD:AUTOBAUD`, `CMD:INJECT_MODBUS`, `CMD:INJECT_BAD_CRC`, `CMD:STATS` on `UART0` (`115200 8N1`).

## Build & Flash
```bash
source ~/esp/esp-idf/export.sh
cd ~/uartscope/firmware/uartscope_probe
idf.py set-target esp32   # or esp32s3 / esp32c3
idf.py build
idf.py -p /dev/ttyUSB0 flash monitor
```

## Host C99 Unit Tests
```bash
gcc -std=c99 -Wall -Wextra -Werror main/probe_protocol.c tests/test_probe_protocol.c -lm -o /tmp/test_probe_protocol
/tmp/test_probe_protocol
```
