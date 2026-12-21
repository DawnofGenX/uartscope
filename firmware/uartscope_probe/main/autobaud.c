#include "autobaud.h"
#include "probe_protocol.h"

#include "driver/rmt_rx.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"

#include <limits.h>
#include <string.h>

#define AUTOBAUD_RMT_RES_HZ 10000000  // 10 MHz -> 100 ns per tick
#define AUTOBAUD_NS_PER_TICK 100U
#define AUTOBAUD_MAX_SYMBOLS 128

typedef struct {
    size_t num_symbols;
} rmt_rx_msg_t;

static bool IRAM_ATTR rmt_rx_done_cb(rmt_channel_handle_t channel,
                                     const rmt_rx_done_event_data_t* edata,
                                     void* user_data) {
    (void)channel;
    QueueHandle_t q = (QueueHandle_t)user_data;
    BaseType_t woken = pdFALSE;
    rmt_rx_msg_t msg = {.num_symbols = edata->num_symbols};
    xQueueSendFromISR(q, &msg, &woken);
    return woken == pdTRUE;
}

esp_err_t autobaud_measure_rmt(int rx_gpio, uint32_t timeout_ms, autobaud_result_t* out) {
    if (out == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    memset(out, 0, sizeof(*out));

    QueueHandle_t q = xQueueCreate(1, sizeof(rmt_rx_msg_t));
    if (q == NULL) {
        return ESP_ERR_NO_MEM;
    }

    rmt_rx_channel_config_t rx_cfg = {
        .gpio_num = rx_gpio,
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = AUTOBAUD_RMT_RES_HZ,
        .mem_block_symbols = 64,
    };
    rmt_channel_handle_t rx_chan = NULL;
    esp_err_t err = rmt_new_rx_channel(&rx_cfg, &rx_chan);
    if (err != ESP_OK) {
        vQueueDelete(q);
        return err;
    }

    rmt_rx_event_callbacks_t cbs = {
        .on_recv_done = rmt_rx_done_cb,
    };
    err = rmt_rx_register_event_callbacks(rx_chan, &cbs, q);
    if (err == ESP_OK) {
        err = rmt_enable(rx_chan);
    }
    if (err != ESP_OK) {
        rmt_del_channel(rx_chan);
        vQueueDelete(q);
        return err;
    }

    rmt_symbol_word_t symbols[AUTOBAUD_MAX_SYMBOLS];
    rmt_receive_config_t recv_cfg = {
        .signal_range_min_ns = 300,       // ignore glitches < 300 ns (supports up to 2 Mbps)
        .signal_range_max_ns = 20000000,  // 20 ms idle ends burst
    };

    err = rmt_receive(rx_chan, symbols, sizeof(symbols), &recv_cfg);
    rmt_rx_msg_t msg = {0};
    if (err == ESP_OK) {
        if (xQueueReceive(q, &msg, pdMS_TO_TICKS(timeout_ms)) != pdTRUE || msg.num_symbols == 0) {
            err = ESP_ERR_TIMEOUT;
        }
    }

    rmt_disable(rx_chan);
    rmt_del_channel(rx_chan);
    vQueueDelete(q);
    if (err != ESP_OK) {
        return err;
    }

    uint32_t min_ticks = UINT32_MAX;
    for (size_t i = 0; i < msg.num_symbols; ++i) {
        if (symbols[i].duration0 > 0 && symbols[i].duration0 < min_ticks) {
            min_ticks = symbols[i].duration0;
        }
        if (symbols[i].duration1 > 0 && symbols[i].duration1 < min_ticks) {
            min_ticks = symbols[i].duration1;
        }
    }
    if (min_ticks == UINT32_MAX) {
        return ESP_ERR_INVALID_RESPONSE;
    }

    out->min_pulse_ns = min_ticks * AUTOBAUD_NS_PER_TICK;
    out->raw_baud = probe_baud_from_pulse_ns(out->min_pulse_ns);
    out->detected_baud = probe_snap_baud(out->raw_baud, 6.0f, &out->error_pct);
    return (out->detected_baud > 0) ? ESP_OK : ESP_ERR_NOT_FOUND;
}
