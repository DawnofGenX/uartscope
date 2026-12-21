"""UARTScope Pro - Desktop Application (NiceGUI)"""
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
import types
import uuid
from datetime import datetime, timedelta

# Add backend to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backend'))

from nicegui import ui, app

from uartscope_follow import follow_hook_js, scroll_to_bottom_js
from uartscope_theme import (
    inject_theme_css,
    icon,
    STATUS,
    ACCENT,
    TEXT,
)

from app.core.device_manager import device_manager
from app.core.telemetry_engine import telemetry_engine, Metric
from app.core.session_recorder import session_recorder
from app.core.session_bundle import build_bundle, describe_bundle
from app.core.alert_engine import alert_engine, AlertRule
from app.core.serial_reader import serial_reader
from app.core.websocket_hub import ws_manager
from app.core.protocol_decoder import protocol_manager
from app.core.performance_tracker import performance_tracker
from app.core.mqtt_client import mqtt_manager
from app.core.board_detector import SUPPORTED_BOARDS, detect_board
from app.core.firmware_compiler import compile_sketch, find_compiled_bin
from app.core.firmware_flasher import flash_firmware
from app.models import DeviceCreate

logger = logging.getLogger(__name__)

# ─── State ───────────────────────────────────────────────────────────────────
selected_device = None
selected_session = None
current_tab = 'devices'

# ─── Helpers ─────────────────────────────────────────────────────────────────
def _notify(client, message, type='info', timeout=None):
    """Show a notification from a context that has no NiceGUI slot.

    `ui.notify()` reads the client out of NiceGUI's context, which only works
    while a page is being built. Anything running later — a background
    asyncio task, a callback, a timer — has an empty slot stack, and calling
    `ui.notify()` there raises RuntimeError before the message is ever sent.

    That failure is silent by nature: the RuntimeError is raised inside the
    caller's `except` block or swallowed by the task, so the notification
    simply does not appear. Passing the client captured at build time pushes
    the message directly to the browser, so a genuine error report actually
    reaches the user instead of vanishing.

    Falls back to the logger if the client is gone (e.g. the socket closed),
    so a notification path can never take down the loop that called it.
    """
    try:
        options = {'message': str(message), 'type': type, 'position': 'bottom'}
        if timeout is not None:
            options['timeout'] = timeout
        client.outbox.enqueue_message('notify', options, client.id)
    except Exception as exc:                    # noqa: BLE001 - last resort
        logger.warning("could not deliver notification %r: %s", message, exc)

def format_bytes(b):
    if b < 1024: return f"{b} B"
    if b < 1024*1024: return f"{b/1024:.1f} KB"
    return f"{b/(1024*1024):.1f} MB"

def format_duration(started, ended=None, seconds=None):
    try:
        if seconds is not None:
            d = int(seconds)
        else:
            s = datetime.fromisoformat(started)
            e = datetime.fromisoformat(ended) if ended else datetime.utcnow()
            d = int((e - s).total_seconds())
    except:
        return "-"
    if d < 60: return f"{d}s"
    if d < 3600: return f"{d//60}m {d%60}s"
    return f"{d//3600}h {(d%3600)//60}m"

# Alert severity -> status token KEY (not a colour). Callers resolve the key
# through the theme, so a severity can never drift from the palette. v1 returned
# raw hex here with no relationship to anything else in the UI.
SEVERITY_TOKEN = {
    'critical': 'error',
    'warning': 'warn',
    'info': 'info',
}


_COOLDOWN_SECONDS = {'10s': 10, '30s': 30, '60s': 60, '300s': 300,
                     '900s': 900}


def severity_token(sev):
    """Map an alert severity to a v2 status token key."""
    return SEVERITY_TOKEN.get((sev or 'warning').lower(), 'warn')


def severity_color(sev):
    """Map an alert severity to its resolved colour. For inline styles only;
    prefer a token class so the value stays in the theme."""
    return {
        'critical': STATUS['error'],
        'warning': STATUS['warn'],
        'info': STATUS['info'],
    }.get(sev, STATUS['idle'])

def get_stats():
    return device_manager.get_stats()

def get_devices():
    return device_manager.get_all_devices()

def get_alert_rules():
    return alert_engine.get_all_rules()

def get_alert_events():
    return alert_engine.get_alert_history()

def get_sessions():
    return session_recorder.list_sessions()

# ─── Sidebar ─────────────────────────────────────────────────────────────────
# v2: labelled rail with inline SVG icons.
#
# v1 rendered nine bare unicode glyphs (◈▸◇⚡☁◉⟳⬡🛒) with no text label, no
# tooltip and no accessible name — the labels existed in the nav tuple but were
# never passed to the button. The drawer was also inline-pinned to 56px, so
# labels would have clipped even if rendered.
#
# The rail collapses to icons below 1024px via CSS; because the label is real
# text rather than a title attribute, the accessible name survives the collapse.

# The live line buffer, shared between the Terminal (which fills it from the
# serial reader) and the Decoder (whose live mode consumes it). It was a local
# of terminal_page(), which made it unreachable from any other screen.
_LINE_BUFFER: dict[str, list] = {'lines': []}

# UI-level serial tap registry so Terminal and Decoder can subscribe to a
# running device stream without re-calling serial_reader.start_device().
# If the backend SerialReader ever exposes add_listener/remove_listener, we
# forward to it as well.
_SERIAL_LISTENERS: dict[int, tuple] = {}
_SERIAL_LISTENER_SEQ = 0


def _add_serial_listener(callback, device_id=None):
    """Register a callback(device_id, session_id, data, parsed=None) for live serial data."""
    global _SERIAL_LISTENER_SEQ
    _SERIAL_LISTENER_SEQ += 1
    token = _SERIAL_LISTENER_SEQ
    _SERIAL_LISTENERS[token] = (device_id, callback)
    if hasattr(serial_reader, 'add_listener'):
        try:
            serial_reader.add_listener(callback)
        except Exception:
            pass
    return token


def _remove_serial_listener(token):
    """Unregister a previously added serial listener token."""
    entry = _SERIAL_LISTENERS.pop(token, None)
    if entry is not None and hasattr(serial_reader, 'remove_listener'):
        try:
            serial_reader.remove_listener(entry[1])
        except Exception:
            pass


def _dispatch_serial_tap(dev_id, sess_id, data, parsed=None):
    """Fan out incoming serial frames to active UI listeners."""
    for _token, (target_dev_id, cb) in list(_SERIAL_LISTENERS.items()):
        if target_dev_id is not None and target_dev_id != dev_id:
            continue
        try:
            res = cb(dev_id, sess_id, data, parsed)
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)
        except Exception:
            logger.exception("serial listener callback failed")


def _resolve_selected_device():
    """Return the active device, auto-selecting first streaming or registered device if needed."""
    global selected_device
    all_devs = device_manager.get_all_devices()
    if selected_device is not None:
        dev_id = getattr(selected_device, 'id', None)
        if dev_id == 'demo-device' and not all_devs:
            return selected_device
        live_dev = device_manager.get_device(dev_id) if dev_id else None
        if live_dev is not None:
            selected_device = live_dev
            return selected_device
        selected_device = None

    for dev in all_devs:
        if getattr(dev, 'status', None) == 'streaming':
            selected_device = dev
            return selected_device
    for dev in all_devs:
        if getattr(dev, 'status', None) == 'connected':
            selected_device = dev
            return selected_device
    if all_devs:
        selected_device = all_devs[0]
        return selected_device
    return None


def _get_session_data_sync(sid):
    """Return in-memory session dict if available (supports get_session or _sessions)."""
    if not sid:
        return None
    if hasattr(session_recorder, 'get_session'):
        return session_recorder.get_session(sid)
    sessions_map = getattr(session_recorder, '_sessions', {})
    return sessions_map[sid] if sid in sessions_map else None


def _format_parsed_summary(parsed, line):
    """Produce a clean human-readable summary for text or binary SerialData frames."""
    formatted = getattr(parsed, 'formatted', None)
    if formatted:
        return formatted
    decoded = getattr(parsed, 'decoded', None)
    if isinstance(decoded, dict):
        if decoded.get('type') == 'rf_sentinel_bin':
            if not decoded.get('crc_valid', True):
                return f"RF Sentinel [CRC ERR] {decoded.get('error', '')}".strip()
            conf = decoded.get('confidence', 0.0)
            return (
                f"RF ch={decoded.get('channel', '?')} "
                f"{decoded.get('class_name', 'UNKNOWN')} ({conf:.0%}) "
                f"rssi={decoded.get('rssi_mean_dbm', '?')}dBm "
                f"pkt={decoded.get('pkt_rate_hz', '?')}Hz "
                f"deauth={decoded.get('deauth_count', 0)}"
            )
    raw_bytes = getattr(line, 'raw_bytes', None)
    if getattr(line, 'decode_error', False) and raw_bytes:
        return raw_bytes.hex(' ').upper()
    text = str(line).strip()
    if text:
        return text
    if raw_bytes:
        return raw_bytes.hex(' ').upper()
    return ''


NAV_ITEMS = [
    ('devices', 'devices', 'Devices', True),
    ('terminal', 'terminal', 'Terminal', True),
    ('charts', 'charts', 'Charts', True),
    ('performance', 'performance', 'Performance', False),
    ('mqtt', 'mqtt', 'MQTT', False),
    ('alerts', 'alerts', 'Alerts', True),
    ('sessions', 'sessions', 'Sessions', True),
    ('decoder', 'decoder', 'Decoder', True),
    ('marketplace', 'marketplace', 'Marketplace', False),
    ('firmware', 'firmware', 'Firmware', True),
]

NAV_TAB_IDS = {tid for tid, *_ in NAV_ITEMS}

# Every screen has been rebuilt to the v2 treatment, so the "Not yet v2" pill
# no longer has anything to mark. Kept as an empty set rather than deleted: the
# header still reads it, and a future screen can opt back in explicitly.
V2_PENDING = set()


def nav_label(tab_id):
    for tid, _icon, label, _v2 in NAV_ITEMS:
        if tid == tab_id:
            return label
    return tab_id.replace('-', ' ').title()


def build_sidebar():
    # Width: ui.left_drawer() has no width parameter, so it goes through props
    # as Quasar's `width`. Quasar then offsets .q-page-container by that amount
    # itself. Setting width via .style() or a CSS class instead made the aside
    # 200px while the page container kept its own zero offset, so the rail
    # rendered ON TOP of the header and the empty state.
    drawer = ui.left_drawer(fixed=True)
    drawer.props('width=200')
    with drawer:
        with ui.column().classes('w-full h-full'):
            with ui.row().classes('items-center gap-3 px-4 py-5'):
                ui.html(icon('brand', 22, 'us-brand-mark'))
                ui.label('UARTScope').classes('us-subhead')

            ui.label('MONITOR').classes('us-label us-muted px-4 pb-2')

            nav_col = ui.column().classes('w-full px-2 gap-1')
            for tab_id, icon_name, label, is_v2 in NAV_ITEMS:
                is_active = current_tab == tab_id
                with nav_col:
                    btn = ui.button(on_click=lambda t=tab_id: switch_tab(t))
                    btn.props('flat no-caps unelevated')
                    btn.classes('us-rail-item')
                    if not is_v2:
                        btn.classes('opacity-60')
                    if is_active:
                        # aria-current marks the active item for assistive tech;
                        # CSS adds the terracotta rail and a weight bump, so the
                        # selected state never depends on colour alone.
                        btn.props('aria-current=page')
                    with btn:
                        ui.html(icon(icon_name, 20))
                        ui.label(label).classes('us-rail-label text-[13px]')

            ui.space()
            _build_rail_footer()


# One observable dict drives every piece of live status text in the shell, so
# the header and the rail can never disagree with each other or with the page
# body. NiceGUI's bind_text_from polls it, so any state change only has to
# write here -- no shell rebuild required.
_STATUS_SRC: dict[str, str] = {
    'device_ratio': '0/0',
    'received': '0 B',
    'headline': 'No devices',
}

# Live dot elements, so _refresh_status() can restyle them without a rebuild.
_STATUS_DOTS: list = []


def _set_dot(el, state):
    """Apply the dot colour for a status state. Colour is always accompanied by
    the headline text, so it is never the only signal."""
    el.style(f'color: {STATUS[state]}')


def _refresh_status():
    """Recompute global status text and push it to every live label."""
    stats = get_stats()
    total = stats.get('total', 0)
    connected = stats.get('connected', 0)
    streaming = stats.get('streaming', 0)

    if streaming:
        headline = f"Streaming {streaming}"
    elif connected:
        headline = f"{connected} of {total} connected"
    elif total:
        headline = f"{total} registered, none started"
    elif selected_device is not None:
        # A device is bound (preview/demo, or a selection made earlier in this
        # session) but none is registered with the manager. Saying "No devices"
        # here contradicts the page body, which is showing that device's data.
        headline = "Preview device"
    else:
        headline = "No devices"

    _STATUS_SRC['device_ratio'] = f"{connected}/{total}"
    _STATUS_SRC['received'] = format_bytes(stats['total_bytes_received'])
    _STATUS_SRC['headline'] = headline

    state = 'live' if streaming else ('info' if connected else 'idle')
    for dot in _STATUS_DOTS:
        try:
            _set_dot(dot, state)
        except Exception:
            # A dot from a previous page build can be detached by now; that is
            # not worth failing a status refresh over.
            pass


def _build_rail_footer():
    """Global counters, pinned to the bottom of the rail.

    The labels are registered as live status text so _refresh_status() can
    update them in place. v1 rebuilt the shell only on page navigation, which
    left the rail reading 0/0 while the device list below it showed a device --
    the header and the content disagreeing is worse than either being stale.
    """
    stats = get_stats()
    with ui.column().classes(
            'w-full px-4 py-4 gap-2 border-t border-[rgba(176,174,165,0.16)]'):
        with ui.row().classes('items-baseline justify-between w-full'):
            ui.label(f"{stats['connected']}/{stats['total']}").classes(
                'us-mono').bind_text_from(_STATUS_SRC, 'device_ratio')
            ui.label('Devices').classes('us-micro')
        with ui.row().classes('items-baseline justify-between w-full'):
            ui.label().classes('us-mono').bind_text_from(
                _STATUS_SRC, 'received')
            ui.label('Received').classes('us-micro')


# ─── Pages ───────────────────────────────────────────────────────────────────

# Baud rates offered in the add-device form. Ordered by how often embedded devs
# actually use them, so the common case needs no scrolling.
COMMON_BAUDRATES = [9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600]

# Connection states -> status token. A single accent colour cannot carry four
# distinct states, and v1 gave every state the same blue.
DEVICE_STATE_COLOR = {
    'streaming': 'live',
    'connected': 'info',
    'registered': 'idle',
    'error': 'error',
    'disconnected': 'idle',
}


def _device_state(dev):
    """Return (token_key, human label) for a device's connection state."""
    status = (getattr(dev, 'status', None) or 'registered').lower()
    if status == 'streaming':
        return 'live', 'Streaming'
    if status == 'connected':
        return 'info', 'Connected'
    if status in ('error', 'failed'):
        return 'error', 'Error'
    return 'idle', 'Ready'


def devices_page():
    """Devices: an Operate surface.

    The correct archetype here is Operate -- the user is acting on a fleet of
    ports. v1 rendered this landing screen as a stack of decorative cards with a
    dead-end empty state ("Connect a serial device" with no way to do it) and
    reported no live rate, even though the backend tracks bytes and packets.

    v2 makes the empty state actionable -- it can actually scan for ports,
    because device_manager.detect_ports() already existed and was never called
    from the UI -- and switches connected devices to dense rows.
    """
    container = ui.column().classes('w-full gap-5')
    scan_state = {'running': False, 'ports': [], 'error': None, 'scanned': False}

    def refresh_devices():
        stats = get_stats()
        devices = get_devices()
        container.clear()
        _refresh_status()
        # MUST re-enter the container. After clear(), NiceGUI's ambient context
        # still points at the now-deleted slot, so building without this raises
        # "The parent element this slot belongs to has been deleted" -- which
        # silently blanked the page on the first scan click.
        with container:
            _devices_body(stats, devices, scan_state, refresh_devices, {
                'start': start_device,
                'stop': stop_device,
                'reconnect': toggle_reconnect,
                'terminal': open_terminal,
                'charts': open_charts,
                'configure': configure_device,
                'disconnect': disconnect_device,
                'delete': delete_device,
            })

    async def start_device(device):
        global selected_device
        try:
            ok = await device_manager.connect(device.id)
            if not ok:
                ui.notify(f"Could not open {device.port}", type='negative')
                refresh_devices()
                return
            session_id = str(uuid.uuid4())
            await session_recorder.start_session(session_id, device.id, f"Session {device.name}")
            device.session_id = session_id
            device.status = 'streaming'

            async def on_data(dev_id=device.id, sess_id=session_id, line=""):
                raw_bytes = getattr(line, "raw_bytes", None)
                byte_count = len(raw_bytes) if raw_bytes else len(str(line).encode("utf-8", errors="replace"))
                await performance_tracker.on_packet_received(dev_id, byte_count)

                parsed = await telemetry_engine.process_line(
                    dev_id, sess_id, line)
                decoded = getattr(parsed, "decoded", None)
                if isinstance(decoded, dict) and decoded.get("crc_valid") is False:
                    await performance_tracker.on_error(dev_id, "checksum")
                    dev_obj = device_manager.get_device(dev_id)
                    if dev_obj is not None:
                        dev_obj.error_count += 1

                summary = _format_parsed_summary(parsed, line)
                raw_hex = (
                    raw_bytes.hex(" ").upper()
                    if raw_bytes
                    else str(line).encode("utf-8", errors="replace").hex(" ").upper()
                )
                await session_recorder.record_packet(
                    sess_id, {
                        "device_id": dev_id,
                        "raw": str(line),
                        "raw_hex": raw_hex,
                        "summary": summary,
                    })

                ts_now = datetime.utcnow().strftime('%H:%M:%S')
                up_sum = summary.upper()
                line_kind = (
                    'error' if any(w in up_sum for w in ('ERROR', 'FATAL', 'CRC ERR')) else
                    'warn' if any(w in up_sum for w in ('WARN', 'WARNING', 'DEAUTH_JAMMING', 'CONGESTION')) else
                    'metric' if getattr(parsed, 'metrics', None) else 'log'
                )
                _LINE_BUFFER['lines'].append((ts_now, summary, line_kind, raw_hex))
                del _LINE_BUFFER['lines'][:-5000]
                _dispatch_serial_tap(dev_id, sess_id, line, parsed)

                # Record the parsed metrics into the session.
                for metric in getattr(parsed, 'metrics', None) or []:
                    await session_recorder.record_metric(
                        sess_id, {"name": metric.name, "value": metric.value,
                                  "unit": metric.unit,
                                  "timestamp": metric.timestamp.isoformat()})

                # Evaluate alerts against the metrics this line actually produced.
                for metric in getattr(parsed, 'metrics', None) or []:
                    await alert_engine.evaluate(
                        dev_id, sess_id,
                        Metric(name=metric.name, value=metric.value,
                               unit=metric.unit))

            await serial_reader.start_device(device_manager._devices[device.id], session_id, on_data)
            selected_device = device_manager._devices[device.id]
            ui.notify(f"Started streaming from {device.name}", type='positive')
            refresh_devices()
        except Exception as e:
            ui.notify(f"Could not start {device.name}: {e}", type='negative')
            refresh_devices()

    async def stop_device(device):
        try:
            await serial_reader.stop_device(device.id)
            sid = device_manager._devices[device.id].session_id
            if sid:
                await session_recorder.stop_session(sid)
            device_manager._devices[device.id].session_id = None
            device_manager._devices[device.id].status = 'connected'
            ui.notify(f"Stopped {device.name}", type='info')
            refresh_devices()
        except Exception as e:
            ui.notify(f"Could not stop {device.name}: {e}", type='negative')
            refresh_devices()

    async def disconnect_device(device):
        try:
            await serial_reader.stop_device(device.id)
            dev_obj = device_manager.get_device(device.id)
            if dev_obj and dev_obj.session_id:
                await session_recorder.stop_session(dev_obj.session_id)
                dev_obj.session_id = None
            await device_manager.disconnect(device.id)
            ui.notify(f"Disconnected {device.name}", type='info')
            refresh_devices()
        except Exception as e:
            ui.notify(f"Could not disconnect {device.name}: {e}", type='negative')
            refresh_devices()

    async def delete_device(device):
        global selected_device
        try:
            await serial_reader.stop_device(device.id)
            dev_obj = device_manager.get_device(device.id)
            if dev_obj and dev_obj.session_id:
                await session_recorder.stop_session(dev_obj.session_id)
            await device_manager.remove_device(device.id)
            if selected_device is not None and getattr(selected_device, 'id', None) == device.id:
                selected_device = None
            ui.notify(f"Removed {device.name}", type='info')
            refresh_devices()
        except Exception as e:
            ui.notify(f"Could not delete {device.name}: {e}", type='negative')
            refresh_devices()

    def configure_device(device):
        proto_options = ['serial'] + [d['id'] for d in protocol_manager.list_decoders()]
        if device.protocol and device.protocol not in proto_options:
            proto_options.append(device.protocol)
        baud_options = list(COMMON_BAUDRATES)
        if device.baudrate and device.baudrate not in baud_options:
            baud_options.append(device.baudrate)
            baud_options.sort()

        dlg = ui.dialog()
        with dlg, ui.column().classes('us-dialog w-[420px] gap-3'):
            ui.label(f'Configure {device.port}').classes('us-subhead')
            name_in = ui.input('Name', value=device.name or device.port).classes('w-full us-input').props('outlined dense')
            baud_in = ui.select(baud_options, value=device.baudrate or 115200, label='Baudrate').classes('w-full us-input').props('outlined dense')
            proto_in = ui.select(proto_options, value=device.protocol or 'serial', label='Protocol').classes('w-full us-input').props('outlined dense')

            async def _save():
                new_name = (name_in.value or '').strip() or device.port
                new_baud = int(baud_in.value or 115200)
                new_proto = proto_in.value or 'serial'
                if hasattr(device_manager, 'update_device'):
                    res = device_manager.update_device(
                        device.id, name=new_name, baudrate=new_baud, protocol=new_proto)
                    if asyncio.iscoroutine(res):
                        await res
                else:
                    dev_obj = device_manager.get_device(device.id)
                    if dev_obj is not None:
                        dev_obj.name = new_name
                        dev_obj.baudrate = new_baud
                        dev_obj.protocol = new_proto
                        if dev_obj.serial_conn and dev_obj.serial_conn.is_open:
                            try:
                                dev_obj.serial_conn.baudrate = new_baud
                            except Exception:
                                pass
                dlg.close()
                ui.notify(f"Updated {new_name} ({new_baud} baud, {new_proto})", type='positive')
                refresh_devices()

            with ui.row().classes('w-full justify-end gap-2'):
                _btn('Cancel', 'us-btn-ghost', dlg.close)
                _btn('Save', 'us-btn-primary', _save)
        dlg.open()

    async def toggle_reconnect(device):
        device.auto_reconnect = not device.auto_reconnect
        ui.notify(
            f"{device.name}: {'auto' if device.auto_reconnect else 'manual'} reconnect",
            type='info')
        refresh_devices()

    def open_terminal(device):
        global selected_device, current_tab
        selected_device = device
        current_tab = 'terminal'
        rebuild()

    def open_charts(device):
        global selected_device, current_tab
        selected_device = device
        current_tab = 'charts'
        rebuild()

    refresh_devices()


