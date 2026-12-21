"""Tests for ESP32 RF Sentinel 34-byte CRC-16 binary telemetry decoder & pipeline."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.device_manager import device_manager
from app.core.protocol_decoder import (
    RFSentinelBinaryDecoder,
    crc16_ccitt_false,
    protocol_manager,
)
from app.core.serial_reader import SerialData, _is_binary_protocol
from app.core.telemetry_engine import TelemetryEngine
from app.models import DeviceCreate


EXPECTED_METRICS = (
    "rssi_mean_dbm",
    "rssi_std_db",
    "noise_floor_dbm",
    "pkt_rate_hz",
    "mgmt_pct",
    "deauth_count",
    "predicted_class",
    "confidence",
    "inference_us",
    "adc_rms",
    "dma_drops",
)


class TestCRC16CCITTFalse:
    def test_standard_check_vector(self):
        assert crc16_ccitt_false(b"123456789") == 0x29B1


class TestRFSentinelBinaryDecoder:
    def setup_method(self):
        self.decoder = RFSentinelBinaryDecoder()

    def test_registered_in_protocol_manager_and_binary_protocols(self):
        ids = {d["id"] for d in protocol_manager.list_decoders()}
        assert "rf_sentinel_bin" in ids
        assert isinstance(
            protocol_manager.get_decoder("rf_sentinel_bin"),
            RFSentinelBinaryDecoder,
        )
        assert _is_binary_protocol("rf_sentinel_bin") is True
        assert _is_binary_protocol("RF_SENTINEL_BIN") is True

    def test_round_trip_encode_decode(self):
        sample = {
            "timestamp_ms": 1234567,
            "channel": 6,
            "predicted_class": 2,
            "confidence": 0.9412,
            "flags": 0b1110,  # dma_active + anomaly_alert + empty_window
            "rssi_mean_dbm": -52.30,
            "rssi_std_db": 4.12,
            "pkt_rate_hz": 845,
            "mgmt_pct": 67.50,
            "deauth_count": 42,
            "inference_us": 318,
            "dma_drops": 1,
            "class_probs": [0.02, 0.04, 0.94],
            "noise_floor_dbm": -92,
            "adc_rms": 19,
        }
        raw = self.decoder.encode(sample)
        assert len(raw) == 34
        assert raw[:2] == b"\xAA\x55"
        assert raw[2:5] == bytes([0x01, 0x01, 27])
        assert self.decoder.can_decode(raw) > 0.8

        detected = protocol_manager.auto_detect(raw)
        assert detected is not None
        assert detected.protocol_id == "rf_sentinel_bin"

        decoded = self.decoder.decode(raw)
        assert decoded["crc_valid"] is True
        assert "error" not in decoded
        assert decoded["type"] == "rf_sentinel_bin"
        assert decoded["sync_offset"] == 0
        assert decoded["timestamp_ms"] == 1234567
        assert decoded["channel"] == 6
        assert decoded["predicted_class"] == 2
        assert decoded["class_name"] == "DEAUTH_JAMMING"
        assert decoded["confidence"] == pytest.approx(0.9412, abs=0.005)
        assert decoded["flags"] == 0b1110
        assert decoded["flags_decoded"] == {
            "synthetic": False,
            "dma_active": True,
            "anomaly_alert": True,
            "empty_window": True,
        }
        assert decoded["noise_floor_dbm"] == -92
        assert decoded["adc_rms"] == 19
        assert decoded["rssi_mean_dbm"] == pytest.approx(-52.30, abs=0.01)
        assert decoded["rssi_std_db"] == pytest.approx(4.12, abs=0.01)
        assert decoded["pkt_rate_hz"] == 845
        assert decoded["mgmt_pct"] == pytest.approx(67.50, abs=0.01)
        assert decoded["deauth_count"] == 42
        assert decoded["inference_us"] == 318
        assert decoded["dma_drops"] == 1
        assert len(decoded["class_probs"]) == 3
        assert decoded["class_probs"][2] == pytest.approx(0.94, abs=0.01)

    @pytest.mark.parametrize(
        "cls_id,cls_name",
        [(0, "NORMAL"), (1, "CONGESTION"), (2, "DEAUTH_JAMMING")],
    )
    def test_class_names_and_kwargs_encode(self, cls_id, cls_name):
        raw = self.decoder.encode(predicted_class=cls_id, rssi_mean_dbm=-71.25)
        decoded = self.decoder.decode(raw)
        assert decoded["crc_valid"] is True
        assert decoded["predicted_class"] == cls_id
        assert decoded["class_name"] == cls_name
        assert decoded["rssi_mean_dbm"] == pytest.approx(-71.25, abs=0.01)

    def test_can_decode_rejects_invalid_inputs(self):
        assert self.decoder.can_decode(b"") == 0.0
        assert self.decoder.can_decode(b"TEMP:23.4\n") == 0.0
        assert self.decoder.can_decode(b"\xAA\x55\x01\x01\x1B" + b"\x00" * 10) == 0.0

        valid = bytearray(self.decoder.encode(rssi_mean_dbm=-60.0))
        bad_ver = bytes(valid[:2]) + b"\x02" + bytes(valid[3:])
        bad_type = bytes(valid[:3]) + b"\x02" + bytes(valid[4:])
        bad_len = bytes(valid[:4]) + b"\x10" + bytes(valid[5:])
        assert self.decoder.can_decode(bad_ver) == 0.0
        assert self.decoder.can_decode(bad_type) == 0.0
        assert self.decoder.can_decode(bad_len) == 0.0

    def test_crc16_mismatch_rejection(self):
        frame = bytearray(
            self.decoder.encode(
                rssi_mean_dbm=-48.50,
                pkt_rate_hz=512,
                deauth_count=7,
            )
        )
        # Flip a payload bit without updating CRC
        frame[17] ^= 0x01
        decoded = self.decoder.decode(bytes(frame))
        assert decoded["crc_valid"] is False
        assert "error" in decoded
        assert decoded["crc16"] != decoded["expected_crc16"]

        # Flip a CRC bit directly
        frame2 = bytearray(self.decoder.encode(rssi_mean_dbm=-48.50))
        frame2[33] ^= 0xFF
        decoded2 = self.decoder.decode(bytes(frame2))
        assert decoded2["crc_valid"] is False
        assert "error" in decoded2

    def test_sync_offset_recovery_with_leading_noise_and_false_sync(self):
        frame = self.decoder.encode(
            timestamp_ms=9999,
            channel=11,
            predicted_class=1,
            confidence=0.88,
            rssi_mean_dbm=-64.20,
            rssi_std_db=7.55,
            pkt_rate_hz=1200,
            mgmt_pct=33.33,
            deauth_count=3,
            inference_us=250,
            dma_drops=0,
        )
        # Leading garbage including a false 0xAA 0x55 sync with wrong version/type
        noise = b"\x00\xff\xaa\x55\x99\x00\x12booting...\r\n"
        stream = noise + frame + b"\xde\xad\xbe\xef"

        assert self.decoder.can_decode(stream) > 0.8
        decoded = self.decoder.decode(stream)
        assert decoded["crc_valid"] is True
        assert decoded["sync_offset"] == len(noise)
        assert decoded["channel"] == 11
        assert decoded["class_name"] == "CONGESTION"
        assert decoded["rssi_mean_dbm"] == pytest.approx(-64.20, abs=0.01)
        assert decoded["pkt_rate_hz"] == 1200


class TestTelemetryEngineRFSentinel:
    def setup_method(self):
        self.engine = TelemetryEngine()
        self.decoder = RFSentinelBinaryDecoder()

    @pytest.mark.asyncio
    async def test_extracts_metrics_from_serial_data_autodetect(self):
        frame = self.decoder.encode(
            timestamp_ms=5000,
            channel=1,
            predicted_class=2,
            confidence=0.90,
            flags=0x07,
            rssi_mean_dbm=-55.10,
            rssi_std_db=3.25,
            pkt_rate_hz=640,
            mgmt_pct=45.60,
            deauth_count=19,
            inference_us=210,
            dma_drops=2,
            class_probs=[0.05, 0.05, 0.90],
            noise_floor_dbm=-94,
            adc_rms=15,
        )
        serial_line = SerialData(
            frame.decode("utf-8", errors="replace"),
            frame,
            decode_error=True,
        )

        msg = await self.engine.process_line("rf-dev-1", "sess-rf-1", serial_line)
        assert msg is not None
        assert msg.message_type == "packet"
        assert msg.decoded is not None
        assert msg.decoded["crc_valid"] is True
        assert msg.decoded["class_name"] == "DEAUTH_JAMMING"

        metric_map = {m.name: m for m in msg.metrics}
        for name in EXPECTED_METRICS:
            assert name in metric_map, f"Missing metric {name}"

        assert metric_map["rssi_mean_dbm"].value == pytest.approx(-55.10, abs=0.01)
        assert metric_map["rssi_mean_dbm"].unit == "dBm"
        assert metric_map["rssi_std_db"].value == pytest.approx(3.25, abs=0.01)
        assert metric_map["rssi_std_db"].unit == "dB"
        assert metric_map["pkt_rate_hz"].value == 640.0
        assert metric_map["pkt_rate_hz"].unit == "Hz"
        assert metric_map["mgmt_pct"].value == pytest.approx(45.60, abs=0.01)
        assert metric_map["mgmt_pct"].unit == "%"
        assert metric_map["deauth_count"].value == 19.0
        assert metric_map["predicted_class"].value == 2.0
        assert metric_map["confidence"].value == pytest.approx(0.90, abs=0.01)
        assert metric_map["inference_us"].value == 210.0
        assert metric_map["dma_drops"].value == 2.0
        assert metric_map["noise_floor_dbm"].value == -94.0
        assert metric_map["noise_floor_dbm"].unit == "dBm"
        assert metric_map["adc_rms"].value == 15.0
        assert metric_map["adc_rms"].unit == "LSB"

        latest = self.engine.get_latest_values("rf-dev-1")
        for name in EXPECTED_METRICS:
            assert name in latest

    @pytest.mark.asyncio
    async def test_configured_device_and_crc_mismatch_rejected(self):
        dev = await device_manager.add_device(
            DeviceCreate(
                name="RF Sentinel",
                port="/dev/ttyUSB99",
                protocol="rf_sentinel_bin",
                baudrate=921600,
            )
        )
        try:
            bad_frame = bytearray(self.decoder.encode(rssi_mean_dbm=-42.0, pkt_rate_hz=300))
            bad_frame[20] ^= 0xFF
            bad_serial = SerialData("bad", bytes(bad_frame), decode_error=True)

            bad_msg = await self.engine.process_line(dev.id, "sess-rf-2", bad_serial)
            assert bad_msg is not None
            assert bad_msg.decoded is not None
            assert bad_msg.decoded["crc_valid"] is False
            assert bad_msg.metrics == []
            assert self.engine.get_latest_values(dev.id) == {}

            good_frame = self.decoder.encode(rssi_mean_dbm=-42.0, pkt_rate_hz=300)
            good_msg = await self.engine.process_line(dev.id, "sess-rf-2", good_frame)
            assert good_msg is not None
            assert good_msg.decoded["crc_valid"] is True
            assert len(good_msg.metrics) == len(EXPECTED_METRICS)
            assert self.engine.get_latest_values(dev.id)["rssi_mean_dbm"] == pytest.approx(
                -42.0, abs=0.01
            )
        finally:
            await device_manager.remove_device(dev.id)
