#include "autobaud.h"
#include "probe_protocol.h"

#include "driver/uart.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

#include <stdio.h>
#include <string.h>

#define HOST_UART UART_NUM_0
#define SNIFF_UART UART_NUM_1
#define SNIFF_RX_PIN 16
#define SNIFF_TX_PIN 17
#define SNIFF_BUF_SIZE 2048
#define DEFAULT_SNIFF_BAUD 115200

static const char* TAG = "uartscope_probe";

typedef struct {
    uint32_t current_baud;
    uint64_t rx_bytes;
    uint32_t frames_ok;
    uint32_t frames_crc_err;
    uint32_t uart_overflows;
} probe_stats_t;

static probe_stats_t g_stats = {
    .current_baud = DEFAULT_SNIFF_BAUD,
};
static QueueHandle_t g_sniff_queue = NULL;

static void emit_modbus_sample(bool corrupt_crc) {
    uint8_t frame[7] = {0x01, 0x03, 0x02, 0x00, 0x0A, 0x00, 0x00};
    const uint16_t crc = probe_modbus_crc16(frame, 5);
    frame[5] = (uint8_t)(crc & 0xFF);
    frame[6] = (uint8_t)((crc >> 8) ^ (corrupt_crc ? 0xFF : 0x00));

    char hex[32];
    probe_format_hex(frame, sizeof(frame), hex, sizeof(hex));
    const bool ok = probe_modbus_verify_crc(frame, sizeof(frame));
    if (ok) {
        g_stats.frames_ok++;
    } else {
        g_stats.frames_crc_err++;
    }
    printf("PROBE_FRAME:MODBUS_RTU CRC:%s LEN:7 HEX:%s\n", ok ? "OK" : "BAD", hex);
}

static void sniffer_task(void* arg) {
    (void)arg;
    uint8_t buf[512];
    char hex[1025];
    uart_event_t evt;

    while (1) {
        if (xQueueReceive(g_sniff_queue, &evt, pdMS_TO_TICKS(500)) != pdTRUE) {
            continue;
        }
        switch (evt.type) {
            case UART_DATA: {
                const int to_read = (evt.size > sizeof(buf)) ? (int)sizeof(buf) : (int)evt.size;
                const int got = uart_read_bytes(SNIFF_UART, buf, to_read, 0);
                if (got > 0) {
                    g_stats.rx_bytes += (uint64_t)got;
                    const bool crc_ok = probe_modbus_verify_crc(buf, (size_t)got);
                    if (got >= 4) {
                        if (crc_ok) g_stats.frames_ok++;
                        else g_stats.frames_crc_err++;
                    }
                    probe_format_hex(buf, (size_t)got, hex, sizeof(hex));
                    const int64_t ts_us = esp_timer_get_time();
                    printf("SNIFF TS_US:%lld LEN:%d CRC:%s HEX:%s\n",
                           (long long)ts_us, got,
                           (got >= 4) ? (crc_ok ? "OK" : "BAD") : "SHORT",
                           hex);
                }
                break;
            }
            case UART_FIFO_OVF:
            case UART_BUFFER_FULL:
                g_stats.uart_overflows++;
                uart_flush_input(SNIFF_UART);
                xQueueReset(g_sniff_queue);
                break;
            default:
                break;
        }
    }
}

static void telemetry_task(void* arg) {
    (void)arg;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(2000));
        printf("BAUD:%lu RX_BYTES:%llu FRAMES_OK:%lu FRAMES_CRC_ERR:%lu OVF:%lu HEAP_FREE:%lu\n",
               (unsigned long)g_stats.current_baud,
               (unsigned long long)g_stats.rx_bytes,
               (unsigned long)g_stats.frames_ok,
               (unsigned long)g_stats.frames_crc_err,
               (unsigned long)g_stats.uart_overflows,
               (unsigned long)esp_get_free_heap_size());
        fflush(stdout);
    }
}

static void handle_command(const char* line) {
    if (strcmp(line, "CMD:PING") == 0) {
        printf("PONG\n");
    } else if (strcmp(line, "CMD:INJECT_MODBUS") == 0) {
        emit_modbus_sample(false);
    } else if (strcmp(line, "CMD:INJECT_BAD_CRC") == 0) {
        emit_modbus_sample(true);
    } else if (strcmp(line, "CMD:AUTOBAUD") == 0) {
        autobaud_result_t res;
        const esp_err_t err = autobaud_measure_rmt(SNIFF_RX_PIN, 2000, &res);
        if (err == ESP_OK) {
            g_stats.current_baud = res.detected_baud;
            uart_set_baudrate(SNIFF_UART, res.detected_baud);
            printf("AUTOBAUD:%lu RAW:%lu TBIT_NS:%lu ERR_PCT:%.2f\n",
                   (unsigned long)res.detected_baud,
                   (unsigned long)res.raw_baud,
                   (unsigned long)res.min_pulse_ns,
                   res.error_pct);
        } else {
            printf("AUTOBAUD:FAIL ERR:%s\n", esp_err_to_name(err));
        }
    } else if (strcmp(line, "CMD:STATS") == 0) {
        printf("BAUD:%lu RX_BYTES:%llu FRAMES_OK:%lu FRAMES_CRC_ERR:%lu OVF:%lu\n",
               (unsigned long)g_stats.current_baud,
               (unsigned long long)g_stats.rx_bytes,
               (unsigned long)g_stats.frames_ok,
               (unsigned long)g_stats.frames_crc_err,
               (unsigned long)g_stats.uart_overflows);
    }
    fflush(stdout);
}

static void command_task(void* arg) {
    (void)arg;
    char line[128];
    size_t pos = 0;
    uint8_t ch = 0;

    while (1) {
        const int n = uart_read_bytes(HOST_UART, &ch, 1, pdMS_TO_TICKS(100));
        if (n <= 0) continue;
        if (ch == '\n' || ch == '\r') {
            if (pos > 0) {
                line[pos] = '\0';
                handle_command(line);
                pos = 0;
            }
        } else if (pos + 1 < sizeof(line)) {
            line[pos++] = (char)ch;
        }
    }
}

void app_main(void) {
    ESP_LOGI(TAG, "Starting UARTScope hardware probe");

    const uart_config_t host_cfg = {
        .baud_rate = 115200,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    uart_driver_install(HOST_UART, 1024, 0, 0, NULL, 0);
    uart_param_config(HOST_UART, &host_cfg);

    const uart_config_t sniff_cfg = {
        .baud_rate = DEFAULT_SNIFF_BAUD,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    uart_driver_install(SNIFF_UART, SNIFF_BUF_SIZE, 0, 16, &g_sniff_queue, 0);
    uart_param_config(SNIFF_UART, &sniff_cfg);
    uart_set_pin(SNIFF_UART, SNIFF_TX_PIN, SNIFF_RX_PIN, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
    // 4-byte (~3.5 char) hardware RX idle timeout for gap-delimited Modbus RTU framing
    uart_set_rx_timeout(SNIFF_UART, 4);

    printf("READY UARTSCOPE_PROBE_V1\n");
    fflush(stdout);

    xTaskCreate(sniffer_task, "sniffer", 4096, NULL, 10, NULL);
    xTaskCreate(telemetry_task, "telemetry", 3072, NULL, 5, NULL);
    xTaskCreate(command_task, "cmd", 4096, NULL, 6, NULL);
}