def _open_manual_port_dialog(refresh):
    """Dialog to manually register a serial port with custom name, baud, and protocol."""
    proto_options = ['serial'] + [d['id'] for d in protocol_manager.list_decoders()]
    dlg = ui.dialog()
    with dlg, ui.column().classes('us-dialog w-[420px] gap-3'):
        ui.label('Add Manual Port').classes('us-subhead')
        port_in = ui.input('Port', placeholder='/dev/ttyACM0').classes('w-full us-input').props('outlined dense')
        name_in = ui.input('Name (optional)', placeholder='ESP32 RF Sentinel').classes('w-full us-input').props('outlined dense')
        baud_in = ui.select(COMMON_BAUDRATES, value=115200, label='Baudrate').classes('w-full us-input').props('outlined dense')
        proto_in = ui.select(proto_options, value='serial', label='Protocol').classes('w-full us-input').props('outlined dense')

        async def _submit():
            port_val = (port_in.value or '').strip()
            if not port_val:
                ui.notify('Port path is required', type='warning')
                return
            try:
                dev = await device_manager.add_device(DeviceCreate(
                    name=(name_in.value or '').strip() or port_val,
                    port=port_val,
                    baudrate=int(baud_in.value or 115200),
                    protocol=proto_in.value or 'serial',
                ))
                dlg.close()
                ui.notify(f"Added {dev.port} ({dev.baudrate} baud, {dev.protocol})", type='positive')
                refresh()
            except Exception as e:
                ui.notify(f"Could not add {port_val}: {e}", type='negative')

        with ui.row().classes('w-full justify-end gap-2'):
            _btn('Cancel', 'us-btn-ghost', dlg.close)
            _btn('Add', 'us-btn-primary', _submit)
    dlg.open()


def _devices_body(stats, devices, scan_state, refresh, actions):
    """Summary strip, persistent toolbar, plus either the device rows or the empty state."""
    # ── Summary strip ────────────────────────────────────────────────────
    with ui.row().classes('w-full gap-3'):
        for label, val, token in [
            ('Devices', f"{stats['connected']}/{stats['total']}", None),
            ('Received', format_bytes(stats['total_bytes_received']), None),
            ('Streaming', str(stats['streaming']),
             'live' if stats['streaming'] else 'idle'),
        ]:
            with ui.column().classes('us-card flex-1 gap-1 !p-4'):
                ui.label(label).classes('us-label us-muted')
                ui.label(val).classes('us-metric').style(
                    f'color: {STATUS[token]}' if token else '')

    # ── Persistent top toolbar ───────────────────────────────────────────
    ports = scan_state.get('ports') or []
    usb_ports = [
        p for p in ports
        if 'USB' in (p.get('port') or '').upper() or 'ACM' in (p.get('port') or '').upper()
    ]
    with ui.row().classes('us-toolbar w-full items-center gap-2 flex-wrap'):
        scanning = scan_state['running']
        scan_btn = _btn(
            'Scanning…' if scanning else 'Scan for devices',
            'us-btn-primary',
            lambda: _run_scan(scan_state, refresh),
        )
        if scanning:
            scan_btn.disable()
        _btn('+ Add Manual Port', 'us-btn-secondary',
             lambda: _open_manual_port_dialog(refresh))
        if usb_ports:
            target_port = usb_ports[0]
            _btn(
                '+ RF Sentinel (921600 · binary)',
                'us-btn-secondary',
                lambda p=target_port: _add_detected(
                    p, refresh, baudrate=921600, protocol='rf_sentinel_bin'),
            )

    if not devices:
        _devices_empty_state(scan_state, refresh)
    else:
        _device_rows(devices, refresh, actions)
        if ports:
            ui.label(f'DETECTED PORTS ({len(ports)})').classes('us-label us-muted mt-2')
            with ui.column().classes('w-full gap-2'):
                for p in ports:
                    _detected_port_row(p, refresh)


def _device_rows(devices, refresh, actions):
    """Connected devices as dense rows, not cards."""
    ui.label('CONNECTED').classes('us-label us-muted')
    with ui.column().classes('w-full gap-2'):
        for device in devices:
            token, state_label = _device_state(device)
            with ui.row().classes('us-row w-full items-center gap-4'):
                ui.html(f'<span class="us-dot us-dot-{token}">')
                with ui.column().classes('gap-0.5 flex-1 min-w-0'):
                    with ui.row().classes('items-center gap-2 flex-wrap'):
                        ui.label(device.name or 'Unnamed').classes(
                            'us-subhead truncate')
                        ui.label(state_label).classes('us-micro').style(
                            f'color: {STATUS[token]}')
                        ui.label(getattr(device, 'protocol', None) or 'serial').classes(
                            'us-micro us-mono px-2 py-0.5 rounded'
                        ).style('background: rgba(176,174,165,0.12)')
                    with ui.row().classes('items-baseline gap-3'):
                        ui.label(device.port).classes('us-mono us-muted')
                        ui.label(f'{device.baudrate:,} baud').classes(
                            'us-micro us-muted')
                        if getattr(device, 'board_type', None):
                            ui.label(device.board_type).classes(
                                'us-micro us-muted')
                with ui.row().classes('items-center gap-2 flex-wrap'):
                    if device.status == 'streaming':
                        _btn('Stop', 'us-btn-danger',
                             lambda d=device: actions['stop'](d))
                        _btn('Charts', 'us-btn-secondary',
                             lambda d=device: actions['charts'](d))
                        _btn('Terminal', 'us-btn-primary',
                             lambda d=device: actions['terminal'](d))
                    else:
                        _btn('Auto' if device.auto_reconnect else 'Manual',
                             'us-btn-ghost',
                             lambda d=device: actions['reconnect'](d))
                        _btn('Start', 'us-btn-primary',
                             lambda d=device: actions['start'](d))
                    if device.status in ('connected', 'streaming'):
                        _btn('Disconnect', 'us-btn-ghost',
                             lambda d=device: actions['disconnect'](d))
                    _btn('Configure', 'us-btn-ghost',
                         lambda d=device: actions['configure'](d))
                    _btn('Delete', 'us-btn-ghost us-btn-danger',
                         lambda d=device: actions['delete'](d))


def _btn(text, cls, handler):
    """A themed button. NiceGUI stamps Quasar's text-primary on every
    ui.button(); the us-btn-* classes are what actually carry the palette."""
    b = ui.button(text, on_click=handler)
    b.props('flat no-caps')
    b.classes(f'us-btn {cls}')
    return b


def _devices_empty_state(scan_state, refresh):
    """Actionable empty state: scan, list what's there, or learn how.

    v1's version said "Connect a serial device to start monitoring" and offered
    nothing -- a dead end, and the documented first-run failure mode for this
    class of tool. The three distinct outcomes here mirror the real ones:
    no ports, ports found, or scan failed.
    """
    with ui.column().classes('us-empty w-full'):
        with ui.column().classes('gap-2'):
            ui.label('No devices connected').classes('us-display')
            ui.label(
                'Scan for serial ports, or add one manually if your board is '
                'already open in another program.').classes('us-body')

        # Primary action. Disabled while scanning, with the state shown.
        scanning = scan_state['running']
        scan_btn = ui.button(
            'Scanning…' if scanning else 'Scan for devices',
            on_click=lambda: _run_scan(scan_state, refresh),
        ).props('flat no-caps')
        scan_btn.classes('us-btn us-btn-primary')
        if scanning:
            scan_btn.disable()

        # Scan result
        if scan_state['error']:
            with ui.row().classes('items-start gap-2 us-body').style(
                    f'color: {STATUS["error"]}'):
                ui.html(f'<span class="us-dot" style="background:{STATUS["error"]}">')
                ui.label(scan_state['error'])

        ports = scan_state['ports']
        if ports:
            ui.label(f'{len(ports)} port{"" if len(ports) == 1 else "s"} found'
                     ).classes('us-label us-muted mt-2')
            with ui.column().classes('w-full gap-2'):
                for p in ports:
                    _detected_port_row(p, refresh)
        elif scan_state['error'] is None and scan_state['scanned']:
            # Scan ran and genuinely found nothing -- say so plainly, and point
            # at the most common cause rather than leaving a blank region.
            ui.label('No serial ports found').classes('us-subhead')
            ui.label(
                'Check the cable and that the board has power. If another '
                'program has the port open, close it and scan again.'
            ).classes('us-body us-muted')

        # Guidance: a short 3-step path, not a paragraph.
        ui.label('CONNECTING A BOARD').classes('us-label us-muted mt-2')
        with ui.column().classes('us-empty-steps w-full'):
            for i, step in enumerate([
                'Plug the board in over USB. Most ESP32 and Arduino boards '
                'enumerate as a serial port automatically.',
                'Close any other program holding the port — the Arduino IDE '
                'Serial Monitor, PlatformIO monitor, or a previous UARTScope '
                'window all block it.',
                'Scan above, then press Start on the port you want.',
            ], start=1):
                with ui.row().classes('us-empty-step'):
                    ui.label(str(i)).classes('us-step-num')
                    ui.label(step).classes('flex-1')


def _late_bindings():
    """A registry for handlers referenced before they are defined.

    v1 wired `on_click=some_handler` to functions defined further down the same
    page-builder body. Python allows it; the *page* does not survive it -- the
    name is a local that is not yet bound, so constructing the screen raises
    UnboundLocalError and the screen is simply unreachable. Terminal, Charts,
    Decoder, Alerts, Session Detail and MQTT were all broken this way in v1.

    Rather than re-indent six large page builders to hoist each handler above
    the UI, the button binds to `_late('name')`, which resolves the handler when
    the click fires -- by which point the real function is always in scope. The
    page then registers it: `_bind('name', real_handler)`.

    check_handler_order.py statically verifies the pattern is actually used and
    that no page is left with an unresolved reference.
    """
    registry: dict = {}

    def bind(name, fn):
        registry[name] = fn

    def late(name):
        def call(*a, **kw):
            fn = registry.get(name)
            if fn is None:
                raise RuntimeError(f'handler {name!r} was never registered')
            return fn(*a, **kw)
        return call

    return bind, late


def needs_device(title, detail):
    """Render a dead-end guard for screens that require a selected device.

    v1 used a bare centred label on Terminal, Charts and Sessions: "Select a
    device from the Devices tab". It names the problem but gives the user no way
    out of it, from a screen that has no route back. v2 states what is needed
    and offers the one action that resolves it.
    """
    with ui.column().classes('us-empty w-full'):
        with ui.column().classes('gap-2'):
            ui.label(title).classes('us-display')
            ui.label(detail).classes('us-body')
        _btn('Go to Devices', 'us-btn-primary', _goto_devices)


def _goto_devices():
    global current_tab
    current_tab = 'devices'
    rebuild()


def _is_real(value):
    """True when a backend-detected string is actual information.

    detect_ports() returns the literal "n/a" (description) and "Unknown"
    (board_type) for anything it cannot fingerprint. Every Linux machine
    reports ttyS0-ttyS7 whether or not a serial port exists, and those always
    come back unfingerprinted. Rendering those verbatim puts "n/a" in the UI as
    though it were a device description, so they are treated as missing
    everywhere.
    """
    return bool(value) and value.strip().lower() not in (
        'n/a', 'na', 'unknown', 'none', '-', 'null')


def _detected_port_row(port, refresh):
    """One detected port, with baudrate/protocol selectors and a one-click add.

    This is the payoff of the actionable empty state: the user can go from
    nothing registered to a device that is ready to Start, in two clicks.
    """
    board = port.get('board_type') if _is_real(port.get('board_type')) \
        else 'Serial port'
    description = port.get('description') if _is_real(port.get('description')) \
        else ''
    proto_options = ['serial'] + [
        d['id'] for d in protocol_manager.list_decoders()
    ]
    with ui.row().classes('us-row w-full items-center gap-3'):
        ui.html(icon('devices', 18))
        with ui.column().classes('gap-0.5 flex-1 min-w-0'):
            with ui.row().classes('items-baseline gap-2'):
                ui.label(port['port']).classes('us-mono')
                ui.label(board).classes('us-micro us-muted')
            if description:
                ui.label(description).classes('us-micro us-muted truncate')
        baud_sel = ui.select(
            COMMON_BAUDRATES, value=115200, label='Baud',
        ).props('dense outlined').classes('w-28')
        proto_sel = ui.select(
            proto_options, value='serial', label='Protocol',
        ).props('dense outlined').classes('w-36')
        _btn(
            'Add',
            'us-btn-secondary',
            lambda p=port, b=baud_sel, pr=proto_sel: _add_detected(
                p, refresh, baudrate=b.value, protocol=pr.value
            ),
        )


async def _run_scan(scan_state, refresh):
    """Enumerate serial ports via the backend's existing detect_ports().

    detect_ports() has existed in the backend all along; v1's UI simply never
    called it, which is why the empty state could not act on its own advice.
    """
    scan_state['running'] = True
    scan_state['error'] = None
    scan_state['ports'] = []
    try:
        scan_state['ports'] = await device_manager.detect_ports()
    except Exception as e:
        scan_state['error'] = f"Port scan failed: {e}"
    finally:
        scan_state['running'] = False
        scan_state['scanned'] = True
    refresh()


async def _add_detected(port, refresh, baudrate=115200, protocol='serial'):
    """Register a detected port as a device, defaulting to 115200 / serial."""
    try:
        # Name it after the port, not the board guess. The backend reports
        # board_type="Unknown" for anything it cannot fingerprint, and "Unknown"
        # as a device name tells the user nothing they can act on.
        dev = await device_manager.add_device(DeviceCreate(
            name=port['port'],
            port=port['port'],
            baudrate=int(baudrate or 115200),
            protocol=protocol or 'serial',
            board_type=port.get('board_type') if _is_real(
                port.get('board_type')) else None,
            metadata={'description': port.get('description'),
                      'manufacturer': port.get('manufacturer')},
        ))
        ui.notify(
            f"Added {port['port']} ({dev.baudrate} baud, {dev.protocol}) — press Start to connect it",
            type='positive',
        )
        refresh()
    except Exception as e:
        ui.notify(f"Could not add {port['port']}: {e}", type='negative')


