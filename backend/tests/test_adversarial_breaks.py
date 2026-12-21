"""Adversarial regression tests for UARTScope backend fixes."""
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import devices as devices_routes
from app.api.routes import export as export_routes
from app.api.routes import sessions as sessions_routes
from app.core.device_manager import DeviceInfo, device_manager
from app.core.firmware_compiler import compile_sketch, find_compiled_bin
from app.core.firmware_flasher import flash_firmware
from app.core.performance_tracker import performance_tracker
from app.core.protocol_decoder import RFSentinelBinaryDecoder
from app.core.serial_reader import SerialData, SerialReader
from app.core.session_recorder import session_recorder
from app.core.telemetry_engine import TelemetryEngine
from app.database import get_db
from app.models import DeviceCreate


@pytest.fixture
def decoder():
    return RFSentinelBinaryDecoder()


def _make_device(dev_id: str, name: str, port: str, protocol: str, baudrate: int) -> DeviceInfo:
    dev = DeviceInfo(DeviceCreate(name=name, port=port, protocol=protocol, baudrate=baudrate))
    dev.id = dev_id
    return dev


class TestStreamCoalescingAndSplit:
    @pytest.mark.asyncio
    async def test_102b_coalesced_3_frame_burst(self, decoder):
        engine = TelemetryEngine()
        f1 = decoder.encode(channel=1, pkt_rate_hz=100, noise_floor_dbm=-96, adc_rms=5)
        f2 = decoder.encode(channel=6, pkt_rate_hz=200, noise_floor_dbm=-92, adc_rms=12)
        f3 = decoder.encode(channel=11, pkt_rate_hz=300, noise_floor_dbm=-88, adc_rms=24)
        burst = f1 + f2 + f3
        assert len(burst) == 102

        msg = await engine.process_line("dev-burst", "sess-burst", burst)
        assert msg is not None
        assert msg.message_type == "packet"
        assert msg.decoded is not None
        assert msg.decoded["crc_errors"] == 0
        assert len(msg.decoded["frames"]) == 3
        assert len(msg.metrics) == 33  # 3 frames * 11 metrics
        assert msg.formatted is not None
        assert msg.formatted.count("[RF_SENTINEL]") == 3
        latest = engine.get_latest_values("dev-burst")
        assert latest["pkt_rate_hz"] == 300.0
        assert latest["noise_floor_dbm"] == -88.0
        assert latest["adc_rms"] == 24.0

    @pytest.mark.asyncio
    async def test_11b_12b_11b_split_reassembly(self, decoder):
        engine = TelemetryEngine()
        dev = await device_manager.add_device(
            DeviceCreate(
                name="SplitRF",
                port="/dev/ttyUSB77",
                protocol="rf_sentinel_bin",
                baudrate=921600,
            )
        )
        try:
            frame = decoder.encode(
                channel=6,
                pkt_rate_hz=512,
                noise_floor_dbm=-91,
                adc_rms=33,
            )
            c1, c2, c3 = frame[:11], frame[11:23], frame[23:]
            assert (len(c1), len(c2), len(c3)) == (11, 12, 11)

            m1 = await engine.process_line(dev.id, "sess-split", c1)
            assert m1.metrics == []
            assert m1.decoded.get("pending") is True

            m2 = await engine.process_line(dev.id, "sess-split", c2)
            assert m2.metrics == []
            assert m2.decoded.get("pending") is True

            m3 = await engine.process_line(dev.id, "sess-split", c3)
            assert m3.decoded["crc_valid"] is True
            assert len(m3.metrics) == 11
            assert engine.get_latest_values(dev.id)["pkt_rate_hz"] == 512.0
            assert engine.get_latest_values(dev.id)["adc_rms"] == 33.0
        finally:
            await device_manager.remove_device(dev.id)

    @pytest.mark.asyncio
    async def test_embedded_0x0a_and_whitespace_only_binary_not_dropped(self, decoder):
        # Payload with 0x0A embedded in pkt_rate_hz (e.g. 0x000A = 10)
        frame = decoder.encode(pkt_rate_hz=0x000A, adc_rms=10)
        assert b"\x0a" in frame[5:32]

        decoded = decoder.decode(frame)
        assert decoded["crc_valid"] is True
        assert decoded["pkt_rate_hz"] == 10

        # SerialReader._emit must not drop a binary frame whose stripped UTF-8 text is empty
        reader = SerialReader()
        received = []
        dev = _make_device("dev-ws", "WS", "/dev/null", "rf_sentinel_bin", 921600)
        await reader._emit(dev, "s1", lambda d, s, data: received.append(data), b"\x0a\x20\x09")
        assert len(received) == 1
        assert received[0].raw_bytes == b"\x0a\x20\x09"


