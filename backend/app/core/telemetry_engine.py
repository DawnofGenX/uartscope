"""Telemetry Engine — parses incoming data, classifies messages, extracts metrics."""
import asyncio
import logging
import re
from datetime import datetime
from typing import Dict, List, Optional, Callable, Any
from dataclasses import dataclass, field

from app.config import settings

logger = logging.getLogger(__name__)

# Pattern to extract metrics like TEMP:25, VOLTAGE:3.3, HUMIDITY:60
METRIC_PATTERN = re.compile(
    r'([A-Z][A-Z0-9_]+)\s*[:=]\s*(-?\d+\.?\d*)\s*([A-Za-z%°]*)'
)

# Pattern for JSON-like structured data: {"temp": 25.5, "humidity": 60}
JSON_METRIC_KEYS = {"temp", "temperature", "humidity", "voltage", "current",
                    "power", "pressure", "altitude", "speed", "rpm",
                    "adc", "pwm", "freq", "frequency", "rssi", "snr"}

RF_SENTINEL_METRICS = (
    ("rssi_mean_dbm", "dBm"),
    ("rssi_std_db", "dB"),
    ("pkt_rate_hz", "Hz"),
    ("mgmt_pct", "%"),
    ("deauth_count", "count"),
    ("predicted_class", None),
    ("confidence", None),
    ("inference_us", "µs"),
    ("dma_drops", "count"),
)


@dataclass
class Metric:
    name: str
    value: float
    unit: Optional[str] = None
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class ParsedMessage:
    raw: str
    timestamp: datetime
    message_type: str  # "metric", "log", "packet", "json"
    metrics: List[Metric] = field(default_factory=list)
    log_level: Optional[str] = None
    decoded: Optional[Dict[str, Any]] = None