def terminal_page():
    """Terminal: the Command/Inspect surface.

    v1 could not be opened at all. It built the command bar -- passing
    `on_click=show_macros_dialog` -- some 70 lines *before* defining that
    handler, so page construction raised UnboundLocalError and the screen died
    with a 500. The error only ever appeared in the server log. Handlers are
    therefore defined before the UI here, and the order is not incidental.

    The other thing v1 got wrong is the one users feel most: it re-rendered the
    log and let the browser stick to the bottom, so scrolling up to read a burst
    of output was impossible -- the view yanked you back down mid-sentence.
    v2 follows Wireshark's model: follow the tail only while the user is already
    at the bottom, otherwise hold position and count the backlog.
    """
    global selected_device

    selected_device = _resolve_selected_device()
    if not selected_device:
        needs_device(
            'No device selected',
            'Pick a device to watch its serial output live. Start one on the '
            'Devices screen if you have not already.')
        return

    # ── State ────────────────────────────────────────────────────────────
    # 'lines' lives in _LINE_BUFFER (module level) so the Decoder's live mode
    # can read the same incoming stream. The rest is per-visit UI state and
    # deliberately stays local.
    terminal_state = {
        'lines': _LINE_BUFFER['lines'], 'search': '', 'case_sensitive': False,
        'regex': False, 'match_count': 0, 'current_match': 0,
        'filter_level': 'all', 'filter_metric': '', 'follow': True,
        'pending': 0, 'rendered': 0, 'hex_mode': False,
        'show_rf_controls': getattr(selected_device, 'protocol', None) == 'rf_sentinel_bin',
    }

    # Seed initial lines from the active session so opening Terminal on an
    # already-streaming device shows live frames immediately.
    if not terminal_state['lines'] and selected_device.session_id:
        sess = _get_session_data_sync(selected_device.session_id)
        if sess and sess.get('packets'):
            for pkt in sess['packets'][-500:]:
                raw_ts = str(pkt.get('ts') or pkt.get('timestamp') or '')
                ts_str = raw_ts[11:19] if len(raw_ts) >= 19 else datetime.utcnow().strftime('%H:%M:%S')
                text = str(pkt.get('summary') or pkt.get('data') or pkt.get('raw') or '')
                raw_hex = str(pkt.get('raw_hex') or '')
                if text or raw_hex:
                    up_t = text.upper()
                    kind = (
                        'error' if any(w in up_t for w in ('ERROR', 'FATAL', 'CRC ERR')) else
                        'warn' if any(w in up_t for w in ('WARN', 'WARNING', 'DEAUTH_JAMMING', 'CONGESTION')) else
                        'log'
                    )
                    terminal_state['lines'].append((ts_str, text or raw_hex, kind, raw_hex))
    command_history = []   # [{'cmd': str, 'timestamp': str}]
    macros = [{'name': 'Scan I2C', 'commands': ['AA', 'BB']}]

    # ── Handlers (all defined before the UI references them) ─────────────
    def send_command():
        cmd = (cmd_input.value or '').strip()
        if not cmd:
            return
        command_history.insert(
            0, {'cmd': cmd, 'timestamp': datetime.utcnow().strftime('%H:%M:%S')})
        del command_history[100:]

        # Captured here, while the page is being built. The task below runs with
        # no slot, where ui.notify() raises RuntimeError and the user is never
        # told whether their command actually went out.
        client = ui.context.client

        async def _send():
            device = device_manager.get_device(selected_device.id)
            if device and device.serial_conn:
                try:
                    device.serial_conn.write((cmd + '\n').encode())
                    _notify(client, f"Sent: {cmd}", type='positive', timeout=2000)
                except Exception as e:
                    _notify(client, f"Send failed: {e}", type='negative')
            else:
                _notify(client, "Device not connected", type='warning')
        asyncio.create_task(_send())
        cmd_input.value = ''

    def replay_command(entry):
        cmd_input.value = entry['cmd']

    def delete_macro(index):
        if 0 <= index < len(macros):
            name = macros[index]['name']
            macros.pop(index)
            ui.notify(f"Deleted macro '{name}'", type='info')
            _rerender_macros()

    def create_macro(name, commands_text, dialog):
        commands = [c.strip() for c in commands_text.strip().split('\n') if c.strip()]
        if not commands:
            ui.notify('Add at least one command', type='warning')
            return
        macros.append({'name': name or 'Unnamed', 'commands': commands})
        dialog.close()
        ui.notify(f"Macro '{name}' created with {len(commands)} commands",
                  type='positive')
        _rerender_macros()

    async def run_macro(macro):
        device = device_manager.get_device(selected_device.id)
        if not device or not device.serial_conn:
            ui.notify("Device not connected", type='warning')
            return
        ui.notify(f"Running macro '{macro['name']}'...", type='info')
        for cmd in macro['commands']:
            try:
                device.serial_conn.write((cmd + '\n').encode())
                await asyncio.sleep(0.1)
            except Exception as e:
                ui.notify(f"Macro failed at '{cmd}': {e}", type='negative')
                return
        ui.notify(f"Macro '{macro['name']}' complete", type='positive')

    # ── Follow-mode ──────────────────────────────────────────────────────
    # The tail test must run in JS: NiceGUI elements expose no scrollTop /
    # scrollHeight / clientHeight, so Python cannot answer "is the user parked at
    # the newest line?" at all. uartscope_follow owns the listener and reports
    # only the boolean that actually changed.
    def _scroll_to_bottom():
        ui.run_javascript(scroll_to_bottom_js())

    def _update_jump_bar():
        n = terminal_state['pending']
        if n:
            jump_bar.text = f"↓ {n:,} new line{'' if n == 1 else 's'}"
            jump_bar.tooltip = "Jump to the newest line and resume following"
        else:
            jump_bar.text = "↓ Following"
            jump_bar.tooltip = "Following the newest line"

    def _jump_to_new():
        """Resume following: clear the backlog, re-render, park at the tail."""
        terminal_state['pending'] = 0
        terminal_state['follow'] = True
        _apply_search_filter()
        _update_jump_bar()

    def _on_follow_change(e):
        """JS reports that the user scrolled away from, or back to, the tail."""
        args = getattr(e, 'args', None)
        if isinstance(args, (list, tuple)) and args:
            following = args[0]
        elif isinstance(args, dict):
            following = args.get('following', True)
        elif isinstance(args, bool):
            following = args
        else:
            following = True
        terminal_state['follow'] = bool(following)
        if following:
            terminal_state['pending'] = 0
        _update_jump_bar()

    # ── Rendering ────────────────────────────────────────────────────────
    def _classify(line):
        """Tag a line so it can be filtered and coloured by kind."""
        up = line.upper()
        if any(w in up for w in ('ERROR', 'FATAL')):
            return 'error'
        if any(w in up for w in ('WARN', 'WARNING')):
            return 'warn'
        if line.startswith('{') and line.endswith('}'):
            return 'json'
        if any(up.startswith(m) for m in (
                'TEMP', 'VOLTAGE', 'HUMIDITY', 'PRESSURE', 'CURRENT', 'POWER',
                'ADC', 'PWM', 'FREQ', 'RSSI', 'SNR')):
            return 'metric'
        return 'log'

    def _matcher(search, case_sensitive, use_regex):
        if not search:
            return None
        import re as _re
        flags = 0 if case_sensitive else _re.IGNORECASE
        try:
            return _re.compile(search if use_regex else _re.escape(search), flags)
        except _re.error:
            # A half-typed regex should not blank the log; it should say it is
            # invalid and otherwise leave the view alone.
            return 'invalid'

    def _passes_level(line, line_type, level):
        if level == 'all':
            return True
        up = line.upper()
        if level in ('ERROR', 'WARN', 'INFO', 'DEBUG'):
            return level in up
        return line_type == level

    def _apply_search_filter():
        """Re-render the log under the current search, filter and follow state."""
        search = terminal_state['search']
        pattern = _matcher(search, terminal_state['case_sensitive'],
                           terminal_state['regex'])
        level = terminal_state['filter_level']
        metric_filter = terminal_state['filter_metric'].strip().upper()

        matches = []
        for i, entry in enumerate(terminal_state['lines']):
            if len(entry) >= 4:
                ts, line, line_type, raw_hex = entry[0], entry[1], entry[2], entry[3]
            else:
                ts, line, line_type = entry[0], entry[1], entry[2]
                raw_hex = ''
            display_line = raw_hex if (terminal_state['hex_mode'] and raw_hex) else line
            if not _passes_level(display_line, line_type, level):
                continue
            if metric_filter and metric_filter not in display_line.upper():
                continue
            is_match = True
            if pattern == 'invalid':
                is_match = False
            elif pattern is not None:
                is_match = bool(pattern.search(
                    display_line if terminal_state['case_sensitive'] else display_line.lower()))
            matches.append((i, ts, display_line, line_type, is_match))

        match_indices = [k for k, m in enumerate(matches) if m and search]
        terminal_state['match_count'] = len(match_indices)

        if pattern == 'invalid':
            match_label.set_text("Invalid regular expression")
        elif match_indices:
            terminal_state['current_match'] = min(
                terminal_state['current_match'], len(match_indices) - 1)
            match_label.set_text(
                f"Match {terminal_state['current_match'] + 1} of "
                f"{len(match_indices):,}")
        elif search:
            match_label.set_text("No matches")
        else:
            match_label.set_text(f"{len(terminal_state['lines']):,} lines")

        # Cap what we paint. The buffer holds 5000 lines; creating one NiceGUI
        # element per line on every batch is what made v1 stutter, and nobody
        # reads 5000 rows on screen at once. The cap still leaves far more
        # scrollback than fits on a monitor.
        MAX_PAINTED = 600
        visible = matches[-MAX_PAINTED:]
        hidden = len(matches) - len(visible)

        log_area.clear()
        with log_area:
            if hidden:
                ui.label(
                    f"… {hidden:,} earlier line{'' if hidden == 1 else 's'} "
                    f"matched but not shown — narrow the filter to see them"
                ).classes('us-log-more')
            for _i, ts, line, line_type, is_match in visible:
                ui.label(f"[{ts}] {line}").classes(
                    f'us-log-line us-log-{line_type}').style(
                    'background: rgba(201,100,66,0.18); border-radius:2px;'
                    if is_match and search else '')

        # Follow-mode: only move the viewport if the user was already at the
        # tail. Otherwise preserve where they scrolled to and count the backlog.
        if terminal_state['follow']:
            _scroll_to_bottom()
        else:
            added = len(matches) - terminal_state['rendered']
            if added > 0:
                terminal_state['pending'] += added
                _update_jump_bar()
        terminal_state['rendered'] = len(matches)

    def navigate_match(direction):
        if direction == '__init__':
            return
        if terminal_state['match_count'] == 0:
            return
        terminal_state['current_match'] = (
            terminal_state['current_match'] + direction) % terminal_state['match_count']
        _apply_search_filter()

    def clear_search():
        terminal_state['search'] = ''
        terminal_state['filter_level'] = 'all'
        terminal_state['filter_metric'] = ''
        terminal_state['current_match'] = 0
        _apply_search_filter()

    def toggle_case():
        terminal_state['case_sensitive'] = not terminal_state['case_sensitive']
        _apply_search_filter()

    def toggle_regex():
        terminal_state['regex'] = not terminal_state['regex']
        _apply_search_filter()

    def toggle_hex():
        terminal_state['hex_mode'] = not terminal_state['hex_mode']
        hex_btn.text = 'Hex: ON' if terminal_state['hex_mode'] else 'Hex'
        _apply_search_filter()

    def toggle_rf_strip():
        terminal_state['show_rf_controls'] = not terminal_state['show_rf_controls']
        rf_strip.set_visibility(terminal_state['show_rf_controls'])

    async def _send_rf_cmd(payload: str):
        ok = await device_manager.write(selected_device.id, payload.encode('utf-8'))
        if ok:
            ui.notify(f"Sent {payload.strip()}", type='positive', timeout=1500)
        else:
            ui.notify("Device not connected", type='warning')

    # ── Dialogs ──────────────────────────────────────────────────────────
    # Held on the state dict rather than closed over, so _rerender_macros() can
    # reach it without a nonlocal and without UnboundLocalError.
    terminal_state['macros_host'] = None

    def _rerender_macros():
        host = terminal_state.get('macros_host')
        if host is None or host.is_deleted:
            return
        host.clear()
        with host:
            _render_macros()

    def _render_macros():
        if not macros:
            ui.label('No macros yet').classes('us-body us-muted')
            return
        with ui.column().classes('w-full gap-1'):
            for i, macro in enumerate(macros):
                with ui.row().classes('us-row w-full items-center gap-3'):
                    with ui.column().classes('gap-0.5 flex-1'):
                        ui.label(macro['name']).classes('us-subhead')
                        ui.label(f"{len(macro['commands'])} commands").classes(
                            'us-micro us-muted')
                    _btn('Run', 'us-btn-secondary', lambda m=macro: run_macro(m))
                    _btn('Delete', 'us-btn-ghost us-btn-danger',
                         lambda k=i: delete_macro(k))

    def show_macros_dialog():
        dialog = ui.dialog()
        with dialog, ui.column().classes('us-dialog w-[420px]'):
            with ui.row().classes('w-full items-center justify-between'):
                ui.label('Macros').classes('us-subhead')
                _btn('New', 'us-btn-primary', lambda: _new_macro_from(dialog))
            terminal_state['macros_host'] = ui.column().classes('w-full gap-2')
            _render_macros()
        dialog.open()

    def _new_macro_from(parent):
        parent.close()
        dlg = ui.dialog()
        with dlg, ui.column().classes('us-dialog w-[420px]'):
            ui.label('New macro').classes('us-subhead')
            name_input = ui.input('Name', value='').classes('w-full')
            cmds_input = ui.textarea(
                'Commands (one per line)', value='AT\\r\\nAT+STATUS').classes('w-full')
            with ui.row().classes('w-full justify-end gap-2'):
                _btn('Cancel', 'us-btn-ghost', dlg.close)
                _btn('Create', 'us-btn-primary',
                     lambda: create_macro(name_input.value, cmds_input.value, dlg))
        dlg.open()

    def show_history_dialog():
        dialog = ui.dialog()
        with dialog, ui.column().classes('us-dialog w-[480px]'):
            ui.label('Command history').classes('us-subhead')
            if not command_history:
                ui.label('No commands sent yet').classes('us-body us-muted')
            else:
                with ui.column().classes('w-full gap-1'):
                    for entry in command_history[:20]:
                        with ui.row().classes('us-row w-full items-center gap-3').on(
                                'click', lambda e, en=entry: replay_command(en)):
                            ui.label(entry['timestamp']).classes('us-mono us-muted')
                            ui.label(entry['cmd']).classes('us-mono flex-1 truncate')
                            ui.html(icon('terminal', 14))
        dialog.open()

    # ── UI ───────────────────────────────────────────────────────────────
    with ui.column().classes('w-full gap-3'):
        with ui.row().classes('us-toolbar w-full items-center gap-3'):
            with ui.column().classes('gap-0.5 flex-1 min-w-0'):
                ui.label(selected_device.name or selected_device.port).classes(
                    'us-subhead truncate')
                ui.label(
                    f"{selected_device.port} · {selected_device.baudrate:,} baud"
                ).classes('us-micro us-mono us-muted')
            ui.label('0 lines').classes('us-mono us-muted').bind_text_from(
                terminal_state, 'lines', lambda v: f"{len(v):,} lines")

        with ui.row().classes('us-toolbar w-full items-center gap-2'):
            cmd_input = ui.input(
                placeholder='Type a command and press Enter…').classes(
                'flex-1 us-input').props('outlined dense')
            _btn('Send', 'us-btn-primary', send_command)
            _btn('Macros', 'us-btn-secondary', show_macros_dialog)
            _btn('History', 'us-btn-secondary', show_history_dialog)
        cmd_input.on('keydown.enter', send_command)

        with ui.row().classes('us-toolbar w-full items-center gap-3'):
            search_input = ui.input(placeholder='Search…').classes(
                'flex-1 us-input').props('outlined dense')
            search_input.bind_value(terminal_state, 'search')
            level_select = ui.select(
                ['all', 'ERROR', 'WARN', 'INFO', 'DEBUG', 'metric', 'json'],
                value='all').classes('w-32 us-input').props('outlined dense')
            level_select.bind_value(terminal_state, 'filter_level')
            _btn('Aa', 'us-btn-ghost', toggle_case)
            _btn('.*', 'us-btn-ghost', toggle_regex)
            hex_btn = _btn('Hex', 'us-btn-ghost', toggle_hex)
            _btn('RF Controls', 'us-btn-ghost', toggle_rf_strip)

        rf_strip = ui.row().classes('us-toolbar w-full items-center gap-2 flex-wrap')
        with rf_strip:
            ui.label('RF Sentinel').classes('us-label us-muted')
            _btn('HOP=1', 'us-btn-secondary', lambda: _send_rf_cmd('HOP=1\n'))
            ch_select = ui.select(list(range(1, 14)), value=6, label='CH').classes('w-24 us-input').props('outlined dense')
            _btn('Set CH', 'us-btn-secondary', lambda: _send_rf_cmd(f'CH={int(ch_select.value or 1)}\n'))
            _btn('SYNTH=1', 'us-btn-secondary', lambda: _send_rf_cmd('SYNTH=1\n'))
            _btn('SYNTH=0', 'us-btn-secondary', lambda: _send_rf_cmd('SYNTH=0\n'))
            _btn('RST', 'us-btn-danger', lambda: _send_rf_cmd('RST\n'))
        rf_strip.set_visibility(terminal_state['show_rf_controls'])

        with ui.row().classes('w-full items-center gap-2'):
            match_label = ui.label('0 lines').classes('us-caption us-muted flex-1')
            _btn('◀', 'us-btn-ghost', lambda: navigate_match(-1))
            _btn('▶', 'us-btn-ghost', lambda: navigate_match(1))
            _btn('Clear', 'us-btn-ghost', clear_search)
            jump_bar = _btn('↓ Following', 'us-btn-ghost us-btn-jump', _jump_to_new)

        log_area = ui.column().classes('us-log w-full gap-0')
        # NiceGUI's js_handler is the supported way to have a JS listener emit a
        # custom event into a Python handler, so the browser reports only the
        # boolean that changed rather than every scroll frame.
        log_area.on('follow-change', _on_follow_change, args=['following'],
                    js_handler="() => {const e=$event.target;"
                               "emit(e.__usFollow);}")

    # First paint, then install the follow hook -- the hook needs the log element
    # to already exist in the DOM.
    _apply_search_filter()
    _update_jump_bar()
    ui.run_javascript(follow_hook_js())

    search_input.on_value_change(lambda: _apply_search_filter())
    level_select.on_value_change(lambda: _apply_search_filter())

    # Captured here in the page body, where a NiceGUI slot is live.
    # ui.notify() resolves the client through NiceGUI's context, and a bare
    # asyncio task has no slot -- reading it as the first statement of the
    # coroutine raised RuntimeError before the first await, killing the stream
    # loop on its first tick and losing every notification it was meant to
    # deliver. The loop is handed the client instead of fetching it.
    _terminal_client = ui.context.client

    async def stream_loop(client=_terminal_client):
        if not selected_device:
            return
        queue: asyncio.Queue = asyncio.Queue()

        async def on_data(dev_id="", sess_id="", line="", parsed=None):
            try:
                if log_area.is_deleted:
                    return
            except NameError:
                pass
            await queue.put(line if parsed is None else (line, parsed))

        tap_token = _add_serial_listener(on_data, device_id=selected_device.id)
        client.on_disconnect(lambda: _remove_serial_listener(tap_token))
        try:
            while not log_area.is_deleted:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                if log_area.is_deleted:
                    break
                data, parsed = item if isinstance(item, tuple) and len(item) == 2 else (item, None)
                raw_bytes = getattr(data, 'raw_bytes', None)
                raw_hex = (
                    raw_bytes.hex(' ').upper()
                    if raw_bytes
                    else str(data).encode('utf-8', errors='replace').hex(' ').upper()
                )
                summary = _format_parsed_summary(parsed, data)
                ts_now = datetime.utcnow().strftime('%H:%M:%S')
                if not terminal_state['lines'] or terminal_state['lines'][-1][1] != summary:
                    terminal_state['lines'].append((
                        ts_now, summary, _classify(summary), raw_hex))
                    del terminal_state['lines'][:-5000]
                _apply_search_filter()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("terminal stream loop for %s failed",
                             selected_device.id)
            _notify(client, "Stream stopped unexpectedly", type='negative')
        finally:
            _remove_serial_listener(tap_token)

    asyncio.create_task(stream_loop())

def _sparkline(values, unit):
    """A 20-sample block sparkline. Colour is the series' unit group, so a
    glance distinguishes temperature from signal strength.

    Module scope rather than nested in charts_page: Charts, Performance and
    MQTT all render these, and a per-screen copy is how a formatting idiom
    drifts apart.
    """
    vals = values[-20:]
    if len(vals) < 2:
        return ''
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1.0
    ramp = ' ▁▂▃▄▅▆▇█'
    return ''.join(
        ramp[min(int(((v - lo) / rng) * 8), 8)] for v in vals)


def _trend(values):
    """Direction of travel, as a word plus a glyph -- never colour alone.

    Module scope; see _sparkline.
    """
    if len(values) < 2:
        return None
    delta = values[-1] - values[-2]
    if abs(delta) < 1e-9:
        return ('flat', '→', 'steady')
    rel = abs(delta) / (abs(values[-2]) or 1.0)
    if rel < 0.01:
        return ('flat', '→', 'steady')
    return ('up', '↑', 'rising') if delta > 0 else ('down', '↓', 'falling')


def charts_page():
    """Charts: the Monitor surface.

    v1 built a "dashboard builder": you hand-pick widgets, each bound to one
    metric, and every one of them is a card. That is the wrong shape for this
    screen, and the reasoning is physical rather than stylistic:

      * A chart puts comparable series on one Y axis. v1 let you pin any set of
        metrics to one card, so degrees Celsius were drawn against dBm and the
        resulting curve was meaningless. The backend already records a unit per
        metric; v1 threw it away. v2 groups series by unit and never mixes them.
      * The units were not even available. The KEY:VALUE parser -- the common
        form -- left unit=None for bare lines like "TEMP:23.4", so there was
        nothing to group by. Fixed in telemetry_engine._parse, with tests.
      * A dashboard you have to assemble by hand starts empty and stays empty.
        Metrics a device is already reporting are the obvious first view, so v2
        opens on them and lets you add, pin and hide from there.

    Widgets still exist -- pinned series, gauges, alert summary -- but they sit
    on top of the live view instead of being the only way in.
    """
    global selected_device

    selected_device = _resolve_selected_device()
    if not selected_device:
        needs_device(
            'No device selected',
            'Charts plot the metrics a device reports. Start one on the '
            'Devices screen, then come back here.')
        return

    # Dashboard state
    dashboard_state = {
        'widgets': [],   # pinned series the user explicitly added
        'edit_mode': False,
        'next_id': 1,
        'pinned': set(),  # metric names the user chose to pin
        'hidden': set(),  # metric names the user folded away
    }

    _bind_charts_page, _late_charts_page = _late_bindings()

    # ── Metric discovery ─────────────────────────────────────────────────
    # One source of truth, so the axis groups, the legend and the pin state can
    # never disagree about which metrics exist or what unit they carry.
    def metrics_by_unit():
        """-> {unit: [(name, [values...], latest), ...]}, ordered for reading."""
        raw = telemetry_engine.get_all_metrics(selected_device.id) or {}
        groups: dict = {}
        for name, history in raw.items():
            if not history:
                continue
            unit = history[-1].unit or '—'   # em dash: "no unit", not a guess
            values = [m.value for m in history[-60:]]
            groups.setdefault(unit, []).append((name, values, history[-1].value))
        for unit in groups:
            groups[unit].sort(key=lambda t: t[0])
        # No-unit series last: they are the ones you have to read a legend for.
        return dict(sorted(groups.items(),
                           key=lambda kv: (kv[0] == '—', kv[0])))

    def available_metrics():
        return metrics_by_unit()

    def toggle_edit():
        dashboard_state['edit_mode'] = not dashboard_state['edit_mode']
        refresh_dashboard()

    def _toggle_pin(name, pinned):
        if pinned:
            dashboard_state['pinned'].discard(name)
        else:
            dashboard_state['pinned'].add(name)
        refresh_dashboard()

    def _hide_series(name):
        dashboard_state['hidden'].add(name)
        refresh_dashboard()

    def _unhide_all():
        dashboard_state['hidden'].clear()
        refresh_dashboard()

    # ── Rendering helpers ────────────────────────────────────────────────
    def _fmt(v, unit=None, name=None):
        """Format a value without lying about precision."""
        if v is None:
            return '—'
        if unit in ('count', 'class') or name == 'predicted_class':
            return f'{int(round(v)):,}'
        av = abs(v)
        if av >= 1000:
            return f'{v:,.0f}'
        if av >= 100:
            return f'{v:.1f}'
        if av >= 1:
            return f'{v:.2f}'
        return f'{v:.3f}'

    def _status_badge_info():
        token, label = _device_state(selected_device)
        return token, label.lower()

    # ── UI ───────────────────────────────────────────────────────────────
    with ui.column().classes('w-full gap-4'):
        with ui.row().classes('w-full items-center justify-between'):
            with ui.column().classes('gap-1'):
                ui.label('Telemetry').classes('us-title')
                with ui.row().classes('items-center gap-2'):
                    ui.label(selected_device.name or selected_device.port).classes(
                        'us-mono us-muted')
                    ui.label('·').classes('us-muted')
                    _init_tok, _init_lbl = _status_badge_info()
                    status_badge = ui.label(_init_lbl).classes('us-micro').style(
                        f'color: {STATUS[_init_tok]}')
            with ui.row().classes('items-center gap-2'):
                _btn('Edit', 'us-btn-ghost', toggle_edit)
                _btn('Add series', 'us-btn-primary',
                     _late_charts_page('show_add_widget_dialog'))

        # Live metric discovery: everything the device is reporting, grouped so
        # each group shares one axis and therefore one unit.
        dashboard_container = ui.column().classes('w-full gap-5')

    def refresh_dashboard():
        if dashboard_container.is_deleted:
            return
        tok, lbl = _status_badge_info()
        status_badge.set_text(lbl)
        status_badge.style(f'color: {STATUS[tok]}')

        dashboard_container.clear()
        groups = available_metrics()
        widgets = dashboard_state['widgets']
        # Re-enter explicitly: clear() leaves the ambient context pointing at a
        # deleted slot, and rebuilding without this raises at runtime.
        with dashboard_container:
            if not groups:
                _charts_empty(available_metrics)
                return

            latest_by_name = {name: last
                              for series in groups.values()
                              for name, _v, last in series}

            # ── RF Sentinel Live Cockpit banner ──────────────────────────
            rf_keys = {'predicted_class', 'confidence', 'inference_us', 'dma_drops',
                       'noise_floor_dbm', 'adc_rms', 'rssi_mean_dbm'}
            if any(k in latest_by_name for k in rf_keys):
                cls_val = int(round(latest_by_name.get('predicted_class', 0)))
                cls_map = {
                    0: ('NORMAL', 'live'),
                    1: ('CONGESTION', 'warn'),
                    2: ('DEAUTH_JAMMING', 'error'),
                }
                cls_label, cls_tok = cls_map.get(cls_val, (f'CLASS_{cls_val}', 'info'))
                conf_val = latest_by_name.get('confidence')
                conf_str = (
                    f'{(conf_val * 100 if conf_val <= 1.0 else conf_val):.1f}%'
                    if conf_val is not None else '—'
                )
                nf_val = latest_by_name.get('noise_floor_dbm', latest_by_name.get('rssi_mean_dbm'))
                adc_val = latest_by_name.get('adc_rms')
                inf_val = latest_by_name.get('inference_us')
                dma_val = latest_by_name.get('dma_drops')

                with ui.row().classes('us-card w-full items-center gap-4 flex-wrap !p-4'):
                    with ui.column().classes('gap-1'):
                        ui.label('RF SENTINEL').classes('us-label us-muted')
                        ui.label(cls_label).classes('us-subhead us-mono px-2.5 py-0.5 rounded').style(
                            f'color: {STATUS[cls_tok]}; border: 1px solid {STATUS[cls_tok]}')
                    for lbl_k, val_s in [
                        ('confidence', conf_str),
                        ('noise_floor_dbm', f'{nf_val:.1f} dBm' if nf_val is not None else '—'),
                        ('adc_rms', f'{adc_val:.2f}' if adc_val is not None else '—'),
                        ('inference_us', f'{int(round(inf_val)):,} µs' if inf_val is not None else '—'),
                        ('dma_drops', f'{int(round(dma_val)):,}' if dma_val is not None else '—'),
                    ]:
                        with ui.column().classes('us-metric-pill !py-2'):
                            ui.label(lbl_k).classes('us-micro us-muted')
                            ui.label(val_s).classes('us-mono')

            # At-a-glance header
            visible_groups = {
                u: [(n, v, l) for n, v, l in s if n not in dashboard_state['hidden']]
                for u, s in groups.items()
            }
            visible_groups = {u: s for u, s in visible_groups.items() if s}
            total_series = sum(len(s) for s in visible_groups.values())
            moving = []
            for unit, series in visible_groups.items():
                for name, vals, _last in series:
                    tr = _trend(vals)
                    if tr and tr[0] != 'flat':
                        moving.append((name, unit, tr))
            with ui.row().classes('w-full gap-2 flex-wrap items-center'):
                with ui.column().classes('us-metric-pill !py-2'):
                    ui.label('metrics').classes('us-micro us-muted')
                    ui.label(f'{total_series}').classes('us-mono')
                with ui.column().classes('us-metric-pill !py-2'):
                    ui.label('axes (by unit)').classes('us-micro us-muted')
                    ui.label(f'{len(visible_groups)}').classes('us-mono')
                if dashboard_state['hidden']:
                    _btn(f"Show {len(dashboard_state['hidden'])} hidden",
                         'us-btn-ghost', _unhide_all)
                if moving:
                    with ui.column().classes('us-metric-pill !py-2 flex-1 min-w-0'):
                        ui.label('in motion').classes('us-micro us-muted')
                        with ui.row().classes('items-baseline gap-3 flex-wrap'):
                            for name, unit, tr in moving[:6]:
                                with ui.row().classes('items-baseline gap-1'):
                                    ui.label(tr[1]).classes('us-trend').style(
                                        f'color: {STATUS["live" if tr[0] == "up" else "info"]}')
                                    ui.label(f'{name}').classes('us-micro us-muted truncate')
                                    ui.label(_fmt(latest_by_name[name], unit=unit, name=name)).classes(
                                        'us-micro us-mono')
                                    if unit != '—':
                                        ui.label(unit).classes('us-micro us-muted')
                else:
                    with ui.column().classes('us-metric-pill !py-2'):
                        ui.label('in motion').classes('us-micro us-muted')
                        ui.label('all steady').classes('us-mono us-muted')

            # One block per unit. This is the fix: a Y axis only ever holds
            # series measured the same way.
            for unit, series in visible_groups.items():
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('items-center gap-2'):
                        ui.label(unit).classes('us-unit')
                        ui.label(
                            'no unit reported — scale is relative only'
                            if unit == '—'
                            else f"{len(series)} series"
                        ).classes('us-micro us-muted')
                    with ui.column().classes('w-full gap-2'):
                        for name, vals, last in series:
                            pinned = name in dashboard_state['pinned']
                            _series_row(name, vals, last, unit, pinned)

            if widgets:
                ui.label('PINNED').classes('us-label us-muted mt-2')
                with ui.row().classes('w-full gap-3 flex-wrap'):
                    for widget in widgets:
                        _render_widget(widget)

    def _series_row(name, vals, last, unit, pinned):
        """One metric: name, value, sparkline, and the actions to pin/hide."""
        with ui.row().classes('us-row w-full items-center gap-4'):
            with ui.column().classes('gap-0.5 flex-1 min-w-0'):
                with ui.row().classes('items-center gap-2'):
                    ui.label(name).classes('us-subhead truncate')
                    if pinned:
                        ui.label('pinned').classes('us-micro').style(
                            f'color: {ACCENT["text"]}')
                with ui.row().classes('items-baseline gap-2'):
                    ui.label(_fmt(last, unit=unit, name=name)).classes('us-mono')
                    if unit != '—':
                        ui.label(unit).classes('us-micro us-muted')
            spark = _sparkline(vals, unit)
            if spark:
                ui.label(spark).classes('us-spark')
            tr = _trend(vals)
            if tr:
                ui.label(tr[1]).classes('us-trend').style(
                    f'color: {STATUS["live" if tr[0] == "up" else "info" if tr[0] == "down" else "idle"]}')
            if dashboard_state['edit_mode']:
                _btn('Unpin' if pinned else 'Pin',
                     'us-btn-ghost',
                     lambda n=name, p=pinned: _toggle_pin(n, p))
                _btn('Hide',
                     'us-btn-ghost',
                     lambda n=name: _hide_series(n))

    def _charts_empty(_getter):
        """A screen that waits on data says what it is waiting for."""
        with ui.column().classes('us-empty w-full'):
            with ui.column().classes('gap-2'):
                ui.label('Waiting for telemetry').classes('us-display')
                ui.label(
                    f'{selected_device.name or "This device"} is connected but '
                    'has not reported a metric yet. Charts appear here as '
                    'soon as the stream carries something plottable.'
                ).classes('us-body')
            ui.label(
                'A metric is recognised from a line like  TEMP:23.4  or  '
                '{"temp": 23.4}, and grouped by unit so the axis always '
                'matches the data.').classes('us-micro us-muted')

    # ── Pinned widgets (v1's dashboard builder, kept as a layer on top) ──
    def _show_add_widget_dialog_impl():
        groups = available_metrics()
        if not groups:
            ui.notify('No metrics reported yet', type='warning')
            return
        dialog = ui.dialog()
        with dialog, ui.column().classes('us-dialog w-[440px]'):
            ui.label('Pin a series').classes('us-subhead')
            ui.label(
                'Pinned series keep a fixed history of their own, independent '
                'of the live view.').classes('us-micro us-muted')
            options = {name: f'{name} ({unit})'
                       for unit, series in groups.items()
                       for name, _v, _l in series}
            metric_select = ui.select(
                options, value=next(iter(options), None),
                label='Metric').classes('w-full')
            type_select = ui.select(
                ['Metric Card', 'Line Chart', 'Gauge'], value='Metric Card'
            ).classes('w-full')
            with ui.row().classes('w-full justify-end gap-2'):
                _btn('Cancel', 'us-btn-ghost', dialog.close)
                _btn('Pin', 'us-btn-primary', lambda: add_widget(
                    type_select.value, metric_select.value, dialog))
        dialog.open()

    def add_widget(widget_type, metric, dialog):
        if not metric:
            return
        widget = {
            'id': dashboard_state['next_id'],
            'type': widget_type, 'title': metric, 'metric': metric,
            'size': 'Medium', 'history': [],
        }
        dashboard_state['next_id'] += 1
        dashboard_state['widgets'].append(widget)
        dialog.close()
        ui.notify(f'Pinned {metric}', type='positive')
        refresh_dashboard()

    def remove_widget(widget_id):
        dashboard_state['widgets'] = [
            w for w in dashboard_state['widgets'] if w['id'] != widget_id]
        refresh_dashboard()

    def _render_widget(widget):
        """A pinned series. v1's widget, restyled and -- crucially -- with the
        unit attached to the value rather than dropped."""
        history = widget.get('history', [])
        unit = _unit_for(widget['metric'])
        with ui.column().classes('us-card w-[220px] gap-2'):
            with ui.row().classes('w-full items-center justify-between'):
                ui.label(widget['title']).classes('us-subhead truncate')
                if dashboard_state['edit_mode']:
                    _btn('✕', 'us-btn-ghost us-btn-danger',
                         lambda w=widget: remove_widget(w['id']))

            if widget['type'] == 'Metric Card':
                ui.label(_fmt(history[-1] if history else None)).classes(
                    'us-metric us-mono')
                if unit and unit != '—':
                    ui.label(unit).classes('us-micro us-muted')
            elif widget['type'] == 'Line Chart':
                spark = _sparkline(history, unit)
                ui.label(spark or '…').classes('us-spark')
                if history:
                    ui.label(
                        f'{_fmt(min(history[-20:]))}–{_fmt(max(history[-20:]))}'
                    ).classes('us-micro us-mono us-muted')
                else:
                    ui.label('collecting').classes('us-micro us-muted')
            elif widget['type'] == 'Gauge':
                val = history[-1] if history else None
                ui.label(_fmt(val)).classes('us-metric us-mono')
                # v1 assumed every metric was 0-100, which is only true of
                # humidity. Without a known range, show share-of-span honestly.
                if history:
                    lo, hi = min(history[-20:]), max(history[-20:])
                    rng = (hi - lo) or 1.0
                    filled = int(((val - lo) / rng) * 20)
                    ui.label('█' * max(0, min(20, filled))
                             + '░' * max(0, 20 - filled)).classes('us-micro us-mono')
            ui.label(widget['metric']).classes('us-micro us-muted truncate')

    def _unit_for(metric_name):
        groups = available_metrics()
        for unit, series in groups.items():
            for name, _v, _l in series:
                if name == metric_name:
                    return unit
        return '—'

    # ── Background update ────────────────────────────────────────────────
    # Captured here, in the page body, where a NiceGUI slot is live. The
    # refresh loop runs detached and has no slot, so it cannot read this itself.
    _charts_client = ui.context.client

    async def dashboard_refresh_loop(client):
        # `client` is captured in the page body, not in here. The loop is
        # detached -- asyncio.create_task() schedules it without the page-build
        # slot -- and ui.context.client needs that slot, so reading it as the
        # first statement of this coroutine raised RuntimeError before the
        # first await. The refresh loop therefore died on its first tick and
        # the chart silently froze: exactly the "frozen chart that looks live"
        # the notify call was meant to warn about.
        while True:
            await asyncio.sleep(2)
            if dashboard_container.is_deleted:
                return
            try:
                latest = telemetry_engine.get_latest_values(selected_device.id)
                for widget in dashboard_state['widgets']:
                    if widget['metric'] in latest:
                        widget['history'].append(latest[widget['metric']])
                        del widget['history'][:-100]
                refresh_dashboard()
            except Exception:
                # A dead refresh loop leaves a frozen chart that looks live,
                # which is worse than an error the user can see.
                logger.exception('charts refresh loop failed')
                _notify(client, 'Chart refresh failed', type='negative')
                return

    _bind_charts_page('show_add_widget_dialog', _show_add_widget_dialog_impl)

    asyncio.create_task(dashboard_refresh_loop(_charts_client))
    refresh_dashboard()

