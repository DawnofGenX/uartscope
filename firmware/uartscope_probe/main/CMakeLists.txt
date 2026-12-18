idf_component_register(
    SRCS
        "main.c"
        "probe_protocol.c"
        "autobaud.c"
    INCLUDE_DIRS "."
    REQUIRES driver esp_timer
)