class TestCRCErrorsAndByteAccounting:
    @pytest.mark.asyncio
    async def test_crc_mismatch_error_counting(self, decoder):
        engine = TelemetryEngine()
        good = decoder.encode(pkt_rate_hz=100)
        bad = bytearray(decoder.encode(pkt_rate_hz=200))
        bad[17] ^= 0x55
        msg = await engine.process_line("dev-crc", "sess-crc", good + bytes(bad))
        assert msg.decoded["crc_errors"] == 1
        assert len(msg.metrics) == 11
        assert "CRC-16 ERROR" in msg.formatted

    def test_raw_bytes_length_accounting_over_utf8_len(self):
        # 0xFF decodes to U+FFFD (3 bytes in UTF-8) vs 1 raw byte
        sd = SerialData("\ufffd", b"\xff", decode_error=True)
        raw_bytes = getattr(sd, "raw_bytes", None)
        byte_len = len(raw_bytes) if raw_bytes is not None else len(str(sd).encode())
        assert byte_len == 1
        assert len(str(sd).encode()) == 3


class TestDeviceManagerAndSerialReader:
    def test_get_stats_counts_streaming_as_connected(self):
        d = _make_device("dev-stat-1", "S1", "/dev/ttyS90", "rf_sentinel_bin", 921600)
        d.status = "streaming"
        d.session_id = "sess-1"
        device_manager._devices[d.id] = d
        try:
            stats = device_manager.get_stats()
            assert stats["connected"] >= 1
            assert stats["streaming"] >= 1
        finally:
            device_manager._devices.pop(d.id, None)

    @pytest.mark.asyncio
    async def test_serial_reader_pubsub_listeners(self):
        reader = SerialReader()
        cb_events = []
        async_events = []

        def sync_cb(dev_id, sess_id, data):
            cb_events.append((dev_id, sess_id, data.raw_bytes))

        async def async_cb(dev_id, sess_id, data):
            async_events.append((dev_id, sess_id, data.raw_bytes))

        reader.add_listener(sync_cb)
        reader.add_listener(async_cb)

        dev = _make_device("dev-pub", "Pub", "/dev/null", "serial", 115200)
        await reader._emit(dev, "s-pub", None, b"TEMP:25\n")
        assert cb_events == [("dev-pub", "s-pub", b"TEMP:25\n")]
        assert async_events == [("dev-pub", "s-pub", b"TEMP:25\n")]

        reader.remove_listener(sync_cb)
        await reader._emit(dev, "s-pub", None, b"TEMP:26\n")
        assert len(cb_events) == 1
        assert len(async_events) == 2

    @pytest.mark.asyncio
    async def test_serial_reader_disconnect_sets_error_and_tracks_timeout(self):
        reader = SerialReader()
        dev = _make_device("dev-disc", "Disc", "/dev/ttyUSB_NONEXISTENT_999", "rf_sentinel_bin", 921600)
        mock_conn = MagicMock()
        mock_conn.is_open = True
        dev.serial_conn = mock_conn

        with patch.object(performance_tracker, "on_error", new=AsyncMock()) as mock_on_err:
            task = reader._read_loop(dev, "s-disc", None)
            import asyncio
            t = asyncio.create_task(task)
            await asyncio.sleep(0.05)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

            assert dev.status == "error"
            assert dev.error_count >= 1
            assert dev.serial_conn is None
            mock_conn.close.assert_called()
            mock_on_err.assert_awaited_with("dev-disc", "timeout")