def alerts_page():
    """Alerts: configure and triage.

    v1's structure was wrong in a way that made the screen unusable rather than
    merely ugly:

      * refresh_alerts() built its whole tree into the ambient context and never
        cleared it. Every acknowledgement therefore appended a second copy of
        the entire screen -- stats, rules and history -- below the first. Acking
        three alerts gave you three screens.
      * AlertRule has `enabled` and `trigger_count`, and v1 surfaced neither.
        The single most common triage action, silencing a rule that is firing
        constantly, had no control at all; the only verb offered was Delete,
        which is destructive and irreversible.
      * An unacknowledged alert and an acknowledged one looked almost the same
        (opacity 50%), so the queue you are meant to work through had no
        visible front edge.

    v2 separates the two jobs: rules are configured on the left, the alert queue
    is worked on the right, and the queue leads with what is unacknowledged.
    """
    global selected_device

    _bind_alerts_page, _late_alerts_page = _late_bindings()

    # Filter state. Triage means narrowing; the queue has to be filterable or
    # 200 acknowledged alerts bury the 2 that matter.
    view = {'severity': 'all', 'show_acked': False}

    def rules():
        return get_alert_rules()

    def events():
        """Alert history, newest first, filtered for the current view."""
        all_events = sorted(
            get_alert_events(),
            key=lambda a: a.get('timestamp', ''),
            reverse=True)
        out = []
        for a in all_events:
            if view['severity'] != 'all' and \
                    a.get('severity') != view['severity']:
                continue
            if not view['show_acked'] and a.get('acknowledged'):
                continue
            out.append(a)
        return out

    # ── UI ───────────────────────────────────────────────────────────────
    alerts_container = ui.column().classes('w-full gap-4')

    def refresh_alerts():
        # MUST re-enter the container: after clear() the ambient context still
        # points at the deleted slot.
        alerts_container.clear()
        with alerts_container:
            _alerts_summary()
            _alerts_rules()
            _alerts_queue()

    def _alerts_summary():
        all_events = get_alert_events()
        unack = [a for a in all_events if not a.get('acknowledged')]
        by_sev = {}
        for a in all_events:
            by_sev[a.get('severity', 'warning')] = \
                by_sev.get(a.get('severity', 'warning'), 0) + 1
        active = [r for r in rules() if getattr(r, 'enabled', True)]

        with ui.row().classes('w-full gap-2 flex-wrap items-center'):
            _stat('unacknowledged', str(len(unack)),
                  'error' if unack else 'idle')
            _stat('critical', str(by_sev.get('critical', 0)),
                  'error' if by_sev.get('critical') else 'idle')
            _stat('warning', str(by_sev.get('warning', 0)),
                  'warn' if by_sev.get('warning') else 'idle')
            _stat('rules active', f'{len(active)}/{len(rules())}', None)
            _stat('total alerts', str(len(all_events)), None)

    def _stat(label, value, token):
        with ui.column().classes('us-metric-pill !py-2'):
            ui.label(label).classes('us-micro us-muted')
            ui.label(value).classes('us-mono').style(
                f'color: {STATUS[token]}' if token else '')

    def _alerts_rules():
        with ui.column().classes('w-full gap-2'):
            with ui.row().classes('w-full items-center justify-between'):
                ui.label('Rules').classes('us-label us-muted')
                _btn('New rule', 'us-btn-primary',
                     _late_alerts_page('show_add_rule_dialog'))

            all_rules = rules()
            if not all_rules:
                with ui.column().classes('us-empty w-full'):
                    with ui.column().classes('gap-2'):
                        ui.label('No rules yet').classes('us-subhead')
                        ui.label(
                            'A rule watches one metric and raises an alert when '
                            'it crosses a threshold. Without one, nothing is '
                            'evaluated against the stream.'
                        ).classes('us-body')
                    _suggest_rules()
                return

            with ui.column().classes('w-full gap-2'):
                for rule in all_rules:
                    _rule_row(rule)

    def _suggest_rules():
        """Offer rules for metrics that actually exist, rather than an empty form.

        The form asks for a metric name by free text, so a typo creates a rule
        that can never fire and the user has no way to tell.
        """
        names = []
        if selected_device is not None:
            try:
                names = sorted(
                    telemetry_engine.get_all_metrics(selected_device.id) or {})
            except Exception:
                names = []
        if names:
            ui.label(
                f'Available on {selected_device.name or "this device"}: '
                + ', '.join(names[:6])).classes('us-micro us-muted')

    def _rule_row(rule):
        token = severity_token(rule.severity)
        enabled = getattr(rule, 'enabled', True)
        with ui.column().classes(
                f'us-row w-full items-center gap-4 '
                f'{"us-row-dim" if not enabled else ""}'):
            ui.html(f'<span class="us-dot us-dot-{token}">')
            with ui.column().classes('gap-0.5 flex-1 min-w-0'):
                with ui.row().classes('items-center gap-2'):
                    ui.label(rule.name).classes('us-subhead truncate')
                    if not enabled:
                        ui.label('silenced').classes('us-micro us-muted')
                with ui.row().classes('items-baseline gap-2 flex-wrap'):
                    ui.label(
                        f"{rule.metric_name} {rule.condition} {rule.threshold}"
                    ).classes('us-mono us-micro us-muted')
                    ui.label(f'· {rule.severity}').classes('us-micro us-muted')
                    # cooldown 0 means "no cooldown", not "every zero seconds";
                    # printing it as-is was both wrong and confusing.
                    if rule.cooldown:
                        ui.label(f'· every {rule.cooldown}s').classes(
                            'us-micro us-muted')
                    else:
                        ui.label('· no cooldown').classes('us-micro us-muted')
                    triggered = getattr(rule, 'trigger_count', 0)
                    if triggered:
                        # A rule that has fired a lot is the one worth looking at.
                        ui.label(f'· fired {triggered}×').classes(
                            'us-micro').style(f'color: {STATUS[token]}')
            with ui.row().classes('items-center gap-2'):
                _btn('Silence' if enabled else 'Unsilence', 'us-btn-ghost',
                     lambda r=rule, e=enabled: _toggle_rule(r, e))
                _btn('Delete', 'us-btn-ghost us-btn-danger',
                     lambda r=rule: _delete_rule(r))

    def _toggle_rule(rule, enabled):
        rule.enabled = not enabled
        ui.notify(
            f"{rule.name}: {'silenced' if not enabled else 'active'}",
            type='info')
        refresh_alerts()

    async def _delete_rule(rule):
        alert_engine.remove_rule(rule.id)
        ui.notify(f"Deleted rule '{rule.name}'", type='info')
        refresh_alerts()

    def _alerts_queue():
        with ui.column().classes('w-full gap-2'):
            with ui.row().classes('w-full items-center justify-between gap-3'):
                ui.label('Queue').classes('us-label us-muted')
                with ui.row().classes('items-center gap-2'):
                    sev = ui.select(
                        ['all', 'critical', 'warning', 'info'], value='all'
                    ).classes('w-28 us-input').props('outlined dense')
                    sev.bind_value(view, 'severity')
                    sev.on_value_change(lambda: refresh_alerts())
                    _btn('Show acked', 'us-btn-ghost',
                         _late_alerts_page('toggle_acked'))
                    unacked = [a for a in get_alert_events()
                               if not a.get('acknowledged')]
                    if unacked:
                        _btn('Ack all', 'us-btn-secondary',
                             _late_alerts_page('ack_all'))

            shown = events()
            if not shown:
                if view['show_acked']:
                    ui.label('Nothing matches this filter.').classes(
                        'us-body us-muted')
                else:
                    with ui.column().classes('us-empty w-full'):
                        with ui.column().classes('gap-2'):
                            ui.label('Queue is clear').classes('us-subhead')
                            ui.label(
                                'No unacknowledged alerts. New ones appear here '
                                'as the stream crosses a rule threshold.'
                            ).classes('us-body')
                        _btn('Show acknowledged', 'us-btn-ghost',
                             _late_alerts_page('toggle_acked'))
                return

            with ui.column().classes('w-full gap-1'):
                for a in shown[:100]:
                    _alert_row(a)
            if len(shown) > 100:
                ui.label(
                    f'{len(shown) - 100:,} older alerts not shown — narrow the '
                    f'filter').classes('us-micro us-muted')

    def _toggle_acked_impl():
        view['show_acked'] = not view['show_acked']
        refresh_alerts()

    def _alert_row(alert):
        token = severity_token(alert.get('severity'))
        acked = alert.get('acknowledged', False)
        ts = (alert.get('timestamp') or '')[:19].replace('T', ' ')
        with ui.row().classes(
                f'us-row w-full items-center gap-3 '
                f'{"us-row-acked" if acked else ""}'):
            ui.html(f'<span class="us-dot us-dot-{token}">')
            with ui.column().classes('gap-0.5 flex-1 min-w-0'):
                with ui.row().classes('items-baseline gap-2 flex-wrap'):
                    ui.label(alert.get('metric_name') or '—').classes(
                        'us-mono us-micro us-muted')
                    ui.label(ts).classes('us-mono us-micro us-muted')
                ui.label(alert.get('message', '')).classes(
                    f'us-body truncate {"line-through" if acked else ""}')
            if acked:
                ui.label('✓ acknowledged').classes('us-micro us-muted')
            else:
                _btn('Ack', 'us-btn-secondary',
                     lambda a=alert: _ack_one(a))

    async def _ack_one(alert):
        alert_engine.acknowledge_alert(alert.get('id', ''))
        refresh_alerts()

    async def _ack_all_impl():
        # Acknowledge the same set the queue is showing, not the entire history:
        # "Ack all" under an active filter must mean "all of these".
        for alert in events():
            alert_engine.acknowledge_alert(alert.get('id', ''))
        ui.notify('Acknowledged', type='info')
        refresh_alerts()

    # ── New rule dialog ──────────────────────────────────────────────────
    def _show_add_rule_dialog_impl():
        active_metrics: list[str] = []
        seen_m: set[str] = set()
        for dev in device_manager.get_all_devices():
            for m_name in (telemetry_engine.get_all_metrics(dev.id) or {}):
                if m_name not in seen_m:
                    seen_m.add(m_name)
                    active_metrics.append(m_name)
        if selected_device is not None:
            for m_name in (telemetry_engine.get_all_metrics(selected_device.id) or {}):
                if m_name not in seen_m:
                    seen_m.add(m_name)
                    active_metrics.append(m_name)

        dialog = ui.dialog()
        with dialog, ui.column().classes('us-dialog w-[460px]'):
            ui.label('New alert rule').classes('us-subhead')
            name_input = ui.input('Name', value='').classes('w-full')
            metric_input = ui.input(
                'Metric', value=active_metrics[0] if active_metrics else 'TEMP'
            ).classes('w-full')
            if active_metrics:
                metric_suggest = ui.select(
                    sorted(active_metrics),
                    value=active_metrics[0],
                    label='Active metrics (click to fill)',
                ).classes('w-full').props('dense outlined')
                metric_suggest.on_value_change(
                    lambda e: setattr(metric_input, 'value', e.value or metric_input.value))
            condition = ui.select(['>', '<', '>=', '<=', '=='], value='>').classes(
                'w-full')
            threshold = ui.input('Threshold', value='80').classes('w-full')
            severity = ui.select(
                ['warning', 'critical', 'info'], value='warning').classes('w-full')
            # Key, not the mapped value: a dict-based select validates the
            # option key. See the same correction on the replay speed picker.
            cooldown = ui.select(
                {'10s': 10, '30s': 30, '60s': 60, '300s': 300, '900s': 900},
                value='60s', label='Cooldown').classes('w-full')
            with ui.row().classes('w-full justify-end gap-2'):
                _btn('Cancel', 'us-btn-ghost', dialog.close)
                _btn('Create', 'us-btn-primary', lambda: _create_rule(
                    name_input.value, metric_input.value, condition.value,
                    threshold.value, severity.value, cooldown.value, dialog))
        dialog.open()

    def _create_rule(name, metric, condition, threshold, severity, cooldown,
                     dialog):
        metric = (metric or '').strip().upper()
        if not metric:
            ui.notify('A rule needs a metric name', type='warning')
            return
        try:
            value = float(threshold)
        except (TypeError, ValueError):
            ui.notify('Threshold must be a number', type='warning')
            return
        rule = AlertRule(
            id=str(uuid.uuid4()),
            name=(name or '').strip() or f'{metric} {condition} {value:g}',
            metric_name=metric,
            condition=condition,
            threshold=value,
            cooldown=(
                _COOLDOWN_SECONDS.get(cooldown, 60)
                if isinstance(cooldown, str) else int(cooldown or 60)),
            severity=severity,
        )
        alert_engine.add_rule(rule)
        dialog.close()
        ui.notify(f"Rule '{rule.name}' created", type='positive')
        refresh_alerts()

    # ── New-alert polling ────────────────────────────────────────────────
    # Notify only. The queue itself re-renders on interaction; polling it every
    # 2s would fight the user mid-acknowledgement and rebuild the page under
    # their cursor.
    # Detached task: no slot, so ui.notify() would raise and the RuntimeError
    # would be swallowed. Every alert would fire silently, which is the one
    # outcome this screen cannot have. Captured here in the page body, where a
    # slot exists -- the loop itself cannot read it, having been detached from
    # the build.
    _alerts_client = ui.context.client

    async def check_new_alerts(client):
        last = len(get_alert_events())
        while True:
            await asyncio.sleep(2)
            try:
                current = get_alert_events()
            except Exception:
                logger.exception('alert poll failed')
                continue
            if len(current) > last:
                for a in current[last:]:
                    if not a.get('acknowledged'):
                        token = severity_token(a.get('severity'))
                        _notify(client, a.get('message') or 'Alert', type=(
                            'negative' if token == 'error'
                            else 'warning' if token == 'warn' else 'info'),
                            timeout=6000)
            last = len(current)

    _bind_alerts_page('show_add_rule_dialog', _show_add_rule_dialog_impl)
    _bind_alerts_page('toggle_acked', _toggle_acked_impl)
    _bind_alerts_page('ack_all', _ack_all_impl)

    asyncio.create_task(check_new_alerts(_alerts_client))
    refresh_alerts()

def sessions_page():
    """Session list: what was captured, and where you can get to it.

    v1's list was three stacked cards that each re-declared the same inline
    style, a bare '⟳' glyph for the empty state, and a row whose entire card
    was clickable with no visible affordance. It also never showed the event
    count or the device, so two captures from the same board minutes apart were
    indistinguishable.

    v2 treats a session as a record worth choosing between: name, device,
    duration, packet/metric/event counts, and a live marker on anything still
    recording.
    """
    global selected_session, current_tab

    sessions_host = ui.column().classes('w-full gap-4')

    def open_session(session):
        global selected_session, current_tab
        selected_session = session
        current_tab = 'session-detail'
        rebuild()

    def body():
        sessions = get_sessions()
        # Newest first. v1 used reversed(list_sessions()), whose order is
        # dict-insertion order, so the newest capture was wherever it happened
        # to be created relative to the others.
        sessions.sort(key=lambda s: s.get('started_at') or '', reverse=True)

        recording = [s for s in sessions if s.get('status') == 'recording']
        packets = sum(s.get('packet_count', 0) for s in sessions)
        metrics = sum(s.get('metric_count', 0) for s in sessions)

        with ui.row().classes('w-full gap-2 flex-wrap items-center'):
            _sessions_stat('sessions', str(len(sessions)), None)
            _sessions_stat('recording', str(len(recording)),
                           'live' if recording else None)
            _sessions_stat('packets', f'{packets:,}', None)
            _sessions_stat('metrics', f'{metrics:,}', None)

        if not sessions:
            with ui.column().classes('us-empty w-full'):
                with ui.column().classes('gap-2'):
                    ui.label('No sessions recorded').classes('us-subhead')
                    ui.label(
                        'A session is a capture you can come back to: reopen the '
                        'stream, replay it, and export it. Start one from the '
                        'Devices screen.'
                    ).classes('us-body')
                _btn('Go to Devices', 'us-btn-primary',
                     _goto_devices)
            return

        with ui.column().classes('w-full gap-1'):
            for s in sessions:
                _session_row(s)

    def _sessions_stat(label, value, token):
        with ui.column().classes('us-metric-pill !py-2'):
            ui.label(label).classes('us-micro us-muted')
            ui.label(value).classes('us-mono').style(
                f'color: {STATUS[token]}' if token else '')

    def _session_row(session):
        live = session.get('status') == 'recording'
        with ui.row().classes(
                'us-row w-full items-center gap-4 us-row-clickable').on(
            'click', lambda s=session: open_session(s)):
            ui.html(f'<span class="us-dot us-dot-{"live" if live else "idle"}">')
            with ui.column().classes('gap-0.5 flex-1 min-w-0'):
                with ui.row().classes('items-center gap-2'):
                    ui.label(session.get('name') or 'Unnamed').classes(
                        'us-subhead truncate')
                    if live:
                        ui.label('RECORDING').classes('us-micro').style(
                            f'color: {STATUS["live"]}')
                meta = [f"{session.get('packet_count', 0):,} pkts",
                        f"{session.get('metric_count', 0):,} metrics"]
                events = session.get('event_count', 0)
                if events:
                    meta.append(f'{events:,} events')
                device = session.get('device_id')
                if device:
                    meta.append(str(device)[:24])
                ui.label(' · '.join(meta)).classes('us-micro us-muted truncate')
            with ui.column().classes('items-end gap-0.5 shrink-0'):
                ui.label(format_duration(
                    session.get('started_at', ''), session.get('ended_at'))
                ).classes('us-mono us-micro us-muted')
                ui.label((session.get('started_at') or '')[:19].replace(
                    'T', ' ')).classes('us-micro us-muted')
            ui.html(icon('chevron', 16, 'us-muted'))

    def refresh_sessions():
        sessions_host.clear()
        with sessions_host:
            body()

    refresh_sessions()