class TelemetryEngine:
    """Parses incoming serial data streams and extracts telemetry."""

    def __init__(self):
        self._callbacks: List[Callable[[ParsedMessage], None]] = []
        self._buffer: Dict[str, str] = {}  # device_id -> line buffer
        self._metrics_history: Dict[str, List[Metric]] = {}  # metric_name -> history
        self._lock = asyncio.Lock()

    def register_callback(self, fn: Callable[[ParsedMessage], None]):
        """Register a callback for parsed messages."""
        self._callbacks.append(fn)

    async def process_line(self, device_id: str, session_id: str, raw_line: str):
        """Process a single line (or binary frame) of data from a device."""
        if isinstance(raw_line, (bytes, bytearray)):
            raw_bytes: Optional[bytes] = bytes(raw_line)
            clean_line = raw_bytes.decode("utf-8", errors="replace").strip()
        else:
            raw_bytes = getattr(raw_line, "raw_bytes", None)
            clean_line = raw_line.strip() if isinstance(raw_line, str) else ""

        if not clean_line and not raw_bytes:
            return

        from app.core.device_manager import device_manager
        device = device_manager.get_device(device_id)
        protocol = getattr(device, "protocol", None) if device else None

        msg = self._parse(clean_line, raw_bytes=raw_bytes, protocol=protocol)
        device_key = f"{device_id}:{msg.timestamp.isoformat()}"

        # Store metrics in history
        async with self._lock:
            for metric in msg.metrics:
                key = f"{device_id}:{metric.name}"
                if key not in self._metrics_history:
                    self._metrics_history[key] = []
                self._metrics_history[key].append(metric)
                # Trim to max size
                if len(self._metrics_history[key]) > settings.max_history_per_metric:
                    self._metrics_history[key] = self._metrics_history[key][-settings.max_history_per_metric:]

        # Notify callbacks
        for cb in self._callbacks:
            try:
                if asyncio.iscoroutinefunction(cb):
                    await cb(msg)
                else:
                    cb(msg)
            except Exception as e:
                logger.error(f"Callback error: {e}")

        # Return the parse. process_line previously returned None, so every
        # caller that wanted the metrics from the line it had just processed had
        # to re-parse it or go through a callback. Returning it is what lets the
        # session recorder and the alert engine consume the same single parse.
        return msg

    def _parse(
        self,
        line: str,
        raw_bytes: Optional[bytes] = None,
        protocol: Optional[str] = None,
    ) -> ParsedMessage:
        """Parse a line or binary frame into structured data."""
        msg = ParsedMessage(raw=line, timestamp=datetime.utcnow(), message_type="log")

        # Try RF Sentinel 34-byte binary telemetry frame when raw bytes are available
        if raw_bytes is not None:
            from app.core.protocol_decoder import protocol_manager
            decoder = protocol_manager.get_decoder("rf_sentinel_bin")
            is_rf_proto = (protocol or "").strip().lower() == "rf_sentinel_bin"
            if decoder is not None and (is_rf_proto or decoder.can_decode(raw_bytes) > 0.3):
                decoded = decoder.decode(raw_bytes)
                msg.message_type = "packet"
                msg.decoded = decoded
                if decoded.get("crc_valid"):
                    for metric_name, unit in RF_SENTINEL_METRICS:
                        val = decoded.get(metric_name)
                        if isinstance(val, (int, float)):
                            msg.metrics.append(
                                Metric(
                                    name=metric_name,
                                    value=float(val),
                                    unit=unit,
                                    timestamp=msg.timestamp,
                                )
                            )
                return msg

        # Try JSON parsing first
        if line.startswith("{") and line.endswith("}"):
            try:
                import json
                data = json.loads(line)
                msg.message_type = "json"
                msg.decoded = data
                for key, val in data.items():
                    if isinstance(val, (int, float)) and key.lower() in JSON_METRIC_KEYS:
                        metric = Metric(
                            name=key.upper(),
                            value=float(val),
                            unit=self._infer_unit(key),
                            timestamp=msg.timestamp,
                        )
                        msg.metrics.append(metric)
                if msg.metrics:
                    return msg
            except (json.JSONDecodeError, ValueError):
                pass

        # Try KEY:VALUE pattern
        matches = METRIC_PATTERN.findall(line)
        if matches:
            msg.message_type = "metric"
            for name, value_str, unit in matches:
                try:
                    value = float(value_str)
                    metric = Metric(
                        name=name,
                        value=value,
                        # The pattern captures a trailing unit when the line
                        # carries one ("TEMP:23.4C"), but the far more common
                        # bare form ("TEMP:23.4") leaves it empty. Falling back
                        # to name inference here is what makes units available
                        # at all; without it every metric from this path reports
                        # unit=None and the UI has nothing to group axes by.
                        unit=(unit or None) or self._infer_unit(name),
                        timestamp=msg.timestamp,
                    )
                    msg.metrics.append(metric)
                except ValueError:
                    continue
            return msg

        # Detect log levels
        line_upper = line.upper()
        for level in ["ERROR", "WARN", "WARNING", "INFO", "DEBUG", "TRACE"]:
            if level in line_upper:
                msg.log_level = level
                break

        return msg

    def _infer_unit(self, key: str) -> Optional[str]:
        """Infer unit from metric name."""
        key_lower = key.lower()
        unit_map = {
            "temp": "°C", "temperature": "°C",
            "humidity": "%",
            "voltage": "V", "current": "A", "power": "W",
            "pressure": "hPa", "altitude": "m",
            "speed": "m/s", "rpm": "RPM",
            "rssi": "dBm", "snr": "dB",
            "freq": "Hz", "frequency": "Hz",
        }
        return unit_map.get(key_lower)

    def get_history(self, device_id: str, metric_name: str, limit: int = 1000) -> List[Metric]:
        """Get historical metrics for a device."""
        key = f"{device_id}:{metric_name}"
        history = self._metrics_history.get(key, [])
        return history[-limit:]

    def get_all_metrics(self, device_id: str) -> Dict[str, List[Metric]]:
        """Get all metric history for a device."""
        result = {}
        prefix = f"{device_id}:"
        for key, history in self._metrics_history.items():
            if key.startswith(prefix):
                metric_name = key[len(prefix):]
                result[metric_name] = history
        return result

    def get_latest_values(self, device_id: str) -> Dict[str, float]:
        """Get the most recent value for each metric."""
        result = {}
        prefix = f"{device_id}:"
        for key, history in self._metrics_history.items():
            if key.startswith(prefix) and history:
                metric_name = key[len(prefix):]
                result[metric_name] = history[-1].value
        return result

    def clear_history(self, device_id: Optional[str] = None):
        """Clear metric history."""
        if device_id:
            prefix = f"{device_id}:"
            keys_to_remove = [k for k in self._metrics_history if k.startswith(prefix)]
            for k in keys_to_remove:
                del self._metrics_history[k]
        else:
            self._metrics_history.clear()


# Singleton
telemetry_engine = TelemetryEngine()