def _make_api_client() -> TestClient:
    test_app = FastAPI()
    test_app.include_router(devices_routes.router, prefix="/api")
    test_app.include_router(sessions_routes.router, prefix="/api")
    test_app.include_router(export_routes.router, prefix="/api")

    async def _fake_db():
        fake_result = MagicMock()
        fake_result.scalars.return_value.all.return_value = []
        fake_result.scalar_one_or_none.return_value = None
        db = AsyncMock()
        db.execute = AsyncMock(return_value=fake_result)
        yield db

    test_app.dependency_overrides[get_db] = _fake_db
    return TestClient(test_app)


class TestAPIRoutesAndExport:
    def test_no_307_redirect_on_sessions_and_devices(self):
        with _make_api_client() as client:
            r_sess = client.get("/api/sessions", follow_redirects=False)
            assert r_sess.status_code == 200

            r_dev = client.get("/api/devices", follow_redirects=False)
            assert r_dev.status_code == 200

    def test_patch_device_updates_config(self):
        d = _make_device("dev-patch-1", "Orig", "/dev/ttyS91", "serial", 115200)
        device_manager._devices[d.id] = d
        try:
            with _make_api_client() as client:
                resp = client.patch(
                    f"/api/devices/{d.id}",
                    json={"baudrate": 921600, "protocol": "rf_sentinel_bin", "name": "Updated"},
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["baudrate"] == 921600
                assert body["protocol"] == "rf_sentinel_bin"
                assert body["name"] == "Updated"
        finally:
            device_manager._devices.pop(d.id, None)

    @pytest.mark.asyncio
    async def test_csv_export_reads_name_key_from_session_metrics(self):
        sess_id = "sess-csv-name-test"
        await session_recorder.start_session(sess_id, "dev-csv", "CSV Test")
        await session_recorder.record_metric(
            sess_id,
            {"name": "rssi_mean_dbm", "value": -65.5, "unit": "dBm", "timestamp": "2026-01-01T00:00:00"},
        )
        await session_recorder.stop_session(sess_id)

        with _make_api_client() as client:
            resp = client.get(f"/api/export/csv/dev-csv?session_id={sess_id}&metric_name=rssi_mean_dbm")
            assert resp.status_code == 200
            text = resp.text
            assert "rssi_mean_dbm" in text
            assert "-65.5" in text


class TestFirmwareFixes:
    def test_compile_exports_binaries_and_find_rglob(self, tmp_path):
        nested = tmp_path / "build" / "esp32.esp32.esp32"
        nested.mkdir(parents=True)
        bin_file = nested / "sketch.ino.bin"
        bin_file.write_bytes(b"\xe9\x00")
        assert find_compiled_bin(tmp_path) == bin_file

        with patch("app.core.firmware_compiler.ToolManager") as mock_tm, \
             patch("app.core.firmware_compiler.subprocess.run") as mock_run:
            mock_tm.return_value.arduino_cli.return_value = "/usr/bin/arduino-cli"
            mock_run.return_value = MagicMock(returncode=0)
            compile_sketch(tmp_path, "esp32:esp32:esp32")
            argv = mock_run.call_args[0][0]
            assert "--export-binaries" in argv

    def test_flasher_uses_0x0_for_c3_s3_c6_and_merged(self, tmp_path):
        bin_file = tmp_path / "app.bin"
        bin_file.write_bytes(b"\x00" * 16)
        merged = tmp_path / "app.merged.bin"
        merged.write_bytes(b"\x00" * 16)

        with patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
            flash_firmware(bin_file, "/dev/ttyUSB0", board_type="esp32c3")
            assert "0x0" in mock_run.call_args[0][0]

            flash_firmware(merged, "/dev/ttyUSB0")
            assert "0x0" in mock_run.call_args[0][0]