def _export_json(packets, metrics_by_name, session=None):
    """Export the session's metrics as JSON.

    Read `id` for the filename: v1 used session['session_id'], which no producer
    writes, so every export was named session_unknown.json.
    """
    sid = ((session or selected_session or {}).get('id') or 'unknown')[:8]
    data = {
        'session': (session or selected_session or {}),
        'metrics': {
            name: history for name, history in metrics_by_name.items()
        },
    }
    raw = json.dumps(data, indent=2, default=str).encode()
    filename = f'session_{sid}.json'
    ui.download.bytes(raw, filename)
    ui.notify(f'Exported {filename}', type='positive')


def _export_csv(metrics_by_name, session=None):
    import io
    output = io.StringIO()
    output.write('timestamp,metric,value,unit\n')
    rows = 0
    for name, history in metrics_by_name.items():
        for m in history:
            output.write(
                f"{m.get('timestamp') or m.get('ts','')},"
                f"{name},{m.get('value')},{m.get('unit') or ''}\n")
            rows += 1
    sid = ((session or selected_session or {}).get('id') or 'unknown')[:8]
    filename = f'session_{sid}.csv'
    ui.download.bytes(output.getvalue().encode(), filename)
    ui.notify(f'Exported {filename} ({rows:,} rows)', type='positive')


def _export_bundle(packets, metrics_by_name, events, session=None):
    """A .uartscope bundle: the shareable capture.

    Unlike the JSON and CSV exports this includes the raw packets, which is the
    only reason the format exists. The zip is assembled by the shared builder
    so the format is defined once; the API route uses the same code.
    """
    blob = build_bundle(session or selected_session or {}, packets,
                        metrics_by_name, events)
    meta = describe_bundle(session or selected_session or {})
    ui.download.bytes(blob, meta['filename'])
    ui.notify(f"Exported {meta['filename']}", type='positive')


def _diff_tab(session, packets, metrics_by_name):
    """Compare a session against a golden baseline.

    The baseline lives in this function's closure, not on disk, so it is
    per-session-page. That is a deliberate scope choice, not an oversight:
    a golden set that outlives the process would need a versioned store, and
    a golden that silently changes meaning between runs is worse than one that
    is visibly session-scoped.
    """
    golden = {'set': False, 'name': '', 'packet_count': 0, 'metrics': {}}
    tolerance = {'pct': 5.0}

    with ui.column().classes('w-full gap-3'):
        ui.label('Diff against golden').classes('us-label us-muted')
        ui.label(
            'Mark a session as the expected result, then check a later capture '
            'against it. Useful in CI, where "the values changed" is the alert.'
        ).classes('us-body')

        status = ui.label('No golden set').classes('us-body us-muted')
        results = ui.column().classes('w-full gap-2')

        def mark_golden():
            if not packets and not metrics_by_name:
                ui.notify('Nothing recorded to mark as golden', type='warning')
                return
            golden['set'] = True
            golden['name'] = session.get('name') or 'Unnamed'
            golden['packet_count'] = len(packets)
            golden['metrics'] = {
                name: history[-1].get('value')
                for name, history in metrics_by_name.items()
                if history and isinstance(history[-1].get('value'), (int, float))
            }
            status.text = f"Golden: {golden['name']} — {len(packets):,} pkts"
            ui.notify('Marked as golden', type='positive')

        with ui.row().classes('w-full items-center gap-3 flex-wrap'):
            _btn('Mark this session as golden', 'us-btn-primary', mark_golden)
            with ui.column().classes('gap-1 w-40'):
                ui.label('Tolerance').classes('us-micro us-muted')
                tol = ui.number('Tolerance (%)', value=5, min=0, max=100) \
                    .classes('w-full us-input').props('outlined dense')
                tol.on_value_change(
                    lambda e: tolerance.update(pct=float(e.value or 0)))

        def run_diff():
            results.clear()
            with results:
                if not golden['set']:
                    # The v1 bug: an empty golden set produced an empty loop,
                    # which left `passed` at its initial True and reported
                    # success. Comparing against nothing is a failure.
                    _diff_row('Golden set', 'a marked session', 'none', '--',
                              False)
                    return

                rows = []
                ok = True

                # Packet count
                expected = golden['packet_count']
                actual = len(packets)
                diff_pct = abs(actual - expected) / max(expected, 1) * 100
                match = diff_pct <= tolerance['pct']
                ok = ok and match
                rows.append(('Packet count', f'{expected:,}', f'{actual:,}',
                             f'{diff_pct:.1f}%', match))

                # Metric latest values
                for name, expected_val in golden['metrics'].items():
                    history = metrics_by_name.get(name) or []
                    actual_val = history[-1].get('value') if history else None
                    if not isinstance(actual_val, (int, float)):
                        rows.append((f'Metric: {name}', f'{expected_val:g}',
                                     'missing', '--', False))
                        ok = False
                        continue
                    if expected_val:
                        pct = abs(actual_val - expected_val) \
                            / abs(expected_val) * 100
                    else:
                        pct = 0.0 if actual_val == 0 else 100.0
                    match = pct <= tolerance['pct']
                    ok = ok and match
                    rows.append((f'Metric: {name}', f'{expected_val:g}',
                                 f'{actual_val:g}', f'{pct:.1f}%', match))

                # Metrics present now but not in the golden set are new
                # behaviour and worth surfacing rather than ignoring.
                for name in metrics_by_name:
                    if name not in golden['metrics']:
                        rows.append((f'Metric: {name}', 'not in golden',
                                     'present', '--', False))
                        ok = False

                for r in rows:
                    _diff_row(*r)

                ui.label('PASS' if ok else 'FAIL').classes(
                    'us-subhead').style(
                    f"color: {STATUS['live'] if ok else STATUS['error']}")

        _btn('Run diff', 'us-btn-secondary', run_diff)


def _diff_row(name, expected, actual, diff, passed):
    token = 'live' if passed else 'error'
    with ui.row().classes('us-row w-full items-center gap-3'):
        ui.html(f'<span class="us-dot us-dot-{token}">')
        with ui.column().classes('flex-1 min-w-0 gap-0.5'):
            ui.label(name).classes('us-subhead truncate')
            ui.label(f'expected {expected}  ·  actual {actual}') \
                .classes('us-micro us-muted')
        ui.label(diff).classes('us-mono us-micro us-muted')
        ui.label('pass' if passed else 'fail').classes('us-micro').style(
            f"color: {STATUS[token]}")


def _loaded_session_data():
    """The real packet/metric history for the selected session.

    load_session() is a coroutine and this runs inside NiceGUI's already-running
    event loop, so it cannot simply be awaited. Two details matter:

      * It runs on a *private thread* with its own loop. Reusing the running
        loop raises "Cannot run the event loop while another loop is running",
        which is exactly what happened when this first tried new_event_loop()
        + run_until_complete on the main thread.
      * get_all_packets() / get_all_metrics() are the synchronous read paths and
        are preferred when available, so the common case does no thread hop at
        all.

    Returns {} rather than raising, so a missing or corrupt file degrades to the
    screen's own empty state instead of a traceback.
    """
    session_id = (selected_session or {}).get('id', '')
    if not session_id:
        return {}

    # Synchronous path first.
    for attr in ('get_session_data', 'get_all_packets'):
        fn = getattr(session_recorder, attr, None)
        if fn is None:
            continue
        try:
            data = fn(session_id)
        except Exception:
            logger.exception('sync session read failed via %s', attr)
            continue
        if data:
            if isinstance(data, dict):
                return data
            return {'packets': list(data)}

    # Async path on a private thread, so it cannot collide with the running loop.
    import concurrent.futures
    try:
        def _run():
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(
                    session_recorder.load_session(session_id)) or {}
            finally:
                loop.close()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_run).result(timeout=10) or {}
    except Exception:
        logger.exception('could not load session %s', session_id)
        return {}


def session_detail_page():
    """Session detail: replay a capture, inspect it, export it.

    v1's detail screen opened on a tab that said "Timeline replay coming soon"
    and another that said "Metrics chart coming soon". Those were the two things
    you came to a session for. The reason they were empty is worth recording:
    SessionRecorder.load_session() existed the whole time and returned the full
    packet and metric history from disk, but nothing in the UI ever called it.
    The data was already there; the screen just never asked for it.

    v2 loads the session and gives you a working replay over the real packets,
    with a scrubber, and the same follow-mode discipline the Terminal uses: if
    the user seeks away from the playhead, stop yanking them back.
    """
    global selected_session

    if not selected_session:
        needs_device(
            'No session selected',
            'Pick a capture from the Sessions list to replay it and export it.')
        return

    session = selected_session
    session_id = session.get('id', '')

    data = _loaded_session_data()

    packets = list(data.get('packets') or [])
    metrics_by_name = {}
    for m in data.get('metrics') or []:
        metrics_by_name.setdefault(m.get('name'), []).append(m)
    events = list(data.get('events') or [])

    # ── Replay state ─────────────────────────────────────────────────────
    # Index into `packets`, not a wall-clock timer: the session's own
    # timestamps are what "replay" means, and a session that was recorded over
    # an hour must not take an hour to play back.
    state = {'index': 0, 'playing': False, 'speed': 1.0}

    with ui.column().classes('w-full gap-4'):
        with ui.row().classes('w-full items-center gap-3 flex-wrap'):
            _btn('Back', 'us-btn-ghost', _goto_sessions)
            with ui.column().classes('gap-0.5 flex-1 min-w-0'):
                ui.label(session.get('name') or 'Unnamed').classes(
                    'us-display truncate')
                sub = [f"{len(packets):,} packets",
                       f"{sum(len(v) for v in metrics_by_name.values()):,} metrics",
                       format_duration(
                           session.get('started_at', ''),
                           session.get('ended_at'))]
                ui.label(' · '.join(sub)).classes('us-micro us-muted')

        if not packets and not metrics_by_name:
            with ui.column().classes('us-empty w-full'):
                with ui.column().classes('gap-2'):
                    ui.label('This session has no recorded data').classes(
                        'us-subhead')
                    ui.label(
                        'A session only holds what was captured while it was '
                        'recording. If it was stopped without a stream, or the '
                        'file was moved, there is nothing to replay.'
                    ).classes('us-body')
                _btn('Back to sessions', 'us-btn-secondary', _goto_sessions)
            return

        # ── Tabs ──────────────────────────────────────────────────────────
        tabs = ui.tabs().classes('w-full')
        with tabs:
            t_replay = ui.tab('Replay')
            t_metrics = ui.tab('Metrics')
            t_export = ui.tab('Export')
            t_diff = ui.tab('Diff')

        with ui.tab_panels(tabs, value=t_replay).classes('w-full p-0'):

            # ── Replay ────────────────────────────────────────────────────
            with ui.tab_panel(t_replay):
                with ui.column().classes('w-full gap-3'):
                    transport = ui.row().classes(
                        'w-full items-center gap-2 flex-wrap')

                    progress = ui.slider(
                        min=0,
                        max=max(len(packets) - 1, 1),
                        value=0,
                    ).classes('w-full').props('label-always')

                    readout = ui.column().classes('w-full gap-1')
                    _render_packets(readout, packets, 0)

                    async def tick():
                        while not readout.is_deleted:
                            await asyncio.sleep(0.25 / max(state['speed'], 0.1))
                            if readout.is_deleted:
                                break
                            if not state['playing']:
                                continue
                            nxt = state['index'] + 1
                            if nxt >= len(packets):
                                state['playing'] = False
                                _paint_transport()
                                continue
                            state['index'] = nxt
                            progress.value = nxt
                            readout.clear()
                            with readout:
                                _render_packets(readout, packets, nxt)

                    def _toggle_play():
                        if state['playing']:
                            state['playing'] = False
                        else:
                            if state['index'] >= len(packets) - 1:
                                state['index'] = 0
                            state['playing'] = True
                        _paint_transport()

                    def _restart():
                        state['index'] = 0
                        state['playing'] = False
                        progress.value = 0
                        readout.clear()
                        with readout:
                            _render_packets(readout, packets, 0)
                        _paint_transport()

                    progress.on_value_change(
                        lambda e: _seek(int(e.value or 0)))

                    def _paint_transport():
                        """Rebuild only the transport row.

                        Rebuilding the whole panel on every tick would tear down
                        and rebuild the log 4x a second; at 10x that is 40 full
                        re-renders a second, which locks the browser up.
                        """
                        transport.clear()
                        with transport:
                            _btn(
                                'Pause' if state['playing'] else 'Play',
                                'us-btn-primary', _toggle_play)
                            # With a dict of options, NiceGUI wants the KEY
                            # as the value, not the mapped value. Passing 1.0
                            # raises "Invalid value: 1.0" at construction.
                            speed = ui.select(
                                {'0.5×': 0.5, '1×': 1.0, '2×': 2.0,
                                 '5×': 5.0, '20×': 20.0},
                                value='1×', label='Speed',
                            ).classes('w-28 us-input').props('outlined dense')
                            speed.on_value_change(
                                lambda e: state.update(
                                    speed=(
                                        {'0.5×': 0.5, '1×': 1.0, '2×': 2.0,
                                         '5×': 5.0, '20×': 20.0}.get(e.value, 1.0)
                                    if e.value else 1.0)))
                            _btn('Restart', 'us-btn-ghost', _restart)
                            ui.label(
                                f"packet {state['index'] + 1} of {len(packets)}"
                            ).classes('us-mono us-micro us-muted')

                    def _seek(index):
                        state['index'] = max(0, min(index, len(packets) - 1))
                        state['playing'] = False
                        readout.clear()
                        with readout:
                            _render_packets(readout, packets, state['index'])
                        _paint_transport()

                    _paint_transport()
                    asyncio.create_task(tick())

            # ── Metrics ───────────────────────────────────────────────────
            with ui.tab_panel(t_metrics):
                with ui.column().classes('w-full gap-3'):
                    if not metrics_by_name:
                        ui.label(
                            'No metrics were recorded in this session.'
                        ).classes('us-body us-muted')
                    else:
                        # Same rule as the Charts screen: never plot quantities
                        # with different units on one axis.
                        by_unit = {}
                        for name, hist in metrics_by_name.items():
                            unit = (hist[-1].get('unit') if hist else None) or '—'
                            by_unit.setdefault(unit, []).append((name, hist))
                        ui.label(
                            f'{len(metrics_by_name)} metrics in '
                            f'{len(by_unit)} unit groups').classes(
                            'us-micro us-muted')
                        for unit, series in by_unit.items():
                            _replay_sparkline(unit, series)

            # ── Export ────────────────────────────────────────────────────
            with ui.tab_panel(t_export):
                with ui.column().classes('w-full gap-3'):
                    ui.label('Export').classes('us-label us-muted')
                    ui.label(
                        'Exports the metrics this session recorded. Raw packets '
                        'are included in the bundle only.'
                    ).classes('us-body')
                    with ui.row().classes('w-full gap-2 flex-wrap'):
                        _btn('JSON', 'us-btn-secondary',
                             lambda: _export_json(packets, metrics_by_name))
                        _btn('CSV', 'us-btn-secondary',
                             lambda: _export_csv(metrics_by_name))
                        _btn('Bundle (.uartscope)',
                             'us-btn-primary',
                             lambda: _export_bundle(packets, metrics_by_name,
                                                    events))

            # ── Diff ──────────────────────────────────────────────────────
            with ui.tab_panel(t_diff):
                _diff_tab(session, packets, metrics_by_name)


def _render_packets(host, packets, upto):
    """Render the packets visible at a replay position, newest last.

    Shows a window rather than everything: a long capture would otherwise
    render thousands of rows on a single seek.
    """
    if not packets:
        return
    window = packets[:upto + 1]
    # Keep the tail, not the head: during replay the newest line is the point.
    shown = window[-400:]
    skipped = len(window) - len(shown)
    with host:
        if skipped:
            ui.label(f'{skipped:,} earlier packets not shown').classes(
                'us-micro us-muted')
        with ui.column().classes('us-log w-full'):
            for p in shown:
                ts = (p.get('ts') or p.get('timestamp') or '')[:19]
                text = (
                    p.get('summary')
                    or p.get('data')
                    or p.get('line')
                    or p.get('raw')
                    or p.get('raw_hex')
                    or str(p)
                )
                _log_line(f'{ts[11:]}  {text}' if ts else str(text),
                          p.get('level') or '')


def _replay_sparkline(unit, series):
    """One unit group from a recorded session: name, range, latest, trend."""
    with ui.column().classes('us-row w-full items-center gap-4'):
        ui.label(unit).classes('us-unit')
        with ui.column().classes('flex-1 min-w-0 gap-0.5'):
            for name, hist in series[:6]:
                vals = [m.get('value') for m in hist
                        if isinstance(m.get('value'), (int, float))]
                if not vals:
                    continue
                trend = 'up' if vals[-1] > vals[0] else (
                    'down' if vals[-1] < vals[0] else 'flat')
                with ui.row().classes('items-baseline gap-3 flex-wrap'):
                    ui.label(name).classes('us-mono us-micro truncate')
                    ui.label(
                        f'min {min(vals):g}  max {max(vals):g}  '
                        f'n={len(vals)}').classes('us-micro us-muted')
                    ui.label(f'latest {vals[-1]:g}').classes(
                        'us-mono us-micro us-muted')
                    ui.label(f'▲ {trend}' if trend != 'flat' else '— flat'
                             ).classes('us-micro').style(
                        f'color: {STATUS["warn"] if trend == "up" else TEXT["muted"]}')
        if len(series) > 6:
            ui.label(f'+{len(series) - 6} more').classes('us-micro us-muted')


def _log_line(text, level=''):
    """One line in a log surface, classified by content.

    Shared by the Terminal and the session replay so a packet looks the same in
    both: the same signal, inspected live and inspected after the fact, should
    not have two different colour languages.
    """
    kind = (level or '').lower()
    if not kind:
        lowered = text.lower()
        if any(w in lowered for w in ('error', 'fail', 'exception', 'abort')):
            kind = 'error'
        elif any(w in lowered for w in ('warn', 'timeout', 'retry')):
            kind = 'warn'
        elif text.strip().startswith(('{', '[')):
            kind = 'json'
        else:
            kind = 'plain'
    ui.label(text).classes(f'us-log-line us-log-{kind}')


def _goto_sessions():
    global selected_session, current_tab
    current_tab = 'sessions'
    rebuild()

def performance_page():
    """Performance: throughput, latency and errors over time.

    v1 showed a snapshot, a per-device table, and a text histogram of the raw
    latency samples. It never called `get_history()`, so the tracker kept a
    full hour of packet-rate, throughput and latency snapshots that nothing
    displayed. It also rebuilt the entire page every 3 seconds without clearing
    the container, so the page grew without bound for as long as it was open.

    v2 answers the three questions this screen exists to answer:

      * Is it moving, and which way?      -- tiles carry a sparkline and a trend
      * What did it look like, recently?  -- a selectable time window over the
                                            tracker's real history
      * Which device is responsible?      -- per-device rows, last

    The window selector is honest about resolution: the tracker's own cadence
    is 5s, so 1m is 12 points, 5m is 60, 15m is 180, and the block ramp has
    nine levels. Past 15m the ramp flattens, so the caption says how many
    points are actually on screen rather than implying more resolution than
    the data has.
    """
    # Windows are (label, seconds). None means "everything the tracker holds".
    WINDOWS = [('1m', 60), ('5m', 300), ('15m', 900), ('All', None)]
    SNAPSHOT_INTERVAL = 5.0        # the tracker's own cadence
    state = {'window': '5m'}

    def _window_points():
        """How many samples the selected window covers, and what is available."""
        for label, secs in WINDOWS:
            if label == state['window']:
                want = None if secs is None else int(secs / SNAPSHOT_INTERVAL)
                break
        return want

    def _history_for_window():
        """The selected window's history, oldest first.

        Sliced by age rather than by count so the window means the same thing
        regardless of how densely the tracker happened to sample.
        """
        history = performance_tracker.get_history()
        if not history:
            return [], 0
        want = _window_points()
        if want is None:
            return history, len(history)
        return history[-want:], min(want, len(history))

    def _fmt_count(n):
        return f'{n:,}'

    def _fmt_rate(series):
        """Packet-rate span, so an axis is labelled with its own range."""
        if not series:
            return ''
        lo, hi = min(series), max(series)
        if hi - lo < 1:
            return f'{lo:.0f} pps'
        return f'{lo:.0f}–{hi:.0f} pps'

    def _percentile(values, pct):
        """Nearest-rank percentile.

        Honest about its sample count at this size: the tracker keeps 100
        latency samples per device, so p99 of 100 samples is the 99th value,
        not a stable estimate. The caption says so rather than presenting it as
        authoritative.
        """
        if not values:
            return None
        ordered = sorted(values)
        idx = min(len(ordered) - 1, max(0, int(round(pct / 100.0 * len(ordered))) - 1))
        return ordered[idx]

    def _histogram(values, height=90):
        """A block histogram with p50/p95/p99 marked.

        v1 drew ten buckets of `█` glyphs with no scale and no markers. The
        markers are what make a latency distribution diagnostic: p95 is the
        number people actually alert on.
        """
        if not values:
            return None
        lo, hi = min(values), max(values)
        if hi <= lo:
            hi = lo + 1.0
        buckets = 24
        width = (hi - lo) / buckets
        counts = [0] * buckets
        for v in values:
            counts[min(int((v - lo) / width), buckets - 1)] += 1
        peak = max(counts) or 1
        ramp = ' ▁▂▃▄▅▆▇█'
        marks = {}
        for pct in (50, 95, 99):
            p = _percentile(values, pct)
            if p is not None:
                marks[min(int((p - lo) / width), buckets - 1)] = pct
        cells = []
        for i, count in enumerate(counts):
            level = int((count / peak) * 8)
            glyph = ramp[min(level + 1, 8)] if count else ' '
            if i in marks:
                glyph = f'{glyph}│'
            cells.append(glyph)
        return {
            'row': ''.join(cells),
            'lo': lo,
            'hi': hi,
            'marks': marks,
            'n': len(values),
            'height': height,
        }

    performance_container = ui.column().classes('w-full gap-5')

    def refresh_performance():
        # clear() leaves the ambient context on a deleted slot, so the rebuild
        # must re-enter explicitly. Every v2 screen does this; v1 did not, and
        # the page grew without bound.
        performance_container.clear()

        summary = performance_tracker.get_summary()
        snapshot = performance_tracker.get_global_snapshot()
        all_perf = performance_tracker.get_all_perf()
        history, available = _history_for_window()
        full_history = performance_tracker.get_history()

        pps_series = [s.get('current_packet_rate', 0) for s in history]
        tput_series = [s.get('current_throughput', 0) for s in history]
        lat_series = [s.get('avg_latency_ms', 0) for s in history]
        all_latencies = [lat for p in all_perf.values() for lat in p.latencies]

        with performance_container:
            with ui.row().classes('w-full items-center justify-between'):
                with ui.column().classes('gap-1'):
                    ui.label('Performance').classes('us-title')
                    ui.label('Throughput, latency and errors over time').classes(
                        'us-caption us-muted')
                with ui.row().classes('items-center gap-3'):
                    ui.label('Window').classes('us-label us-muted')
                    window_select = ui.select(
                        {label: label for label, _ in WINDOWS},
                        value=state['window'],
                        on_change=lambda e: _set_window(e.value),
                    ).props('dense outlined options-dense').classes('w-[110px]')
                    ui.label('Updates every 3s').classes('us-micro us-muted')

            # ── Stat tiles ──────────────────────────────────────────────
            # Each tile carries the sparkline for its own series, so the row
            # answers "is it moving" without a chart.
            with ui.row().classes('w-full gap-3 flex-wrap'):
                tiles = [
                    ('Packet rate', f"{snapshot.get('current_packet_rate', 0):.1f}",
                     'pps', pps_series),
                    ('Throughput',
                     format_bytes(snapshot.get('current_throughput', 0)), '/s',
                     tput_series),
                    ('Avg latency',
                     f"{snapshot.get('avg_latency_ms', 0):.1f}", 'ms',
                     lat_series),
                    ('Total errors', _fmt_count(summary.get('total_errors', 0)),
                     '', []),
                    ('Error rate', f"{summary.get('error_rate_per_min', 0):.1f}",
                     '/min', []),
                ]
                for label, value, unit, series in tiles:
                    with ui.column().classes('us-card flex-1 gap-1 min-w-[150px] !p-4'):
                        ui.label(label).classes('us-label us-muted')
                        with ui.row().classes('items-baseline gap-1'):
                            ui.label(value).classes('us-metric us-mono')
                            if unit:
                                ui.label(unit).classes('us-unit')
                        if series:
                            ui.label(_sparkline(series, label)).classes('us-spark')
                            trend = _trend(series)
                            if trend:
                                ui.label(trend[1]).classes('us-trend').style(
                                    f'color:{_trend_colour(trend[0])}')
                                ui.label(trend[2]).classes('us-micro us-muted')
                        else:
                            # Errors have no history series of their own, so
                            # say that rather than drawing a flat line that
                            # looks like data.
                            ui.label('no series').classes('us-micro us-muted')

            # ── Totals ──────────────────────────────────────────────────
            with ui.row().classes('w-full gap-3 flex-wrap'):
                for label, value in [
                    ('Total packets', _fmt_count(summary.get('total_packets', 0))),
                    ('Total data', format_bytes(summary.get('total_bytes', 0))),
                    ('Uptime', format_duration(
                        None, None,
                        seconds=summary.get('total_uptime_seconds', 0))),
                    ('Connected', f"{snapshot.get('connected_devices', 0)}"),
                ]:
                    with ui.column().classes('us-card flex-1 gap-1 min-w-[140px] !p-3'):
                        ui.label(label).classes('us-label us-muted')
                        ui.label(value).classes('us-metric us-mono')

            if not full_history:
                with ui.column().classes('us-empty w-full'):
                    with ui.column().classes('gap-2'):
                        ui.label('No performance data yet').classes('us-display')
                        ui.label(
                            'Start a device stream and this fills with packet '
                            'rate, throughput and latency as it arrives.'
                        ).classes('us-body')
                return

            # ── Time series ─────────────────────────────────────────────
            with ui.column().classes('us-panel gap-3 !p-4'):
                with ui.row().classes('w-full items-center justify-between'):
                    ui.label('Over time').classes('us-subhead')
                    # Say how much resolution is really on screen. The block
                    # ramp has nine levels; past ~180 points it flattens and
                    # the shape stops being readable.
                    if available < (_window_points() or available):
                        ui.label(
                            f'{available} samples (tracker holds '
                            f'{len(full_history)})'
                        ).classes('us-micro us-muted')
                    elif available > 180:
                        ui.label(
                            f'{available} samples — shape only at this density'
                        ).classes('us-micro us-muted')
                    else:
                        ui.label(f'{available} samples').classes('us-micro us-muted')

                for name, series, unit in [
                    ('Packet rate', pps_series, 'pps'),
                    ('Throughput', tput_series, 'bytes/s'),
                    ('Latency', lat_series, 'ms'),
                ]:
                    with ui.column().classes('gap-1'):
                        with ui.row().classes('items-baseline gap-2'):
                            ui.label(name).classes('us-label us-muted')
                            ui.label(_fmt_rate(series)).classes('us-micro us-muted')
                        ui.label(_sparkline(series, name)).classes('us-spark')
                        if series:
                            trend = _trend(series)
                            if trend:
                                with ui.row().classes('items-center gap-1'):
                                    ui.label(trend[1]).classes('us-trend').style(
                                        f'color:{_trend_colour(trend[0])}')
                                    ui.label(trend[2]).classes('us-micro us-muted')
                        else:
                            ui.label('no samples in this window').classes(
                                'us-micro us-muted')

            # ── Latency distribution ────────────────────────────────────
            with ui.column().classes('us-panel gap-3 !p-4'):
                with ui.row().classes('w-full items-center justify-between'):
                    ui.label('Latency distribution').classes('us-subhead')
                    if all_latencies:
                        p50 = _percentile(all_latencies, 50)
                        p95 = _percentile(all_latencies, 95)
                        p99 = _percentile(all_latencies, 99)
                        ui.label(
                            f'p50 {p50:.1f}ms · p95 {p95:.1f}ms · p99 {p99:.1f}ms'
                        ).classes('us-micro us-mono')
                if all_latencies:
                    hist = _histogram(all_latencies)
                    ui.label(hist['row']).classes('us-spark')
                    with ui.row().classes('w-full justify-between'):
                        ui.label(f"{hist['lo']:.1f}ms").classes('us-micro us-muted')
                        ui.label('│ marks p50, p95, p99').classes('us-micro us-muted')
                        ui.label(f"{hist['hi']:.1f}ms").classes('us-micro us-muted')
                    ui.label(
                        f"{hist['n']} samples (100 per device — p99 over a "
                        f"small sample is the 99th value, not a stable estimate)"
                    ).classes('us-micro us-muted')
                else:
                    ui.label('No latency samples yet').classes('us-body us-muted')

            # ── Per-device ──────────────────────────────────────────────
            with ui.column().classes('us-panel gap-3 !p-4'):
                ui.label('Per device').classes('us-subhead')
                if not all_perf:
                    ui.label('No device data yet').classes('us-body us-muted')
                else:
                    for dev_id, p in all_perf.items():
                        live = p.connected_at and not p.disconnected_at
                        with ui.column().classes('us-row w-full gap-1 !py-2'):
                            with ui.row().classes('w-full items-center gap-3'):
                                with ui.row().classes('items-center gap-2 flex-1 min-w-0'):
                                    ui.label(' ').classes(
                                        f"us-dot {'us-dot-live' if live else 'us-dot-idle'}")
                                    with ui.column().classes('gap-0 min-w-0'):
                                        ui.label(
                                            p.device_name or dev_id
                                        ).classes('us-body us-truncate')
                                        ui.label(
                                            f"{_fmt_uptime(p.uptime_seconds)} · "
                                            f"{_fmt_count(p.total_packets)} packets · "
                                            f"{format_bytes(p.total_bytes)}"
                                        ).classes('us-micro us-muted us-mono')
                                with ui.row().classes('items-baseline gap-3'):
                                    ui.label(
                                        f"{p.current_packet_rate:.1f}"
                                    ).classes('us-micro us-mono')
                                    ui.label('pps').classes('us-micro us-muted')
                                    ui.label(
                                        f"{p.avg_latency_ms:.1f}"
                                    ).classes('us-micro us-mono')
                                    ui.label('ms').classes('us-micro us-muted')
                                    if p.error_count:
                                        ui.label(
                                            f"{p.error_count} err"
                                        ).classes('us-micro').style(
                                            'color:var(--us-status-error,#ef4444)')
                            if p.latencies and len(p.latencies) > 1:
                                with ui.row().classes('items-center gap-2'):
                                    ui.label(_sparkline(p.latencies, 'latency')).classes(
                                        'us-spark')
                                    trend = _trend(p.latencies)
                                    if trend:
                                        ui.label(trend[1]).classes('us-trend').style(
                                            f'color:{_trend_colour(trend[0])}')

    def _set_window(value):
        state['window'] = value or '5m'
        refresh_performance()

    def _trend_colour(direction):
        """Trend colour, paired with the glyph and word elsewhere.

        Never colour alone: every use sits next to a ↑/→/↓ and the word.
        """
        return {
            'up': 'var(--us-accent,#5c8af0)',
            'down': 'var(--us-status-warn,#eab308)',
            'flat': 'var(--us-text-muted,#71717a)',
        }.get(direction, 'var(--us-text-muted,#71717a)')

    def _fmt_uptime(seconds):
        if seconds < 60:
            return f'{seconds:.0f}s'
        if seconds < 3600:
            return f'{seconds / 60:.1f}m'
        return f'{seconds / 3600:.1f}h'

    async def perf_refresh_loop():
        while True:
            try:
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                raise
            refresh_performance()

    asyncio.create_task(perf_refresh_loop())
    refresh_performance()


def mqtt_page():
    """MQTT: broker connections, subscriptions, and the message stream.

    v1's capabilities were fine; its layout was not. Everything worked --
    add/connect/disconnect/delete a broker, subscribe and unsubscribe topics,
    publish, read the last 50 messages -- but it presented all of it in the old
    treatment while the rest of the app was rebuilt around a different set of
    ideas: a device is a first-class object with a status dot, a topic belongs
    to the connection carrying it, and an empty state is something you design
    rather than a grey label.

    v2 keeps all of that and fixes three things v1 got wrong:

      * Subscriptions were a flat list, so a topic was not visibly attached to
        the broker that carries it. They are grouped by connection now.
      * Message history had no filter, so with more than one broker you could
        not tell whose traffic you were reading. It filters by connection and
        topic now, and follows the newest message unless paused.
      * refresh_mqtt rebuilt the whole page every 3s without clearing the
        container, so the page grew without bound for as long as it was open.
    """
    _bind_mqtt_page, _late_mqtt_page = _late_bindings()
    import time as _time

    # Message history is a bounded ring in the manager (1000). 200 is a
    # readable page that still shows a session's shape; the selector is there
    # because someone debugging a burst wants the other end of the range.
    LIMITS = [('50', 50), ('200', 200), ('1000', 1000)]
    state = {'limit': 200, 'connection': 'all', 'topic': '', 'following': True}

    def _selected_messages():
        """History filtered by connection and topic substring.

        The manager owns the ring and the 1000-message cap; this only narrows
        what is displayed, and says so in the caption when it has.
        """
        limit = int(state['limit'])
        msgs = mqtt_manager.get_message_history(limit=limit)
        conn = state['connection']
        topic = (state['topic'] or '').lower()
        out = []
        for m in msgs:
            if conn != 'all' and m.connection_id != conn:
                continue
            if topic and topic not in (m.topic or '').lower():
                continue
            out.append(m)
        return out, limit

    mqtt_container = ui.column().classes('w-full gap-5')

    def refresh_mqtt():
        # clear() leaves the ambient context on a deleted slot; rebuild inside
        # an explicit `with` so the ambient slot is valid again.
        mqtt_container.clear()

        profiles = mqtt_manager.get_all_profiles()
        stats = mqtt_manager.get_stats()
        messages, limit = _selected_messages()

        with mqtt_container:
            with ui.row().classes('w-full items-center justify-between'):
                with ui.column().classes('gap-1'):
                    ui.label('MQTT').classes('us-title')
                    ui.label('Broker connections and the message stream').classes(
                        'us-caption us-muted')
                with ui.row().classes('items-center gap-2'):
                    ui.label('Updates every 3s').classes('us-micro us-muted')
                    _btn('+ Add broker', 'us-btn-primary',
                         _late_mqtt_page('show_add_broker_dialog'))

            # ── Stat tiles ──────────────────────────────────────────────
            with ui.row().classes('w-full gap-3 flex-wrap'):
                for label, value, unit in [
                    ('Connections',
                     f"{stats.get('connected', 0)}/{stats.get('total_connections', 0)}",
                     ''),
                    ('Messages', f"{stats.get('total_messages', 0):,}", ''),
                    ('Data', format_bytes(stats.get('total_bytes', 0)), ''),
                    ('Buffered', f"{stats.get('history_size', 0):,}", '/1000'),
                ]:
                    with ui.column().classes('us-card flex-1 gap-1 min-w-[140px] !p-4'):
                        ui.label(label).classes('us-label us-muted')
                        with ui.row().classes('items-baseline gap-1'):
                            ui.label(value).classes('us-metric us-mono')
                            if unit:
                                ui.label(unit).classes('us-unit')

            # ── Brokers ─────────────────────────────────────────────────
            with ui.column().classes('us-panel gap-3 !p-4'):
                ui.label('Connections').classes('us-subhead')
                if not profiles:
                    with ui.column().classes('us-empty w-full'):
                        with ui.column().classes('gap-2'):
                            ui.label('No brokers configured').classes('us-display')
                            ui.label(
                                'Add a broker to subscribe to topics and watch '
                                'messages arrive here.'
                            ).classes('us-body')
                        _btn('+ Add broker', 'us-btn-primary',
                             _late_mqtt_page('show_add_broker_dialog'))
                else:
                    for profile in profiles:
                        with ui.column().classes('us-row w-full gap-2 !py-2'):
                            with ui.row().classes('w-full items-center gap-3'):
                                with ui.row().classes(
                                        'items-center gap-2 flex-1 min-w-0'):
                                    ui.label(' ').classes(
                                        f"us-dot {'us-dot-live' if profile.connected else 'us-dot-idle'}")
                                    with ui.column().classes('gap-0 min-w-0'):
                                        ui.label(profile.name).classes(
                                            'us-body us-truncate')
                                        ui.label(
                                            f"{profile.broker}:{profile.port}"
                                        ).classes('us-micro us-muted us-mono')
                                with ui.row().classes('items-baseline gap-3'):
                                    ui.label(f"{profile.messages_received:,}").classes(
                                        'us-micro us-mono')
                                    ui.label('msgs').classes('us-micro us-muted')
                                    if profile.last_error:
                                        ui.label(profile.last_error).classes(
                                            'us-micro us-truncate').style(
                                            'max-width:220px;color:var(--us-status-error,#ef4444)')
                                with ui.row().classes('items-center gap-1'):
                                    if profile.connected:
                                        _btn('Disconnect', 'us-btn-danger',
                                             lambda p=profile: disconnect_broker(p))
                                    else:
                                        _btn('Connect', 'us-btn-secondary',
                                             lambda p=profile: connect_broker(p))
                                    _btn('Delete', 'us-btn-ghost',
                                         lambda p=profile: delete_broker(p))

            # ── Subscriptions, grouped by the connection carrying them ──
            if profiles:
                subscribed = [(p, t) for p in profiles
                              for t in (p.subscribed_topics or [])]
                with ui.column().classes('us-panel gap-3 !p-4'):
                    with ui.row().classes('w-full items-center justify-between'):
                        ui.label('Subscriptions').classes('us-subhead')
                        if subscribed:
                            ui.label(f'{len(subscribed)} topics').classes(
                                'us-micro us-muted')
                    if not subscribed:
                        ui.label('No subscriptions yet').classes('us-body us-muted')
                    else:
                        for profile in profiles:
                            topics = [t for t in (profile.subscribed_topics or [])]
                            if not topics:
                                continue
                            with ui.column().classes('gap-1 !py-1'):
                                with ui.row().classes('items-center gap-2'):
                                    ui.label(' ').classes(
                                        f"us-dot {'us-dot-live' if profile.connected else 'us-dot-idle'}")
                                    ui.label(profile.name).classes(
                                        'us-micro us-muted us-mono')
                                for topic in topics:
                                    with ui.row().classes(
                                            'items-center gap-2 pl-4'):
                                        ui.label(topic).classes(
                                            'us-mono us-body us-truncate flex-1')
                                        _btn('✕', 'us-btn-ghost',
                                             lambda p=profile, t=topic:
                                                 unsubscribe_topic(p, t))

                    connected_for_sub = [p for p in profiles if p.connected]
                    if connected_for_sub:
                        state.setdefault('sub_profile', connected_for_sub[0].id)
                        if state['sub_profile'] not in {p.id for p in connected_for_sub}:
                            state['sub_profile'] = connected_for_sub[0].id
                        with ui.row().classes('w-full gap-2 items-end flex-wrap pt-2'):
                            ui.select(
                                {p.id: p.name for p in connected_for_sub},
                                label='Connection',
                                value=state['sub_profile'],
                                on_change=lambda e: state.__setitem__('sub_profile', e.value),
                            ).props('dense outlined').classes('min-w-[160px]')
                            sub_topic = ui.input(
                                'Topic', placeholder='uartscope/#'
                            ).props('dense outlined').classes('min-w-[220px] flex-1')
                            _btn('Subscribe', 'us-btn-secondary',
                                 lambda: do_subscribe(
                                     state.get('sub_profile'),
                                     sub_topic.value or ''))

            # ── Publish ─────────────────────────────────────────────────
            connected = [p for p in profiles if p.connected]
            with ui.column().classes('us-panel gap-3 !p-4'):
                ui.label('Publish').classes('us-subhead')
                if not connected:
                    ui.label(
                        'Connect a broker to publish.').classes('us-body us-muted')
                else:
                    state.setdefault('pub_profile', connected[0].id)
                    with ui.row().classes('w-full gap-3 items-end flex-wrap'):
                        pub_profile = ui.select(
                            {p.id: p.name for p in connected},
                            label='Connection',
                            value=state['pub_profile'],
                            on_change=lambda e: state.__setitem__(
                                'pub_profile', e.value),
                        ).props('dense outlined').classes('min-w-[180px]')
                        pub_topic = ui.input('Topic', value='command').props(
                            'dense outlined').classes('min-w-[220px]')
                        pub_payload = ui.input('Payload').props(
                            'dense outlined').classes('min-w-[220px] flex-1')
                        _btn('Publish', 'us-btn-primary',
                             lambda: do_publish(
                                 state.get('pub_profile'),
                                 pub_topic.value or '',
                                 pub_payload.value or ''))

            # ── Message history ─────────────────────────────────────────
            with ui.column().classes('us-panel gap-3 !p-4'):
                with ui.row().classes('w-full items-center justify-between'):
                    ui.label('Messages').classes('us-subhead')
                    with ui.row().classes('items-center gap-2'):
                        # Built as a real dict. `{'all': ...}.update({...})` looks
                        # like a fluent chain but update() returns None, which
                        # is what ui.select then choked on -- the screen 500'd
                        # on first render whenever there were no profiles.
                        connection_options = {'all': 'All connections'}
                        connection_options.update({p.id: p.name for p in profiles})
                        ui.select(
                            connection_options,
                            value=state['connection'],
                            on_change=lambda e: _set_filter('connection', e.value),
                        ).props('dense outlined options-dense').classes('w-[180px]')
                        ui.input('Topic contains', value=state['topic']).props(
                            'dense outlined').classes('w-[160px]').on_value_change(
                            lambda e: _set_filter('topic', e.value))
                        ui.select(
                            {label: label for label, _ in LIMITS},
                            value=str(state['limit']),
                            on_change=lambda e: _set_filter('limit', e.value),
                        ).props('dense outlined options-dense').classes('w-[90px]')
                        if state['following']:
                            _btn('⏸ Pause', 'us-btn-ghost',
                                 _late_mqtt_page('toggle_follow'))
                        else:
                            _btn('▶ Follow', 'us-btn-secondary',
                                 _late_mqtt_page('toggle_follow'))

                if not messages:
                    with ui.column().classes('us-empty w-full'):
                        with ui.column().classes('gap-2'):
                            if not profiles:
                                ui.label('Nothing to show yet').classes('us-display')
                                ui.label(
                                    'Add and connect a broker; messages appear '
                                    'here as they arrive.'
                                ).classes('us-body')
                            elif state['connection'] != 'all' or state['topic']:
                                ui.label('No messages match this filter').classes(
                                    'us-display')
                                ui.label(
                                    'Clear the connection or topic filter to see '
                                    'the full stream.'
                                ).classes('us-body')
                            else:
                                ui.label('No messages yet').classes('us-display')
                                ui.label(
                                    'Subscribe to a topic on a connected broker '
                                    'and traffic will appear here.'
                                ).classes('us-body')
                else:
                    ui.label(
                        f'{len(messages)} shown'
                        + (f' of the last {limit}' if limit else '')
                        + (f" on '{state['topic']}'" if state['topic'] else '')
                        + (' · following' if state['following'] else ' · paused')
                    ).classes('us-micro us-muted')
                    # Newest first: a message stream is read from the bottom,
                    # and sorting descending means the most recent message is
                    # always the first thing on screen.
                    for m in reversed(messages):
                        with ui.column().classes('us-log-line gap-0'):
                            with ui.row().classes('items-baseline gap-2'):
                                ui.label(_ts(m.timestamp)).classes(
                                    'us-micro us-muted us-mono')
                                ui.label(m.topic).classes(
                                    'us-mono us-body us-truncate')
                            ui.label(str(m.payload)).classes(
                                'us-mono us-muted us-truncate')

    def _ts(value):
        """A message timestamp as HH:MM:SS, or the raw value if unparseable."""
        if not value:
            return '--:--:--'
        text = str(value)
        try:
            from datetime import datetime as _dt
            return _dt.fromisoformat(text).strftime('%H:%M:%S')
        except (ValueError, TypeError):
            return text[-8:] if len(text) >= 8 else text

    def _set_filter(key, value):
        state[key] = value if value not in (None, '') else (
            'all' if key == 'connection' else '')
        refresh_mqtt()

    def toggle_follow():
        state['following'] = not state['following']
        refresh_mqtt()

    def show_add_broker_dialog():
        with ui.dialog() as dialog, ui.column().classes('us-dialog w-[420px] gap-2'):
            ui.label('Add broker').classes('us-title')
            name = ui.input('Name', value='Broker').classes('w-full us-input').props('outlined dense')
            broker = ui.input('Broker', value='localhost').classes('w-full us-input').props('outlined dense')
            port = ui.input('Port', value='1883').classes('w-full us-input').props('outlined dense')
            topic_prefix = ui.input('Topic prefix', value='uartscope').classes('w-full us-input').props('outlined dense')
            username = ui.input('Username (optional)').classes('w-full us-input').props('outlined dense')
            password = ui.input('Password (optional)').classes('w-full us-input').props('outlined dense').props('type=password')
            with ui.row().classes('w-full justify-end gap-2 mt-2'):
                _btn('Cancel', 'us-btn-ghost', dialog.close)
                _btn('Add', 'us-btn-primary', lambda: add_broker(
                    name.value, broker.value, port.value,
                    topic_prefix.value, username.value, password.value, dialog))
        dialog.open()

    def add_broker(name, broker, port, topic_prefix, username, password, dialog=None):
        from app.core.mqtt_client import MQTTConnectionProfile
        try:
            port_num = int(port)
        except (TypeError, ValueError):
            ui.notify(f"'{port}' is not a valid port number", type='negative')
            return
        if not (name or '').strip() or not (broker or '').strip():
            ui.notify('Name and broker are required', type='negative')
            return
        profile = MQTTConnectionProfile(
            name=(name or '').strip(), broker=(broker or '').strip(),
            port=port_num, topic_prefix=(topic_prefix or 'uartscope').strip(),
            username=username or None, password=password or None,
        )
        mqtt_manager.add_profile(profile)
        if dialog is not None:
            dialog.close()
        ui.notify(f"Broker '{profile.name}' added", type='positive')
        refresh_mqtt()

    async def connect_broker(profile):
        ui.notify(f"Connecting to {profile.name}...", type='info')
        success = await mqtt_manager.connect(profile.id)
        if success:
            ui.notify(f"Connected to {profile.name}", type='positive')
        else:
            ui.notify(f"Failed to connect: {profile.last_error}", type='negative')
        refresh_mqtt()

    async def disconnect_broker(profile):
        await mqtt_manager.disconnect(profile.id)
        ui.notify(f"Disconnected from {profile.name}", type='info')
        refresh_mqtt()

    async def delete_broker(profile):
        mqtt_manager.remove_profile(profile.id)
        ui.notify(f"Deleted {profile.name}", type='info')
        refresh_mqtt()

    async def unsubscribe_topic(profile, topic):
        await mqtt_manager.unsubscribe(profile.id, topic)
        refresh_mqtt()

    async def do_subscribe(profile_id, topic):
        topic = (topic or '').strip()
        if not profile_id:
            ui.notify('No connected broker selected', type='negative')
            return
        if not topic:
            ui.notify('Enter a topic to subscribe to', type='warning')
            return
        success = await mqtt_manager.subscribe(profile_id, topic)
        if success:
            ui.notify(f"Subscribed to '{topic}'", type='positive')
            refresh_mqtt()
        else:
            ui.notify(f"Subscribe to '{topic}' failed", type='negative')

    async def do_publish(profile_id, topic, payload):
        if not profile_id:
            ui.notify('No connected broker selected', type='negative')
            return
        success = await mqtt_manager.publish(profile_id, topic, payload)
        if success:
            ui.notify(f"Published to '{topic}'", type='positive')
        else:
            ui.notify('Publish failed — not connected?', type='negative')

    _bind_mqtt_page('show_add_broker_dialog', show_add_broker_dialog)
    _bind_mqtt_page('toggle_follow', toggle_follow)

    async def mqtt_refresh_loop():
        while True:
            try:
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                raise
            refresh_mqtt()

    asyncio.create_task(mqtt_refresh_loop())
    refresh_mqtt()


def marketplace_page():
    """Plugin Marketplace - install community protocol decoders.

    This screen used to render a hardcoded list of six plugins with invented
    download counts, and its Install button slept for a second then set a flag.
    Nothing was downloaded and no decoder was ever registered: the plugin was a
    picture of a feature.

    It now drives the real registry. The catalog comes from
    `registry/registry.json` (or whatever `UARTSCOPE_PLUGIN_REGISTRY` points at),
    Install validates the module and registers its decoder with the live
    `protocol_manager`, and Uninstall unregisters it. What the screen shows is
    what the decoder table actually contains.
    """
    from app.core.plugin_registry import (
        PluginInstallDisabled, PluginRegistry, PluginValidationError,
        default_registry_path)
    from app.config import settings

    # One registry per page build, wired to the same decoder manager the rest of
    # the app uses, so an installed plugin is immediately usable everywhere.
    install_dir = Path(settings.plugin_install_dir)
    registry = PluginRegistry(
        manager=protocol_manager,
        install_dir=install_dir,
        state_file=install_dir.parent / 'plugin_state.json',
    )
    manifest_path = settings.plugin_registry or str(default_registry_path() or '')
    registry_error = None
    if manifest_path:
        try:
            registry.fetch_manifest(Path(manifest_path))
        except (PluginValidationError, OSError) as exc:
            registry_error = str(exc)
    else:
        registry_error = 'No plugin registry is configured or bundled.'

    search_state = {'query': ''}

    with ui.column().classes('w-full gap-4'):
        # Header
        with ui.row().classes('w-full items-center justify-between mb-2'):
            with ui.column().classes('gap-1'):
                ui.label('Plugin Marketplace').classes('us-title')
                ui.label('Install community protocol decoders').classes('us-caption us-muted')
            with ui.row().classes('gap-2 items-center'):
                ui.label(f"{len(registry.list_installed())} installed").classes('us-micro us-mono us-live')

        if registry_error:
            with ui.column().classes('us-card w-full gap-1 !p-4').style(f'border-left: 2px solid {STATUS["error"]}'):
                ui.label('Registry unavailable').classes('us-subhead us-error')
                ui.label(registry_error).classes('us-micro us-muted')

        # What installing actually does, stated once rather than hidden in a
        # dialog nobody reads.
        with ui.column().classes('us-panel w-full gap-1 !p-3 us-line'):
            ui.label('Before you install').classes('us-caption')
            ui.label(
                'A plugin is Python that runs inside this process and is called on '
                'live traffic. It is not sandboxed. Installs are off by default, a '
                'capability check refuses plugins that import network, file or '
                'process modules before they run, and each registry entry pins a '
                'SHA-256 that is re-checked on every start. That is a seatbelt, not '
                'a sandbox — install only decoders whose source you have read.'
            ).classes('us-micro us-muted leading-relaxed')

        # Search bar
        search_input = ui.input('Search plugins...', placeholder='Search by name, tag, or description').classes('w-full us-input').props('outlined dense')
        search_input.on_value_change(lambda _event: refresh_catalog())

        # Installed section
        installed_now = registry.list_installed()
        if installed_now:
            with ui.column().classes('us-card w-full gap-3 !p-4'):
                ui.label('Installed').classes('us-subhead')
                with ui.column().classes('w-full gap-2'):
                    for plugin in installed_now:
                        with ui.row().classes('us-row w-full items-center justify-between'):
                            with ui.row().classes('items-center gap-2'):
                                ui.html(icon('decoder', 16))
                                with ui.column().classes('gap-0'):
                                    ui.label(plugin.name).classes('us-body')
                                    ui.label(f"v{plugin.version} · {plugin.author}").classes('us-micro us-muted')
                            with ui.row().classes('gap-2 items-center'):
                                ui.label('Active').classes('us-micro us-live')
                                _btn('Uninstall', 'us-btn-danger',
                                     lambda _pid=plugin.plugin_id: uninstall_plugin(_pid))

        # Catalog grid
        catalog_container = ui.column().classes('w-full gap-3')

    def refresh_catalog():
        query = (search_input.value or '').lower().strip()
        catalog_container.clear()
        catalog = registry.list_available()

        filtered = catalog
        if query:
            filtered = [p for p in catalog if
                        query in (p.get('name') or '').lower() or
                        query in (p.get('description') or '').lower() or
                        any(query in t for t in (p.get('tags') or []))]

        if registry_error:
            with catalog_container:
                with ui.column().classes('us-empty w-full'):
                    ui.label('No registry to browse').classes('us-subhead')
                    ui.label(registry_error).classes('us-body us-muted')
        elif not filtered:
            with catalog_container:
                with ui.column().classes('us-empty w-full'):
                    ui.label('No plugins found').classes('us-subhead')
                    ui.label('Try a different search term').classes('us-body us-muted')
        else:
            with catalog_container:
                for plugin in filtered:
                    with ui.column().classes('us-card w-full gap-2 !p-4').style(f'border-left: 2px solid {STATUS["info"]}'):
                        with ui.row().classes('w-full items-start justify-between gap-3'):
                            with ui.column().classes('gap-1 flex-1'):
                                with ui.row().classes('items-center gap-2'):
                                    ui.label(plugin.get('name') or plugin['id']).classes('us-subhead')
                                    ui.label(f"v{plugin.get('version', '0.0.0')}").classes('us-micro us-mono us-muted')
                                ui.label(plugin.get('description') or '').classes('us-micro us-muted leading-relaxed')
                                with ui.row().classes('gap-1 mt-1 flex-wrap'):
                                    for tag in (plugin.get('tags') or []):
                                        ui.label(tag).classes('us-micro us-info us-panel px-1.5 py-0.5 rounded')
                                ui.label(f"by {plugin.get('author', 'unknown')}").classes('us-micro us-muted mt-1')
                            with ui.column().classes('gap-2 items-end'):
                                if plugin.get('installed'):
                                    ui.label('Installed').classes('us-micro us-live')
                                else:
                                    _btn('Install', 'us-btn-primary',
                                         lambda _pid=plugin['id']: install_plugin(_pid))

    async def install_plugin(plugin_id):
        """Install for real, and report exactly what happened.

        The old version slept a second, set a boolean, and told the user to
        restart. A plugin that fails to validate has to say so here rather than
        appearing to succeed.
        """
        ui.notify(f"Installing '{plugin_id}'...", type='info')
        try:
            record = await registry.install(plugin_id, source_root=Path(manifest_path).parent)
        except PluginInstallDisabled as exc:
            # The install gate lives in the registry, because this screen calls
            # it directly rather than going through the HTTP API. Saying which
            # setting to change is the whole point of the refusal.
            ui.notify(str(exc), type='warning')
            return
        except (PluginValidationError, KeyError, OSError, ImportError) as exc:
            ui.notify(f"Install failed: {exc}", type='negative')
            return
        ui.notify(f"'{record.name}' installed and active", type='positive')
        refresh_catalog()

    async def uninstall_plugin(plugin_id):
        try:
            await registry.uninstall(plugin_id)
        except KeyError:
            ui.notify(f"'{plugin_id}' was not installed", type='warning')
            return
        ui.notify(f"'{plugin_id}' uninstalled", type='info')
        refresh_catalog()

    refresh_catalog()


def decoder_page():
    """Protocol decoder: raw bytes in, structured data out.

    v1 was a hex text field, a protocol dropdown and a Decode button. Three
    problems with that shape:

      * It was a calculator. The product's whole reason to exist is a *live*
        stream, and there was no way to decode what was arriving on a device
        without copying bytes out of the Terminal and pasting them here.
      * "No protocol detected" was a dead end. Auto-detect fails for plenty of
        real input, and the screen offered nothing but an error.
      * Every result rendered the same way -- a flat key/value list, with no
        indication of which decoder produced it or how confident it was.

    v2 adds a live mode that decodes the stream in place as it arrives, shows
    the raw bytes beside the decoded fields so the two can be compared, and
    treats a failed detection as a state to recover from rather than an error.
    """
    global selected_device

    _bind_decoder_page, _late_decoder_page = _late_bindings()
    selected_device = _resolve_selected_device()

    decoders = protocol_manager.list_decoders()
    dbc = {'loaded': False, 'messages': 0, 'signals': 0}
    live = {'on': False, 'decoded': 0, 'undecoded': 0, 'last': None, 'tap_token': None}

    with ui.column().classes('w-full gap-4'):

        # ── Live decode ───────────────────────────────────────────────────
        with ui.row().classes('us-row w-full items-center gap-3 flex-wrap'):
            ui.html(icon('decoder', 18, 'us-brand-mark'))
            with ui.column().classes('flex-1 min-w-0 gap-0.5'):
                ui.label('Decode the live stream').classes('us-subhead')
                if selected_device is not None:
                    live_hint = ui.label(
                        f'Every frame from {selected_device.name or selected_device.port} '
                        f'will be decoded as it arrives.').classes('us-micro us-muted')
                else:
                    live_hint = ui.label(
                        'No device selected — connect a device on Devices for live decode, '
                        'or decode a single frame below.').classes('us-micro us-muted')
            if selected_device is not None:
                live_btn = _btn('Start live decode', 'us-btn-primary',
                                _late_decoder_page('toggle_live'))
            else:
                live_btn = None
                _btn('Go to Devices', 'us-btn-secondary', _goto_devices)

        live_status = ui.label('').classes('us-micro us-muted')

        # ── Single frame ──────────────────────────────────────────────────
        with ui.row().classes('us-row w-full items-end gap-3 flex-wrap'):
            protocol = ui.select(
                ['auto'] + [p['id'] for p in decoders],
                value='auto', label='Protocol',
            ).classes('w-52 us-input').props('outlined dense')
            raw_input = ui.input(
                'Hex', placeholder='010300010001840A').classes(
                'flex-1 us-input us-mono').props('outlined dense')
            _btn('RF Sentinel v1', 'us-btn-ghost',
                 _late_decoder_page('load_rf_sample'))
            _btn('Decode', 'us-btn-secondary',
                 lambda: _decode_frame(raw_input.value, protocol.value))

        result = ui.column().classes('w-full gap-2')

        # ── CAN database ──────────────────────────────────────────────────
        with ui.column().classes('w-full gap-2'):
            with ui.row().classes('w-full items-center justify-between gap-3'):
                with ui.column().classes('gap-0.5'):
                    ui.label('CAN database').classes('us-label us-muted')
                    dbc_status = ui.label('No DBC loaded').classes(
                        'us-micro us-muted')
                _btn('Load .dbc', 'us-btn-ghost',
                     _late_decoder_page('show_dbc_upload_dialog'))

        # ── Implementations ───────────────────────────────────────────────
        def _decoder_for(proto_id):
            return protocol_manager.get_decoder(proto_id)

        def _paint_frame(decoded, proto_id, raw_hex, confidence=None):
            """One decoded frame: raw bytes beside the fields they produced."""
            result.clear()
            with result:
                decoder = _decoder_for(proto_id)
                with ui.column().classes('us-row w-full gap-3 items-start'):
                    with ui.column().classes('gap-1 w-56 shrink-0'):
                        ui.label('raw').classes('us-micro us-muted')
                        ui.label(raw_hex).classes('us-mono us-micro break-all')
                    with ui.column().classes('gap-1 flex-1 min-w-0'):
                        with ui.row().classes('items-center gap-2 flex-wrap'):
                            if decoder is not None:
                                ui.label(decoder.name).classes('us-unit')
                            ui.label(proto_id).classes('us-mono us-micro us-muted')
                            if confidence is not None:
                                ui.label(
                                    f'confidence {confidence:.0%}').classes(
                                    'us-micro us-muted')
                        for key, value in decoded.items():
                            with ui.row().classes(
                                    'items-baseline gap-3 flex-wrap'):
                                ui.label(key).classes(
                                    'us-micro us-muted w-40 shrink-0')
                                ui.label(str(value)).classes(
                                    'us-mono us-micro break-all')

        def _decode_frame(raw_hex, proto_id):
            raw_hex = (raw_hex or '').replace(' ', '').replace(':', '')
            if not raw_hex:
                ui.notify('Enter some hex bytes first', type='warning')
                return
            try:
                raw_data = bytes.fromhex(raw_hex)
            except ValueError as e:
                _decode_error(
                    f'Not valid hex: {e}',
                    'Hex must be an even number of hex digits, e.g. '
                    '010300010001840A.')
                return
            if not raw_data:
                _decode_error('No bytes to decode', 'The input was empty.')
                return

            confidence = None
            if proto_id == 'auto':
                decoder = protocol_manager.auto_detect(raw_data)
                if decoder is None:
                    _no_protocol(raw_hex, raw_data)
                    return
                proto_id = decoder.protocol_id
                scores = []
                for candidate in (protocol_manager.get_decoder(p)
                                  for p in
                                  [d['id'] for d in decoders]):
                    if candidate is not None:
                        try:
                            scores.append(candidate.can_decode(raw_data))
                        except Exception:
                            pass
                confidence = max(scores) if scores else None

            try:
                decoded = protocol_manager.decode(proto_id, raw_data)
            except Exception as e:
                _decode_error(f'{proto_id} failed to decode this frame: {e}',
                              'Try a different protocol, or auto.')
                return
            _paint_frame(decoded, proto_id, raw_hex, confidence)

        def _no_protocol(raw_hex, raw_data):
            """Auto-detect failed. Name the decoders and their scores.

            v1 showed only "No protocol detected", which leaves the user with no
            way to tell a wrong protocol from a malformed frame. Showing the
            runner-up means the next action is obvious: pick it.
            """
            result.clear()
            with result:
                with ui.column().classes('us-row w-full gap-2'):
                    ui.label('No protocol detected').classes('us-subhead')
                    ui.label(
                        f'{len(raw_data)} bytes did not match any decoder. '
                        f'Pick the closest one below, or check the bytes.'
                    ).classes('us-body us-muted')
                scored = []
                for entry in decoders:
                    decoder = protocol_manager.get_decoder(entry['id'])
                    if decoder is None:
                        continue
                    try:
                        score = decoder.can_decode(raw_data)
                    except Exception:
                        score = 0.0
                    scored.append((score, entry['id'], decoder.name))
                scored.sort(reverse=True)
                with ui.column().classes('w-full gap-1'):
                    for score, pid, name in scored[:4]:
                        with ui.row().classes(
                                'us-row w-full items-center gap-3'):
                            ui.label(name).classes('us-subhead')
                            ui.label(f'{score:.0%}').classes(
                                'us-mono us-micro us-muted')
                            _btn('Use this', 'us-btn-ghost',
                                 lambda p=pid, r=raw_hex: _decode_frame(r, p))

        def _decode_error(message, detail):
            result.clear()
            with result:
                with ui.column().classes('us-row w-full gap-2'):
                    ui.label(message).classes('us-subhead').style(
                        f"color: {STATUS['error']}")
                    ui.label(detail).classes('us-body us-muted')

        def _load_rf_sample_impl():
            dec = protocol_manager.get_decoder('rf_sentinel_bin')
            if dec is not None:
                sample_bytes = dec.encode(
                    timestamp_ms=123456,
                    channel=6,
                    predicted_class=2,
                    confidence=0.94,
                    flags={'synthetic': False, 'dma_active': True, 'anomaly_alert': True},
                    rssi_mean_dbm=-48.5,
                    rssi_std_db=3.2,
                    pkt_rate_hz=840,
                    mgmt_pct=68.5,
                    deauth_count=42,
                    inference_us=185,
                    dma_drops=0,
                    class_probs=[0.02, 0.04, 0.94],
                )
                raw_input.value = sample_bytes.hex(' ').upper()
                protocol.value = 'rf_sentinel_bin'
            else:
                raw_input.value = 'AA 55 01 01 1B 40 E2 01 00 06 02 F0 06 0C ED 40 01 48 03 C2 1A 2A 00 B9 00 00 00 05 0A F0 00 00 00 00'
                protocol.value = 'auto'
            _decode_frame(raw_input.value, protocol.value)

        # ── Live mode ─────────────────────────────────────────────────────
        _decoder_client = ui.context.client

        def _stop_live_tap():
            tok = live.get('tap_token')
            if tok is not None:
                _remove_serial_listener(tok)
                live['tap_token'] = None

        _decoder_client.on_disconnect(_stop_live_tap)

        def _toggle_live_impl():
            if selected_device is None:
                return
            live['on'] = not live['on']
            if live_btn is not None:
                live_btn.text = 'Stop live decode' if live['on'] else 'Start live decode'
            if live['on']:
                _start_live()
            else:
                _stop_live_tap()
                live_hint.text = (
                    f'Every frame from '
                    f'{selected_device.name or selected_device.port} will be decoded '
                    f'as it arrives.')
                live_status.text = 'Stopped'

        def _start_live():
            _stop_live_tap()

            async def _on_decoder_tap(dev_id="", sess_id="", data="", parsed=None):
                if not live['on'] or result.is_deleted:
                    _stop_live_tap()
                    return
                raw_bytes = getattr(data, 'raw_bytes', None)
                if raw_bytes is None:
                    raw_bytes = (
                        bytes(data) if isinstance(data, (bytes, bytearray))
                        else str(data).encode('utf-8', errors='replace')
                    )
                _decode_live_bytes(raw_bytes, repr_text=str(data))

            live['tap_token'] = _add_serial_listener(
                _on_decoder_tap,
                device_id=selected_device.id if selected_device else None,
            )
            live_hint.text = 'Decoding incoming frames in place.'
            live_status.text = 'Live'

        def _decode_live_bytes(raw_bytes: bytes, repr_text: str = ''):
            """Decode one live frame from raw_bytes."""
            live['decoded'] += 1
            hexed = raw_bytes.hex(' ').upper()
            text_label = hexed if len(raw_bytes) > 0 and any(b < 0x20 or b > 0x7E for b in raw_bytes) else (repr_text or hexed)
            decoder = protocol_manager.auto_detect(raw_bytes)
            if decoder is None:
                live['undecoded'] += 1
                live['last'] = text_label
                _paint_live(text_label, hexed, None, decoded=False)
            else:
                try:
                    decoded = protocol_manager.decode(decoder.protocol_id, raw_bytes)
                except Exception:
                    live['undecoded'] += 1
                    _paint_live(text_label, hexed, None, decoded=False)
                    return
                live['last'] = text_label
                _paint_live(text_label, hexed, decoder.protocol_id, decoded=True,
                            fields=decoded)

        def _paint_live(text, hexed, proto_id, decoded, fields=None):
            result.clear()
            with result:
                with ui.column().classes('us-row w-full gap-3 items-start'):
                    with ui.column().classes('gap-1 w-56 shrink-0'):
                        ui.label('in').classes('us-micro us-muted')
                        ui.label(text).classes('us-mono us-micro break-all')
                        ui.label(hexed).classes('us-mono us-micro us-muted')
                    with ui.column().classes('gap-1 flex-1 min-w-0'):
                        if not decoded:
                            ui.label('no protocol matched').classes(
                                'us-micro us-muted')
                            return
                        decoder = _decoder_for(proto_id)
                        if decoder is not None:
                            ui.label(decoder.name).classes('us-unit')
                        for key, value in (fields or {}).items():
                            with ui.row().classes('items-baseline gap-3'):
                                ui.label(key).classes('us-micro us-muted w-40')
                                ui.label(str(value)).classes('us-mono us-micro')

        # ── DBC ───────────────────────────────────────────────────────────
        def _show_dbc_upload_dialog_impl():
            dialog = ui.dialog()
            with dialog, ui.column().classes('us-dialog w-[560px]'):
                ui.label('Load a CAN database').classes('us-subhead')
                ui.label(
                    'Paste the contents of a .dbc file. Messages and signals '
                    'are counted once it parses.'
                ).classes('us-body us-muted')
                dbc_input = ui.textarea(
                    placeholder='BO_ 100 EngineData: 8 Vector__XXX\n'
                                ' SG_ RPM : 0|16@1+ (1,0) [0|8000] "rpm"',
                ).classes('w-full h-48 us-input us-mono').props('outlined')
                with ui.row().classes('w-full justify-end gap-2'):
                    _btn('Cancel', 'us-btn-ghost', dialog.close)
                    _btn('Load', 'us-btn-primary',
                         lambda: _load_dbc(dbc_input.value, dialog))
            dialog.open()

        async def _load_dbc(content, dialog):
            if not (content or '').strip():
                ui.notify('Paste the DBC content first', type='warning')
                return
            dialog.close()
            decoder = protocol_manager.get_decoder('can_dbc')
            if decoder is None:
                ui.notify('The CAN DBC decoder is not available', type='negative')
                return
            try:
                result = decoder.load_dbc_text(content)
            except Exception as e:
                ui.notify(f'Could not parse that DBC: {e}', type='negative')
                dbc_status.text = 'Parse failed'
                return
            if 'error' in result:
                dbc_status.text = 'Parse failed'
                ui.notify(str(result['error'])[:160], type='negative')
                return
            dbc['loaded'] = True
            dbc['messages'] = result.get('messages', 0)
            dbc['signals'] = result.get('total_signals', 0)
            dbc_status.text = (
                f"{dbc['messages']} messages · {dbc['signals']} signals")
            ui.notify(
                f"DBC loaded: {dbc['messages']} messages, "
                f"{dbc['signals']} signals", type='positive')

        _bind_decoder_page('show_dbc_upload_dialog', _show_dbc_upload_dialog_impl)
        _bind_decoder_page('toggle_live', _toggle_live_impl)
        _bind_decoder_page('load_rf_sample', _load_rf_sample_impl)

def firmware_page():
    """Firmware: compile and flash ESP32 firmware.

    Provides board selection, port selection, example/custom firmware source
    tabs, and a flash button with progress display. Calls backend modules
    directly (compile_sketch, flash_firmware) following the same pattern as
    every other page in this app.
    """
    container = ui.column().classes('w-full gap-4 p-4')

    # ── State ───────────────────────────────────────────────────────────
    board_select = None
    port_select = None
    example_select = None
    custom_path_label = None
    flash_btn = None
    progress = None
    status_label = None
    source_tabs = None
    active_source = {'tab': 'examples'}

    def _populate_boards():
        """Populate board dropdown from SUPPORTED_BOARDS + detected boards."""
        options = {}
        for b in SUPPORTED_BOARDS:
            options[b['fqbn']] = b['name']
        try:
            for d in detect_board():
                label = f"{d['name']} ({d['port']})"
                options[d['fqbn']] = label
        except Exception:
            pass
        if board_select is not None:
            board_select.options = options
            board_select.value = next(iter(options), None)

    def _populate_ports():
        """Populate port dropdown from detected USB serial ports."""
        options = {}
        try:
            import serial.tools.list_ports
            for p in serial.tools.list_ports.comports():
                label = f"{p.device}"
                if p.description:
                    label += f" — {p.description}"
                options[p.device] = label
        except Exception:
            pass
        if port_select is not None:
            port_select.options = options
            port_select.value = next(iter(options), None)

    def _populate_examples():
        """Populate example dropdown from the hardware/examples directory."""
        options = {}
        try:
            examples_dir = Path('hardware/examples')
            if examples_dir.exists():
                for protocol_dir in sorted(examples_dir.iterdir()):
                    if protocol_dir.is_dir():
                        for ino in protocol_dir.glob('*.ino'):
                            label = f"{protocol_dir.name}/{ino.stem}"
                            options[str(ino.parent)] = label
        except Exception:
            pass
        if example_select is not None:
            example_select.options = options
            example_select.value = next(iter(options), None)

    def _on_tab_change(e):
        active_source['tab'] = e.value

    async def _do_flash():
        """Compile (if needed) and flash firmware to the selected board."""
        if flash_btn is None or progress is None or status_label is None:
            return

        fqbn = board_select.value if board_select else None
        port = port_select.value if port_select else None

        if not fqbn:
            ui.notify('Select a board first', type='negative')
            return
        if not port:
            ui.notify('Select a serial port first', type='negative')
            return

        source_path = None
        is_custom_bin = False

        if active_source['tab'] == 'examples':
            if example_select is None or not example_select.value:
                ui.notify('Select an example sketch', type='negative')
                return
            source_path = example_select.value
        else:
            # Custom tab — check for a file path
            if custom_path_label is None:
                return
            raw = custom_path_label.text
            if not raw or raw == 'No file selected':
                ui.notify('Select a .ino or .bin file first', type='negative')
                return
            # Extract path from label text (format: "filename — path")
            if ' — ' in raw:
                source_path = raw.split(' — ', 1)[1]
            else:
                source_path = raw
            is_custom_bin = source_path.endswith('.bin')

        flash_btn.disable()
        progress.value = 0
        status_label.text = 'Preparing port...'

        try:
            # Auto-disconnect any active device holding the target port before flashing
            for dev in list(device_manager.get_all_devices()):
                if getattr(dev, 'port', None) == port and getattr(dev, 'status', None) in ('connected', 'streaming'):
                    await serial_reader.stop_device(dev.id)
                    if dev.session_id:
                        await session_recorder.stop_session(dev.session_id)
                        dev.session_id = None
                    await device_manager.disconnect(dev.id)
                    ui.notify(f'Disconnected {dev.name or port} before flashing', type='info')

            bin_path = None

            if is_custom_bin:
                bin_path = Path(source_path)
                status_label.text = 'Using pre-compiled binary'
                progress.value = 30
            else:
                # Compile the sketch off the event loop
                status_label.text = 'Compiling...'
                progress.value = 10
                result = await asyncio.to_thread(compile_sketch, Path(source_path), fqbn)
                if result.returncode != 0:
                    ui.notify(
                        f'Compilation failed: {result.stderr[:200]}',
                        type='negative')
                    status_label.text = 'Compilation failed'
                    progress.value = 0
                    return

                progress.value = 40
                status_label.text = 'Finding binary...'
                bin_path = find_compiled_bin(Path(source_path))
                if bin_path is None:
                    ui.notify(
                        'Compilation succeeded but no .bin found',
                        type='negative')
                    status_label.text = 'No binary found'
                    progress.value = 0
                    return

            # Flash off the event loop
            status_label.text = 'Flashing...'
            progress.value = 60
            result = await asyncio.to_thread(flash_firmware, bin_path, port)
            if result.returncode != 0:
                ui.notify(
                    f'Flash failed: {result.stderr[:200]}',
                    type='negative')
                status_label.text = 'Flash failed'
                progress.value = 0
                return

            progress.value = 100
            status_label.text = 'Flash complete!'
            ui.notify('Firmware flashed successfully', type='positive')

        except Exception as e:
            ui.notify(f'Flash error: {e}', type='negative')
            status_label.text = f'Error: {e}'
            progress.value = 0
        finally:
            if flash_btn is not None:
                flash_btn.enable()

    def _on_upload(e):
        """Handle file upload for custom firmware."""
        if custom_path_label is None:
            return
        name = e.name
        content = e.content.read()
        # Save to a temp location
        import tempfile
        tmp_dir = Path(tempfile.mkdtemp(prefix='firmware_'))
        tmp_path = tmp_dir / name
        tmp_path.write_bytes(content)
        custom_path_label.text = f"{name} — {tmp_path}"
        ui.notify(f'Loaded {name}', type='info')

    # ── Build UI ────────────────────────────────────────────────────────
    with container:
        ui.label('Firmware Flashing').classes('us-title')
        ui.label(
            'Compile and flash ESP32 firmware. Select a board, port, and '
            'firmware source, then click Flash.'
        ).classes('us-body us-muted')

        # Board selection
        with ui.column().classes('us-card w-full gap-2 !p-4'):
            ui.label('Board').classes('us-subhead')
            board_select = ui.select(
                options={},
                value=None,
                label='Select board',
            ).classes('w-full us-input').props('outlined dense')
            _populate_boards()

        # Port selection
        with ui.column().classes('us-card w-full gap-2 !p-4'):
            ui.label('Serial Port').classes('us-subhead')
            port_select = ui.select(
                options={},
                value=None,
                label='Select port',
            ).classes('w-full us-input').props('outlined dense')
            _populate_ports()
            _btn('Refresh Ports', 'us-btn-secondary', lambda: _populate_ports())

        # Firmware source tabs
        with ui.column().classes('us-card w-full gap-2 !p-4'):
            ui.label('Firmware Source').classes('us-subhead')
            source_tabs = ui.tabs().classes('w-full')
            with source_tabs:
                ui.tab('Examples')
                ui.tab('Custom')

            with ui.tab_panels(source_tabs, value='Examples').classes('w-full mt-2'):
                with ui.tab_panel('Examples'):
                    example_select = ui.select(
                        options={},
                        value=None,
                        label='Select example',
                    ).classes('w-full us-input').props('outlined dense')
                    _populate_examples()

                with ui.tab_panel('Custom'):
                    ui.label(
                        'Upload a .ino sketch (will be compiled) or a '
                        'pre-compiled .bin file.'
                    ).classes('us-micro us-muted')
                    ui.upload(
                        on_upload=_on_upload,
                        multiple=False,
                    ).classes('w-full')
                    custom_path_label = ui.label(
                        'No file selected'
                    ).classes('us-micro us-muted mt-1')

            source_tabs.on('update:model-value', _on_tab_change)

        # Flash controls
        with ui.column().classes('us-card w-full gap-2 !p-4'):
            ui.label('Flash').classes('us-subhead')
            flash_btn = _btn('Flash Firmware', 'us-btn-primary', _do_flash)
            flash_btn.classes('w-full')
            progress = ui.linear_progress(
                value=0,
                show_value=False,
            ).classes('w-full mt-2')
            status_label = ui.label('Ready').classes('us-micro us-muted mt-1')


def rebuild():
    """Rebuild the entire UI."""
    global content_container
    _refresh_status()
    if content_container:
        content_container.clear()
        with content_container:
            render_content()

def render_content():
    global content_container
    if current_tab == 'devices':
        devices_page()
    elif current_tab == 'terminal':
        terminal_page()
    elif current_tab == 'charts':
        charts_page()
    elif current_tab == 'alerts':
        alerts_page()
    elif current_tab == 'sessions':
        sessions_page()
    elif current_tab == 'session-detail':
        session_detail_page()
    elif current_tab == 'performance':
        performance_page()
    elif current_tab == 'mqtt':
        mqtt_page()
    elif current_tab == 'marketplace':
        marketplace_page()
    elif current_tab == 'decoder':
        decoder_page()
    elif current_tab == 'firmware':
        firmware_page()

def switch_tab(tab_id):
    global current_tab
    current_tab = tab_id
    rebuild()


def build_header():
    """Persistent page header: where you are, and what the system is doing.

    v1 had no header at all. The only context anywhere was the sidebar brand and
    an empty-state message, so there was no page name and no global status.
    """
    with ui.row().classes('us-header w-full items-center').style(
            'margin: 0 -24px; padding-left: 24px; padding-right: 24px'):
        with ui.column().classes('gap-1'):
            ui.label(nav_label(current_tab)).classes('us-title')
            ui.label(_TAB_SUBTITLES.get(current_tab, '')).classes('us-caption us-muted')
        with ui.row().classes('items-center gap-3'):
            _header_status()
            if current_tab in V2_PENDING:
                ui.label('Not yet v2').classes(
                    'us-micro px-2 py-1 rounded-full').style(
                    'background:rgba(176,174,165,0.10)')

def _header_status():
    """Live connection state, bound to the shared status source.

    v2 distinguishes three states, not two: registered-but-not-started devices
    are a real and common state, and collapsing them into "No devices" left the
    header contradicting the device list directly below it.

    NiceGUI has no class binding and .style() takes a plain string, not a
    callable, so the dot is a real label whose colour _refresh_status() writes
    directly. The registry is reset on every build so a page navigation cannot
    leave detached elements behind in it.
    """
    _STATUS_DOTS.clear()
    with ui.row().classes('us-status items-center gap-2'):
        dot = ui.label('●').classes('us-dot-label')
        _STATUS_DOTS.append(dot)
        ui.label().classes('us-caption').bind_text_from(
            _STATUS_SRC, 'headline')

# One line of orientation per screen. Monitor surfaces, not marketing copy.
_TAB_SUBTITLES = {
    'devices': 'Serial ports and connection state',
    'terminal': 'Live stream',
    'charts': 'Real-time telemetry',
    'alerts': 'Rule-based monitoring',
    'sessions': 'Recording and replay',
    'session-detail': 'Session detail',
    'decoder': 'I2C, SPI, CAN, Modbus decode',
    'performance': 'Packet rate, throughput, latency',
    'mqtt': 'Broker connections and pub/sub',
    'marketplace': 'Community protocol decoders',
}


def _demo_device():
    """A device-shaped stand-in for previewing screens without hardware.

    Deliberately not registered with device_manager: nothing here opens a real
    port, so this is safe to construct for a render.
    """
    return types.SimpleNamespace(
        id='demo-device', name='Demo board', port='/dev/ttyUSB0',
        baudrate=115200, board_type='ESP32', status='registered',
        auto_reconnect=True, session_id=None, serial_conn=None,
        metadata={},
    )


# Seed telemetry for the preview device, spanning several units so the
# unit-grouping on the Charts screen is visible without real hardware. Includes
# a negative value and a large one, because _fmt() and the sparkline ramp have
# to hold up for those.
_DEMO_LINES = [
    'TEMP:23.4', 'TEMP:23.9', 'TEMP:24.6', 'TEMP:24.1', 'TEMP:23.8', 'TEMP:24.9',
    'HUMIDITY:58', 'HUMIDITY:59', 'HUMIDITY:61', 'HUMIDITY:60',
    'VOLTAGE:3.28', 'VOLTAGE:3.31', 'VOLTAGE:3.29',
    'CURRENT:0.11', 'CURRENT:0.14', 'CURRENT:0.12',
    'RSSI:-58', 'RSSI:-61', 'RSSI:-59', 'RSSI:-72',
    'ERROR: sensor timeout on channel 2',
]


def _seed_demo_telemetry():
    """Feed the preview device one round of demo telemetry.

    Idempotent, and scheduled rather than awaited: the page builder is sync and
    process_line is async, so this runs as a task and the Charts screen fills in
    on its first 2s refresh.
    """

    async def feed():
        for line in _DEMO_LINES:
            await telemetry_engine.process_line('demo-device', 'demo-session', line)

    if telemetry_engine.get_all_metrics('demo-device'):
        return
    asyncio.create_task(feed())


def _seed_demo_alerts():
    """Seed rules and alert history for the preview, so the Alerts screen can be
    reviewed with the states that matter: unacknowledged, acknowledged, and each
    severity. Uses the same engine instance the page reads from, so this is real
    data rather than a mock. Idempotent.
    """
    if alert_engine.get_all_rules():
        return

    for name, metric, cond, thr, sev in [
        ('Over temperature', 'TEMP', '>', 30.0, 'critical'),
        ('Signal degraded', 'RSSI', '<', -60.0, 'warning'),
        ('Over voltage', 'VOLTAGE', '>', 3.30, 'info'),
    ]:
        alert_engine.add_rule(AlertRule(
            id=name, name=name, metric_name=metric, condition=cond,
            threshold=thr, cooldown=0, severity=sev))

    async def feed():
        for m in [Metric(name='TEMP', value=31.2),
                  Metric(name='RSSI', value=-64.0),
                  Metric(name='VOLTAGE', value=3.28),
                  Metric(name='TEMP', value=32.4),
                  Metric(name='RSSI', value=-71.0),
                  Metric(name='TEMP', value=30.8),
                  Metric(name='VOLTAGE', value=3.35),
                  Metric(name='RSSI', value=-66.0),
                  Metric(name='TEMP', value=33.1)]:
            await alert_engine.evaluate('demo-device', 'demo-session', m)
        # Acknowledge a couple so the queue renders both states.
        for a in alert_engine.get_alert_history()[2:4]:
            alert_engine.acknowledge_alert(a['id'])

    asyncio.create_task(feed())


def _seed_demo_session():
    """Record a real session into the real recorder, for previewing the replay.

    Uses session_recorder's own API and telemetry_engine.process_line, so what
    the detail screen loads is exactly what a genuine capture produces -- same
    keys, same shapes, same disk round trip. A hand-built dict would prove
    nothing about the screen.

    Runs on a private thread with its own event loop, because the page is built
    inside NiceGUI's already-running loop and a nested run_until_complete
    raises "Cannot run the event loop while another loop is running".

    Idempotent: does nothing if any session already exists.
    """
    if session_recorder.list_sessions():
        return

    import concurrent.futures

    sid = 'demo0session'
    samples = [
        'TEMP:22.4', 'HUMIDITY:44.1', 'RSSI:-58', 'VOLTAGE:3.31',
        'TEMP:22.9', 'RSSI:-61', 'ERROR: sensor timeout on bus 2',
        'TEMP:23.4', 'HUMIDITY:45.0', 'VOLTAGE:3.29',
        'TEMP:24.1', 'WARN: retrying read', 'RSSI:-64',
        'TEMP:25.2', 'HUMIDITY:46.3', 'VOLTAGE:3.34',
        'TEMP:26.0', 'RSSI:-67', 'TEMP:27.3',
        'HUMIDITY:47.8', 'ERROR: checksum mismatch frame 0x1A',
        'TEMP:28.1', 'RSSI:-70', 'VOLTAGE:3.36', 'TEMP:29.4',
    ]

    def _record():
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(session_recorder.start_session(
                sid, device_id='demo-device',
                name='Bench run — thermal sweep'))
            for line in samples:
                loop.run_until_complete(session_recorder.record_packet(
                    sid, {'data': line, 'level': (
                        'error' if 'ERROR' in line else
                        'warn' if 'WARN' in line else 'info')}))
                parsed = loop.run_until_complete(
                    telemetry_engine.process_line('demo-device', sid, line))
                # record_metric has no caller anywhere in the product, so a
                # recorded session has always had an empty metric list. Record
                # them here, from the real parse, rather than re-parsing.
                for metric in getattr(parsed, 'metrics', None) or []:
                    loop.run_until_complete(session_recorder.record_metric(
                        sid, {'name': metric.name, 'value': metric.value,
                              'unit': metric.unit,
                              'timestamp': metric.timestamp.isoformat()}))
            loop.run_until_complete(session_recorder.record_event(
                sid, {'type': 'error', 'message': 'bus 2 timeout'}))
            loop.run_until_complete(session_recorder.stop_session(sid))
        finally:
            loop.close()

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_record).result(timeout=15)
    except Exception:
        logger.exception('demo session seed failed')


def _seed_demo_performance():
    """Fill the performance tracker's history so the screen has a shape.

    `_snapshot_loop` appends one snapshot every 5s from live traffic, so a
    freshly started app has an empty history and the Performance screen would
    render as a first-run empty state. A screenshot of that is not a
    screenshot of the feature, and an empty analytics page is a poor first
    impression of a screen that works.

    60 snapshots -- 5 minutes at the tracker's own cadence -- written straight
    in rather than generated over time, so a screenshot does not have to wait
    five minutes for the page to fill. The shape is deliberate: a slow rise, a
    latency spike, then recovery, so the spike handling and the trend glyphs
    have something real to show.

    Seeded with a fixed RNG so the screenshot is byte-reproducible.
    """
    import random

    from app.core.performance_tracker import performance_tracker as _tracker

    rng = random.Random(20260929)
    base_pps, base_latency = 480.0, 4.2
    history = []
    for i in range(60):
        phase = i / 59.0
        pps = base_pps * (0.55 + 0.75 * min(phase * 1.4, 1.0))
        spike = 0.62 < phase < 0.78
        if spike:
            pps *= 1.45
        latency = base_latency + (0.9 if spike else 0.0) + rng.uniform(-0.4, 0.4)
        history.append({
            "timestamp": (datetime.now() - timedelta(
                seconds=(59 - i) * 5)).isoformat(),
            "connected_devices": 2 if phase < 0.9 else 1,
            "total_bytes": int(i * 1_900 * rng.uniform(0.9, 1.1)),
            "total_packets": int(i * 240 * rng.uniform(0.9, 1.1)),
            "total_errors": 0 if phase < 0.62 else 2,
            "current_packet_rate": round(max(pps, 0.0), 2),
            "current_throughput": round(max(pps, 0.0) * rng.uniform(28, 34), 2),
            "avg_latency_ms": round(max(latency, 0.1), 2),
        })
    _tracker._global_history = history

    # The tiles, the latency histogram and the per-device section all read
    # _device_perf, not the global history. Seeding only the history left every
    # one of them showing zero or "no data", which made the first screenshot
    # look like a half-built screen.
    #
    # Two devices with a real shape each: the primary board carries the
    # latency spike seen in the history above, the second is quieter and
    # accumulates the errors, so per-device comparison has something to
    # compare. Latency is capped at 100 samples because that is the tracker's
    # own cap, so the histogram and the p99 caption describe real data.
    now = datetime.now()
    for dev_id, name, pps, latency_base, errors, drop_at in [
        ('demo-device', 'Demo board (USB-serial)', 430.0, 3.9, 0, None),
        ('demo-device-2', 'Bench rig (CAN)', 96.0, 6.4, 2, 0.55),
    ]:
        perf = _tracker._device_perf.get(dev_id)
        if perf is None:
            from app.core.performance_tracker import DevicePerformance
            perf = DevicePerformance(device_id=dev_id, device_name=name)
            _tracker._device_perf[dev_id] = perf
        perf.device_name = name
        perf.connected_at = now - timedelta(minutes=47)
        perf.disconnected_at = (
            (now - timedelta(minutes=2)) if drop_at else None)
        perf.total_packets = int(pps * 2800)
        perf.total_bytes = int(pps * 2800 * rng.uniform(26, 32))
        perf.error_count = errors
        perf.checksum_errors = 1 if errors else 0
        # current_packet_rate and current_throughput are read-only properties
        # derived from the window counters over elapsed time, so they are set
        # by seeding those counters -- assigning to the properties raises.
        # A 10s window is what the tracker uses in production, so the seeded
        # counters are pps * 10 and the elapsed time is a real 10s.
        perf._window_start = time.time() - 10.0
        perf._window_packets = int(pps * 10)
        perf._window_bytes = int(pps * 10 * rng.uniform(26, 32))

        # 100 latency samples, matching the tracker's cap. The second device
        # runs hot and gets a tail of slow samples, so p95/p99 separate the
        # two boards rather than both reading the same.
        latencies = []
        for k in range(100):
            value = latency_base + rng.uniform(-0.5, 0.5)
            if drop_at and k / 100.0 > drop_at:
                value += 3.2 + rng.uniform(0, 1.4)
            latencies.append(round(max(value, 0.2), 2))
        perf.latencies = latencies



@ui.page('/')
@ui.page('/smoke/{tab}')
def main_page(tab: str = 'devices', with_device: bool = False):
    """Build the shell.

    The /smoke/<tab> route exists so smoke_pages.py can boot every screen over
    real HTTP. v1 had no way to reach a screen without clicking to it, which is
    how the Terminal and Decoder both sat broken in the repo: each raised
    UnboundLocalError on construction and the only evidence was a server log.

    `with_device` binds a device without opening a real port, so the
    device-scoped screens can be rendered and reviewed without hardware. The
    screens that need one build a completely different tree, and reviewing only
    the no-device path would miss most of their code.
    """
    global content_container, current_tab, selected_device, selected_session

    # 'session-detail' is reached by choosing a session, not from the rail, so it
    # is not in NAV_TAB_IDS. Allow it explicitly or the smoke route can never
    # reach the one screen that most needed testing.
    if tab in NAV_TAB_IDS or tab == 'session-detail':
        current_tab = tab

    if with_device and selected_device is None:
        selected_device = _demo_device()
        _seed_demo_telemetry()
    if with_device and tab == 'alerts':
        _seed_demo_alerts()
    if with_device and tab in ('sessions', 'session-detail'):
        _seed_demo_session()
        if tab == 'session-detail' and selected_session is None:
            sessions = get_sessions()
            if sessions:
                selected_session = sessions[0]
    if with_device and tab == 'performance':
        _seed_demo_performance()

    # v2 design system: tokens + Inter/JetBrains Mono. Must run before any
    # screen is built so the first paint is already themed.
    # The Quasar palette re-point inside inject_theme_css() is authoritative;
    # setting primary here would reintroduce the blue that --q-primary now
    # deliberately holds neutral ink instead.
    inject_theme_css(ui)

    # Background data refresh
    async def bg_refresh():
        while True:
            await asyncio.sleep(3)

    asyncio.create_task(bg_refresh())

    # Alert notifications.
    #
    # The alert engine calls this from its own background loop, not from a page
    # build, so there is no slot and ui.notify() would raise. The user would
    # never see the alert -- and an alert that fires silently is the one failure
    # this whole screen exists to prevent. Push to the client captured here.
    _client = ui.context.client

    async def on_alert(alert):
        _notify(_client, f"🚨 {alert.get('message', '')}",
                type='warning', timeout=5000)

    alert_engine.register_callback(on_alert)

    # Build layout
    build_sidebar()

    # Content area. v1 capped this at max-width 1000px, which left Monitor
    # surfaces (terminal, charts) stranded on a narrow column in the middle of a
    # wide monitor. The cap is raised to 1600px: dense screens can breathe, and
    # text screens stay readable. Padding is restored here because the header and
    # page need the inset that v1 got from the container's own p-6.
    content_container = ui.column().classes('w-full').style(
        'max-width: 1600px; margin: 0 auto; padding: 0 24px 32px 24px')
    with content_container:
        build_header()
        render_content()

    # Keep the header and rail honest without a full rebuild. 2s is fast enough
    # to feel live and cheap enough to ignore; the labels it drives are all
    # small text nodes, so this is not a repaint of the page.
    ui.timer(2.0, _refresh_status)


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        # v1 shipped title '🐴 UARTScope Pro' and an emoji favicon.
        title='UARTScope Pro',
        port=3000,
        host='0.0.0.0',
        dark=True,
        reload=False,
        show=False,
    )
