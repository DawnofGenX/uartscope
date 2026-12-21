# Changelog

All notable changes to UARTScope Pro are recorded here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.3.0] - 2026-12-20

### Added — Linear Obsidian + Geist Mono design system

- **`uartscope_theme.py` rewritten around the Linear Obsidian palette** (`#08090a` canvas -> `#0f1011` panel -> `#191a1b` elevated -> `#23252a` overlay, single indigo accent `#5e6ad2`, Geist Mono for telemetry and micro labels). Contrast is computed, not eyeballed: every text pair lives in `CONTRAST_AUDIT`, and `python3 -m uartscope_theme --audit` prints the measured WCAG ratio and exits `0` only when all 22 pairs hold (a `DRIFT` line fails the audit).
- **`test_theme_audit.py`** pins the audit CLI, the 22-pair contract and the token wiring.

### Added — RF Sentinel wire v2 and a stateful 34-byte stream reassembler

- **Wire contract v2** (`protocol_decoder.py`): `byte[30]` is the RF baseband noise floor (`int8_t` dBm, `noise_floor_dbm`), `byte[31]` is the ADC1 DMA AC RMS (`uint8_t`, `adc_rms`), and `flags` bit 3 is `RF_FLAG_EMPTY_WINDOW`. CRC-16/CCITT-FALSE is verified over `bytes[2..31]`.
- **`decode_stream(buf)`** scans for the `0xAA 0x55 0x01 0x01 0x1B` sync, keeps a per-device bytearray, and extracts every complete 34-byte frame from coalesced bursts or split writes without dropping an embedded `0x0A`/whitespace-only binary frame. CRC mismatches are counted and surfaced; `decode()` no longer assumes one buffer == one frame.
- **`TelemetryEngine`** formats RF Sentinel frames from raw bytes (not decoded text), and records `raw_hex` + summary on session packets.

### Added — live serial streaming and device configuration

- **Serial pub/sub** (`serial_reader.py`): `add_listener(cb)` / `remove_listener(cb)` broadcast `(device_id, session_id, SerialData)` to subscribers; frames are counted by real byte length, not UTF-8 string length, and a disconnect sets an error and tracks the timeout.
- **UI tap and fan-out** (`desktop_app.py`): `_add_serial_listener` / `_dispatch_serial_tap` let Terminal and Decoder subscribe to a running device stream without restarting `serial_reader.start_device()`; `_resolve_selected_device` auto-selects a streaming or connected device; a follow-scroll event (`follow-change`) is dispatched (`uartscope_follow.py`).
- **Device configuration:** `PATCH /api/devices/{device_id}` updates baudrate/protocol/name and persists to the database; `device_manager.update_device` is the in-memory call. The detected-port row now offers Baud and Protocol selectors before **Add**, and Devices gained Configure / Disconnect / Delete / Preset actions.
- **No-trailing-slash routes** (`GET /api/devices`, `GET /api/sessions`, `GET /api/export/.../metrics`) are served directly instead of returning 307 redirects; device stats count `streaming` as connected.

### Fixed

- Crash fixes across Alerts, Charts, Decoder, MQTT, Sessions, Export and Firmware paths (including `_get_session_data_sync`, parsed-summary formatting and the manual-port dialog).
- CSV export reads `name` / `timestamp` keys emitted by the session recorder and falls back to `metric_name` / `ts`.
- **Flash offsets:** ESP32 app flash offset corrected from `0x1000` to the standard `0x10000` (`0x0` for merged images and esp32c3/s3/c6 boards); `arduino-cli compile --export-binaries` and recursive `.bin` discovery (`find_compiled_bin`) so the exported binary is actually found.
- `rf_sentinel` tests, compiler, flasher and e2e tests updated to the new wire bytes/offset; **`test_adversarial_breaks.py`** adds 13 regressions for coalesced/split bursts, CRC error counting, pub/sub listeners, timeout handling, PATCH, CSV keys and offsets.

Verified: `pytest backend/tests` -> **336 passed**; `uartscope_theme --audit` exit 0; ESP32 host tests exit 0. Live ESP32 flash/probe on `/dev/ttyUSB0` still needs the physical board.

## [2.2.2] - 2026-11-01

### Fixed

- **The Windows `.exe` had never worked: it re-launched itself instead of serving.** The release
  workflow ran `pyinstaller --onefile --name uartscope --clean launch.py`, which ignores
  `uartscope.spec`, so the bundle contained `launch.py` and nothing else — no `desktop_app.py`, no
  `backend/`, no `registry/`. Worse, `launch.py` starts the API with
  `Popen([sys.executable, "-m", "uvicorn", ...])`, and in a frozen build `sys.executable` *is the
  executable*, so the child ran the launcher again: running the v2.2.1 binary produced **3,194
  `uartscope.exe` processes** and never bound a port. Every release that attached a binary shipped
  this; nothing caught it because no step had ever executed the artifact.

  Fixed in three places, because the defect lived in three:
  - `run_desktop.py` is the packaged entry point and serves both surfaces from **one process**: the
    real `app.main:app` on :8080 in a daemon thread (uvicorn skips signal handlers off the main
    thread), and the NiceGUI UI on :3000 by executing `desktop_app.py` as `__main__`.
  - `launch.py` hands a frozen build to `run_desktop.py` rather than spawning, so even a hand-built
    `pyinstaller launch.py` cannot fork.
  - `uartscope.spec` is now the build definition CI uses (`pyinstaller --clean uartscope.spec`):
    `backend/` is on `pathex` so `app` is analyzed and frozen as code, `collect_submodules('app')`
    covers every route module, NiceGUI's assets are collected, and `desktop_app.py`,
    `uartscope_theme.py`, `uartscope_follow.py`, `registry/` and `hardware/examples/` ship as data.
  - **CI now starts the built `.exe`** and requires `http://127.0.0.1:3000/` and
    `http://127.0.0.1:8080/api/health` to answer, failing if more than three `uartscope.exe`
    processes exist. A binary that does not run cannot be attached to a release.
  - `test_packaged_entry.py` pins the bootstrap on Linux: frozen means no subprocess at all, the
    API thread answers a real `/api/health`, and the spec and the CI step are checked against each
    other so the build cannot drift back to a `.py`.
- **A taken API port no longer half-kills the packaged app.** :8080 is also llama.cpp's default, so
  a machine running `llama-server --port 8080` had uvicorn raise *after* the app's lifespan ran —
  which shut down the shared singletons ("MQTT manager shut down") while the UI kept serving. The
  port is now checked before anything starts: the API is skipped with a warning, the desktop UI is
  unaffected, and `UARTSCOPE_API_PORT` moves it. Found by running the packaged build on this
  machine, not by reading the code.
- **The dependency lock could not be installed on Windows at all.** `requirements.lock` was
  compiled as a *Linux* resolution and pinned `uvloop`, which refuses to build on Windows
  (`RuntimeError: uvloop does not support Windows at the moment`), so `pip install -r
  requirements.lock` on `windows-latest` aborted before installing anything — and the build step
  ran on one line with `;`, so the step's exit code came from the *next* command and stayed green.
  The Windows build therefore ran `pyinstaller` with no dependencies installed, which is why the
  .exe missing `uvicorn` in the traceback above was 9.8 MB instead of ~40 MB. Both locks are now
  universal resolutions (`--universal`), emitting `uvloop ... ; sys_platform != 'win32'` and
  `colorama ... ; sys_platform == 'win32'`, and the install step fails loudly.
- **CI now also fails when the bundle is missing a hidden import.** PyInstaller prints
  `ERROR: Hidden import 'x' not found` and still exits 0, so a bundle that cannot start built
  successfully. The build step captures the log and refuses to continue if any hidden import the
  spec asked for is absent.
- **`workflow_dispatch` runs the Windows build too,** so the artifact gate can be exercised without
  cutting a release. A gate that only fires once per release is a gate nobody iterates on.
- **The v2.2.1 Windows asset was removed from its release page.** It is the binary described above;
  leaving it downloadable would have been shipping a fork bomb.

## [2.2.1] - 2026-11-01

### Security

- **The plugin marketplace now enforces capabilities, not just shape.** Validation used to check
  only that a module exposed one concrete `ProtocolDecoder`; the code inside it could do anything.
  `backend/app/core/plugin_policy.py` now parses the source and refuses, **before it is compiled**,
  any plugin whose imports are not on an allowlist of pure-computation modules — `os`, `sys`,
  `socket`, `subprocess`, `pathlib`, `pickle`, `importlib`, `ctypes`, `threading` and everything
  else outside the list are refused with a line number — along with `eval`, `exec`, `compile`,
  `open`, `getattr`, `globals`, `__import__`, relative imports, attribute access to
  `__class__` / `__globals__` / `__subclasses__`-shaped names, and string literals spelling the
  same escapes. `app.` is reachable only at `app.core.protocol_decoder`, so the allowlist cannot
  be walked into `app.core.tool_manager`. Because the check runs before `exec`, a refused plugin
  never runs its import-time code — `test_plugin_policy.py` proves that with a file marker.
- **Manifest digests are enforced and durable.** `registry/registry.json` pins a SHA-256 per
  module; bytes that do not match the pin are never imported. The digest is recorded on the
  install and re-checked by `restore_installed()`, so a plugin file swapped on disk **after**
  install is dropped at startup instead of being loaded into the live decode path.
- **Stated limits, in the module, the README and the FAQ:** this is a seatbelt, not a sandbox.
  `while True: pass` still hangs the decode path, because a real boundary would be a process hop
  on the per-frame call — the one place a serial monitor cannot afford it. The docs no longer say
  only "read the source first"; they say what is enforced and what is not.

### Removed

- **`frontend/` is gone** — 39 tracked files of a v1 React/Vite prototype that no launcher,
  Dockerfile, CI job or Python module referenced. The README's "parked prototype" note and the
  `node_modules` ignore entries went with it, so the repo is now Python-only, which is what the
  README had already claimed. Recoverable from history: it is present in `6654e44`.

### Fixed

- **Firmware flashing could never work: the argv was unexecutable.** `flash_firmware` built
  `["-m", "esptool", …]`, so `subprocess.run` tried to exec a binary literally named `-m` and
  raised `FileNotFoundError: '-m'`. The v2.2.0 headline feature was dead on arrival, and the
  mocked tests never executed the argv so nothing caught it. esptool is now resolved with
  `shutil.which("esptool")` and falls back to `[sys.executable, "-m", "esptool"]`; the flash and
  compile paths both carry a timeout, and both routes turn a hung toolchain into a 500 rather
  than a request that never returns.
- **The firmware verification was mocks all the way down.** `test_firmware_flash_e2e.py` now puts
  real stub `esptool` / `arduino-cli` executables on `PATH` (files in a temp bin dir, not
  monkeypatched `subprocess`), drives the production code, and asserts the exact argv that was
  exec'd plus success, failure-with-stderr, and hang-as-timeout at both the function and API
  level. No hardware is involved: the flasher passes the serial port string through and never
  opens it.

- **Neither Docker image could start.** Both Dockerfiles used `COPY backend/ app/`, which copies
  the *contents* of `backend/` into `./app/`, leaving the real package at `/app/app/app`. The
  backend image died with `Error loading ASGI app. Could not import module "app.main"` and the
  desktop image with `ModuleNotFoundError: No module named 'app.core'` — before either bound a
  port. The layout is now preserved (`COPY backend/ backend/`, and `uvicorn --app-dir backend`),
  and `Dockerfile.desktop` also copies the root-level `uartscope_follow.py` / `uartscope_theme.py`
  that `desktop_app.py` imports plus `registry/` and `hardware/examples/`, which the plugin
  marketplace and firmware screens read at runtime.
- **CI built the images but never ran them,** which is why a completely non-functional image could
  report `docker: success`. The docker job now starts both images and probes them: `/docs` plus
  `/api/plugins` (which fails if `registry/` is missing) for the backend, and `/` for the desktop.

  Verified by running both images locally: backend `/docs` 200 with the registry warning gone and
  `/api/plugins` returning `lin_ldf`, desktop `/` 200 with `<title>UARTScope Pro</title>`.
- **A fresh clone could install a dependency tree nobody had tested — and the Docker
  images were missing a declared dependency.** The repo carried two hand-maintained
  manifests that disagreed: `backend/pyproject.toml` declared `esptool>=4.7` (the
  firmware-flashing feature) while `backend/requirements.txt` did not, and both
  Dockerfiles installed only `requirements.txt`. So the images shipped without the
  dependency the v2.2.0 headline feature needs, and every `>=` range resolved to
  "whatever is latest today" — CI tested one tree, a user got another.

  `requirements.txt` is gone. `backend/requirements.lock` (runtime) and
  `backend/requirements-dev.lock` (adds pytest, pytest-asyncio, pytest-httpx) are
  generated from `pyproject.toml` by `uv pip compile` and pin all 67/73 packages
  exactly. CI, both Dockerfiles and the README quick start all install from a lock;
  CI installs the package with `--no-deps` so the lock remains the only source of
  versions.

  Verified, not assumed: a clean virtualenv built from the runtime lock passes the
  full suite (247 tests at that commit; 299 now), and so does the same environment
  with the dev lock installed on top.

## [2.2.0] — 2026-10-07

### Added

- **Firmware flashing, end to end.** UARTScope can now compile and flash
  ESP32 firmware without leaving the app. The first release of this project
  could only watch bytes a board already sent; now it can put a board into the
  state you want to watch.

  - **Board detection** maps USB VID/PID pairs to arduino-cli FQBNs for common
    ESP32 boards, so a plugged-in board is recognised rather than guessed. A
    dropdown override covers anything the map misses.
  - **Toolchain bootstrap**: `arduino-cli` and `esptool` install themselves on
    first use (cached under `~/.uartscope/tools/`), and the ESP32 core installs
    on first compile. No manual toolchain setup.
  - **Compile + flash pipeline**: `POST /api/firmware/compile` and
    `POST /api/firmware/flash`, with `GET /api/firmware/boards` and
    `GET /api/firmware/examples` for discovery. The desktop app gains a
    Firmware tab for board, port and file selection.
  - **Five example sketches** in `hardware/examples/`, one per protocol the
    app decodes: `uart_echo`, `i2c_scanner`, `spi_loopback`, `can_sender`,
    `modbus_slave`. Each is a worked example of the traffic its decoder
    handles, so the demo works out of the box on hardware you already own.

### Fixed

- **Every screen was dead in CI before the first firmware commit shipped.**
  The Firmware tab's nav entry referenced an icon name that did not exist in
  `uartscope_theme.ICONS`. Because `build_sidebar()` renders on every page,
  the `KeyError` 500'd all 13 screens — while the app still answered `/`
  health checks with 200, so nothing upstream looked broken until CI booted
  the real app and walked every page. The icon was added and two permanent
  guards landed with it:
  - `check_nav_icons.py` validates every `NAV_ITEMS` icon against `ICONS` at
    build time, wired into the static-checks CI step, where the failure names
    the offending line instead of surfacing as a wall of 500s.
  - `smoke_pages.py` now derives its page list from `NAV_ITEMS` via `ast`
    parsing. Adding a nav item can no longer silently skip its own screen
    coverage — the previous hardcoded list is exactly how a broken screen kept
    passing smoke tests.

## [2.1.0] — 2026-10-05

### Added

- **A FAQ.** `docs/FAQ.md` covers finding a serial port, 8E1 sensors, which
  framing a protocol needs, why a plugin install was refused, why a metric has
  no unit, and the bugs this project has already shipped once. Every falsifiable
  claim in it is checked against the code.

- **Real-hardware acceptance tests.** `hardware/esp32_acceptance/` contains
  firmware that emits the exact byte patterns this project has mishandled — a
  frame containing `0x0A`, a gap-delimited frame with no terminator, and a
  frame containing invalid UTF-8 — with CRCs computed on-device, so no sensors
  are needed. `e2e_check.py` boots the backend on a real port, registers a
  device through the same endpoints the UI uses, and reads telemetry, sessions,
  exports, alerts, performance and the websocket back out: 19 checks.

- **CI now fails if the serial tests stop running.** The hardware tests use a
  pty, which is a real character device needing no adapter and no root, so they
  execute on a hosted runner. Without a gate, a skip guard added for "no serial
  hardware in CI" would turn the only tests covering the reader into silent
  no-ops — which is how the bugs above reached a fully green suite.

- **A real plugin marketplace.** The Marketplace screen rendered a hardcoded
  list of six plugins with invented download counts, and its Install button
  slept for a second, set a flag, and asked you to restart. Nothing was
  downloaded and no decoder was ever registered.

  It now installs real decoders. `registry/registry.json` is a manifest of
  installable plugins and ships three: LIN (LDF), J1939 and DALI. Installing
  validates the module, requires a real `ProtocolDecoder` subclass, refuses any
  id that would shadow a built-in, copies the file into the install directory,
  records the install, and registers the decoder with the live decoder table so
  it is usable immediately. Uninstall reverses all of it. Installs survive a
  restart.

  The API mirrors the UI: `GET /api/plugins`, `POST /api/plugins/{id}/install`,
  `POST /api/plugins/{id}/uninstall`, `GET /api/plugins/installed`,
  `POST /api/plugins/{id}/decode`, and `POST /api/plugins/refresh`.

  **Installing a plugin executes third-party Python in the app process with no
  sandbox.** Validation keeps the plugin honest about shape, not about intent —
  a valid plugin can still do whatever its code does. This is stated on the
  Marketplace screen rather than buried.

- **A registry you can host yourself.** `UARTSCOPE_PLUGIN_REGISTRY` accepts a
  URL or a path. The bundled manifest is the default, so the marketplace works
  with no configuration.

- **`GET /api/export/session/{id}/bundle`.** The `.uartscope` shareable capture
  format could only be produced by the desktop UI, which assembled the zip in
  memory from page state. A script or a second client had no way to export one.
  The zip assembly now lives in `session_bundle.py` and both the UI and the API
  call it, so the format is defined once.

  Reading a bundle back recovers numeric types that the CSV round trip would
  otherwise flatten to strings, and CSV values are quoted properly, so a metric
  containing a comma no longer splits into two columns.

### Changed

- **Framing is now chosen per device protocol.** Text protocols keep
  newline framing; `modbus_rtu`, `can`, `can_dbc`, `i2c` and `spi` are framed
  on the 3.5-character silent gap, derived from the device's own line settings
  so a 9600 8E1 sensor frames at roughly 4 ms rather than at a hardcoded
  second. A single global rule does not work: gap framing merged a burst of
  text lines into one delivery, which would have broken every text device.

  **This makes the device protocol load-bearing.** A board speaking Modbus
  must be configured as `modbus_rtu`; configured as `serial` it stays
  line-framed and frames are split. There is no reliable automatic detection
  at the framing layer, so it is an explicit choice.

- **Devices can express a real RS-485 configuration.** `parity` (`N`/`E`/`O`/
  `M`/`S`) and `stopbits` (`1`/`1.5`/`2`) are settable per device and validated
  against pyserial's real values. Previously every port opened 8N1, so a Modbus
  sensor at 9600 8E1 could not be expressed at all and every frame failed CRC.
  They are stored in the existing `metadata_json` column rather than as new
  columns, because the project calls `create_all` with no migration framework
  and a new column would break existing databases. Defaults are unchanged, so
  existing devices still open 8N1.

- **Performance and MQTT rebuilt to v2.** These were the last two screens on
  the v1 treatment, and both were quietly broken in the same way: each rebuilt
  its entire UI every 3 seconds without clearing the container, so the page
  grew without bound for as long as it was open. Both now clear and explicitly
  re-enter their container, matching every other screen, and a contract test
  guards that.

  Performance v1 never called `get_history()`, so the tracker kept a full hour
  of packet-rate, throughput and latency snapshots that nothing displayed. v2
  surfaces it: stat tiles carry a sparkline and a trend, a selectable
  1m/5m/15m/all window plots the real history, the latency distribution gains
  p50/p95/p99 markers, and per-device rows carry sparklines. The window caption
  states how many samples are on screen and warns when density has flattened
  the block ramp.

  MQTT keeps every capability it had — broker management, subscriptions,
  publish, history — with subscriptions grouped by the connection carrying them
  and history filterable by connection and topic, pausable, with a
  jump-to-newest follow mode. Nothing that worked was removed.

  `V2_PENDING` is now empty, so no screen carries a "Not yet v2" marker.

### Fixed

- **The Terminal screen could not receive a single byte from real hardware.**
  `SerialReader` calls the data callback with three arguments; the Terminal
  screen's callback accepted one. The `TypeError` was raised on the first real
  line and swallowed by the read loop's broad handler, so the screen only ever
  worked on seeded demo data.

- **A crashed reader bricked its device permanently.** `_read_tasks` was only
  ever popped by `stop_device()`, so once a reader task died every later start
  was a silent no-op that only logged a warning — and the heartbeat's
  auto-reconnect calls `connect()`, never `start_device()`, so it could not
  clear it. Unplug a board once and it stayed dead until restart.
  `start_device` now takes over a dead task and logs at ERROR with the device
  name and port.

- **Binary protocols could not decode a single real frame.** The reader decoded
  with `errors="replace"` before anything downstream saw the bytes, so any byte
  outside UTF-8 became U+FFFD. A Modbus RTU response containing `0xFF 0x9C`
  reached the decoder as two replacement characters and produced
  plausible-looking but wrong data — and still passed a CRC check. Lines are
  now `SerialData`, a `str` subclass carrying `raw_bytes` and `decode_error`,
  so existing consumers are unchanged and decoders get exact bytes.

- **Frames containing `0x0A` were split in two.** `readline()` terminates on
  `0x0A`/`0x0D`, and a Modbus payload can legally contain either — a register
  value of 10 is `0x000A`. Measured: a frame whose value was `0x000A` arrived
  as two chunks, so the decoder received a truncated frame plus trailing CRC. A
  real RS-485 master also sends no terminator at all, only a 3.5-character
  pause, so newline framing could not deliver a Modbus response correctly even
  when the payload held no newline byte.

- **Alerts never fired for a device connected over serial.** `app/main.py`
  called `alert_engine.evaluate()` in exactly one place — the MQTT callback —
  so the serial path broadcast metrics and recorded packets while no rule was
  ever checked. A rule created through the REST API looked correctly
  configured and reported `trigger_count: 0` forever. Session metrics had the
  same gap: `record_metric()` was called by the desktop app but not the API, so
  every API-recorded session had an empty metric list and the session Metrics
  tab was blank. Both now use the metrics the line actually produced, with
  their real units.

- **`POST /api/protocols/encode` returned 500 for an integer `can_id`.**
  `CANDecoder.encode` parsed the id with a base of 16 unconditionally, so
  `{"can_id": 256}` raised `TypeError: int() can't convert non-string with
  explicit base` while `"0x100"` worked — the more natural JSON input was the
  one that failed. `DBCDecoder.encode` had a related guard that protected only
  the string path and let the same unguarded call through for an int. Both
  accept hex strings, decimal strings and ints now. This is the "generic CAN
  encode returns HTTP 500" loose end carried since v2.0.1.

- **Plugin installs were lost on restart.** `PluginRegistry` wrote its state
  file but never read it, so a new instance reported nothing installed even
  though the record was on disk. The Marketplace screen showed an empty
  Installed list after a restart. State is now loaded on construction;
  registering the decoders still happens only at startup, where a missing or
  invalid file can be handled.

### Removed

- **The plugin-install interlock did not exist.** The config comment stated
  that installing a plugin "stays off unless the operator turns it on
  deliberately" — but the default was `True`, **no code read the setting**, and
  the install route had no gate at all. Installing a plugin runs third-party
  Python in the application process via `exec()` with no sandbox, so remote
  code execution was on by default while the configuration looked like the
  control for it.

  The default is now `False` and the gate is enforced inside
  `PluginRegistry.install()` — the point every caller shares. Gating only the
  HTTP route, which is what the first fix did, left the shipped PyInstaller
  Windows executable able to install plugins with the setting off: the desktop
  app calls `install()` directly and never touches HTTP. `test_plugin_install_gate.py`
  pins both paths, including that a refused install writes nothing to disk.

- **Four config keys that never did anything.** `host`, `port`,
  `telemetry_buffer_size` and `alert_check_interval` were declared with
  explanatory comments and had zero readers anywhere in the codebase. Setting
  them changed nothing. They are deleted rather than left to look functional,
  because a comment describing behaviour the code does not implement is itself
  the defect. `default_baudrate` is still unwired (`DeviceCreate` hardcodes
  `115200`) and now says so plainly instead of implying otherwise.

- **My own environment.** 23 files carried a `.venv-v2` interpreter path in
  their `Run:` docstrings that only ever existed on one machine, and the README
  advertised WSL-specific instructions. Both are gone; the FAQ covers Linux,
  macOS and Windows instead.

- **Invented download counts.** The catalog served no telemetry, so the numbers
  were fiction. A manifest entry may not carry a `downloads` field, and a test
  enforces it.

- **The long-form documentation tree.** `docs/` loses its twelve markdown files:
  the tutorial, five how-to guides, three reference documents, two
  explanations, and the screenshot notes. The guides were written for v2.0.1 and
  verified against that release; they are recoverable from the `v2.0.1` tag if
  they are wanted back. The eleven screenshots in `docs/images/` are kept, and
  the README's link to them still works.

  The README pointed at nine of these files. Rather than leave every one a 404,
  its Documentation section now says what remains in the README and where the
  rest can be found. `CHANGELOG.md`, `README.md` and `backend/README.md` are
  unaffected.

## [2.0.1] — 2026-09-28

A quiet device no longer kills its own stream, and four other notifications that
had been failing silently are now visible. The README is replaced and a
documentation tree is added.

### Fixed

- **A device with nothing to say killed the Terminal stream.** The read loop
  used a 1-second timeout inside a `try` whose handler caught `Exception`, and
  `asyncio.TimeoutError` is a subclass of `Exception`. A board that reported
  every few seconds — or only spoke when asked — tripped that arm, the
  `while True` never iterated again, and the stream was gone. The handler then
  called `ui.notify()` from a bare `asyncio` task, where NiceGUI has no slot, so
  that raised `RuntimeError` too and the message never reached the browser. A
  healthy board that merely had nothing to report looked exactly like a dead
  one, with no message at all. An expired read timeout is now normal, so the arm
  that reports failures only handles real faults.
- **Every alert notification was being dropped.** `check_new_alerts()` on the
  Alerts screen and `on_alert()` on the main page both called `ui.notify()`
  from a context with no NiceGUI slot, so each raised `RuntimeError` before the
  message was sent. An alert that fires silently is the one outcome that screen
  exists to prevent, and it was the guaranteed one. Both now push to the client
  captured at page-build time. Note that the alert *engine* was always correct;
  only the display path was broken.
- **A failed charts refresh would have frozen the screen silently.** The same
  slot problem: the loop's error handler could not raise a visible error, so a
  dead refresh loop would leave a chart that looks live. The code's own comment
  called this worse than a visible error, and it was the likelier outcome.
- **Sending a command gave no confirmation.** The send path reported success,
  failure, and "device not connected" through the same broken mechanism, so a
  command that never left the box looked identical to one that did.

Event-handler notifications were not affected: those run with a slot and were
never broken.

- **The product could not be imported after a documented install.** `nicegui`
  was absent from every Python manifest — `backend/requirements.txt` and
  `backend/pyproject.toml` both. The desktop app (`desktop_app.py`) is built on
  NiceGUI, so `pip install -r requirements.txt` followed by `import desktop_app`
  failed with `ModuleNotFoundError: No module named 'nicegui'`, and the CI
  screen-build step failed on every Python version. No other declared
  dependency pulls NiceGUI in transitively, so the gap could not be papered
  over: `Dockerfile.desktop` happened to work only because it installed the
  package separately, and the Windows release job likewise had a bare
  `pip install nicegui` alongside the manifest. It is now a declared
  dependency, and the redundant line in the release workflow has been dropped.
- **The API test suite only passed because of a stray local database.** Tests
  that hit a route which touches the database passed on a developer's machine
  because a real `uartscope.db` was sitting in the working tree. In a clean
  checkout they failed. The suite no longer depends on ambient state.
- **The screen-build CI step probed a port with nothing listening.** It checked
  a port before the app had bound it, so it could not detect a genuinely broken
  screen build.

### Added

- **Documentation.** The README is replaced, and `docs/` adds a documentation
  tree: a tutorial, five how-to guides, API / configuration / protocol
  references, and architecture and screen explanations, with screenshots of the
  running app.

  Every claim in the old README was checked against the code and against a
  running instance, and several were wrong. Corrected here, because a user
  following them would have been stuck: the quick start told you to run uvicorn
  and then the desktop app in a second terminal, but `desktop_app.py` imports
  the backend modules in-process and never calls the backend over HTTP, so
  uvicorn is not part of local use at all; `/api/devices/{id}/start` and `/stop`
  do not exist (the real verbs are `/connect` and `/disconnect`, and the
  documented `/stop` belongs to a different router that matched the path by
  accident); `/api/devices/{id}/stats` does not exist either; the documented
  register example was malformed JSON; baudrate auto-detection is claimed as a
  feature but no such code exists; sessions are not created automatically when
  streaming starts; the plugin marketplace is a hardcoded list, not a registry;
  and the architecture tree described a `storage/` package that does not exist.

  The README now also states which features are mocks and which screens are
  still pre-v2, so they are not discovered by surprise.

### Verification

- 75 tests pass, plus 4 new for the stream fix — 79 total. The new tests were
  each confirmed to fail against the code they guard against.
- All 13 screen builds serve cleanly over real HTTP.
- Ruff clean; all three static gates pass.
- Every endpoint in the API reference was exercised against a live instance.

## [2.0.0] — 2026-09-27

The desktop app (NiceGUI) is redesigned end to end. The v2 pass found and fixed
eight defects in which the product displayed something, looked configured, and
was doing nothing. Those fixes matter more than the visual work, so they are
listed first.

### Fixed

These are all silent-wrong-value bugs: nothing raised, nothing looked broken,
and the screen showed a result.

- **No alert rule a user could create had ever fired.** The condition picker
  offers `>`, `<`, `>=`, `<=` and `==`; `AlertRule.check()` compared only
  against the internal names `gt`, `lt`, `gte`, `lte` and `eq`. Every symbol
  fell through every branch and returned `False`. A rule appeared in the list,
  looked configured, and did nothing — and silence is indistinguishable from
  "all well". An unrecognised condition is now logged rather than ignored.
- **Every recorded session had an empty metric list.** `record_metric()` had no
  caller anywhere in the product. The session format has a `metrics` list and
  the Sessions screen has a Metrics tab; both were permanently empty. The live
  stream path now records parsed metrics, and evaluates alerts against the
  metrics each line actually produced, with their real units.
- **Every session export downloaded as `session_unknown.json`/`.csv`/
  `.uartscope`.** The UI read `session['session_id']`; the recorder writes
  `id`. Not one export in the product was ever correctly named.
- **The golden-session diff always reported PASS.** `mark_as_golden()` and
  `run_diff()` both read `session['metrics_latest']`, a key no code path
  writes, so the baseline was always empty and the comparison loop iterated
  nothing. Comparing against nothing is now a failure, and metrics absent from
  the baseline are surfaced rather than ignored.
- **Plain text was decoded as I²C.** `UARTTextDecoder.can_decode()` required a
  trailing newline, so `hello` and `TEMP:23.4` scored `0.0` while
  `I2CDecoder` scored `0.6` on length alone and won. An ASCII string was
  reported as an I²C transaction with a device address and a read/write
  direction the bytes do not contain.
- **`KEY:VALUE` metrics carried no unit.** The JSON path inferred units; the
  `KEY:VALUE` path captured an optional inline unit and stopped. `TEMP:23.4`
  produced `unit=None`, so unit-aware UI had nothing to be aware of.
- **A clean virtualenv could not boot the backend.** `requirements.txt` pinned
  plain `sqlalchemy`, which omits `greenlet`; the async engine raised on import.
  Now `sqlalchemy[asyncio]`.
- **Six screens could not be opened at all.** Terminal, Charts, Decoder,
  Alerts, Session Detail and MQTT each raised `UnboundLocalError` during render,
  because a button was wired to a handler defined further down the same
  function. Nine instances, all now resolved.

### Added

- **A design token layer** (`uartscope_theme.py`). Every colour, size, weight
  and duration in the desktop UI resolves through one module. The stylesheet is
  generated from it, so the palette can change in exactly one place. All 22
  documented contrast pairs are asserted on every CI run, and a recorded ratio
  that drifts from the computed one fails the build.
- **A labelled 200 px sidebar.** v1 rendered nine bare glyphs with no text
  label, no tooltip and no accessible name — the labels existed in the nav tuple
  and were never passed to the button.
- **A working session replay.** The detail screen opened on two tabs reading
  "coming soon". The data was never missing: `load_session()` read the full
  history from disk the whole time, and nothing called it. v2 loads it and gives
  a transport, a scrubber, speed control, and a sliding window over the packets.
- **Live protocol decoding.** The Decoder was a calculator — a hex box, a
  dropdown, a button — in a product whose reason to exist is a live stream. It
  now decodes incoming lines in place, shows the raw bytes beside the decoded
  fields, and reports detection confidence.
- **Static checks** (`check_handler_order.py`, `check_dict_keys.py`). The
  checks exist because the bugs above are invisible to pytest: a screen that
  raises during render simply does not appear. Both are wired into CI, and both
  are verified to fail when their target defect is reintroduced.
- **An HTTP smoke test** (`smoke_pages.py`) that boots the real app and requests
  every screen, with and without a device bound. Now part of CI.

### Changed

- **Charts group series by unit.** The v1 dashboard plotted independently
  scaled values on one shared Y axis, so `°C` and `dBm` were drawn against the
  same scale. Each unit now gets its own axis. Unit symbols are rendered
  verbatim and never uppercased — `dBm` is not a word.
- **Alerts triage.** Acknowledging an alert used to append a second copy of the
  entire screen, because `refresh_alerts()` built into the ambient context
  without clearing it. The queue is now filterable by severity, leads with
  unacknowledged work, and rules can be silenced non-destructively —
  `AlertRule.enabled` and `trigger_count` were never surfaced, so the only verb
  offered for a noisy rule was the destructive one.
- **Terminal follow-mode.** New output forced the viewport to the tail even when
  the reader had scrolled away. Following now suspends, reports "N new lines",
  and resumes only on return to the tail.
- **Device rows are dense and actionable.** v1's empty state was "No devices
  connected", with no way forward. It now scans for ports, lists what it found,
  and offers one-click add.
- **`process_line()` returns its `ParsedMessage`.** It previously returned
  `None`, so any caller wanting the metrics from the line it had just processed
  had to re-parse it.

### Retained from v1

These screens keep their v1 visual treatment in this release. They function and
are reachable, but they have not been through the v2 design pass:

- **Performance**
- **MQTT**
- **Marketplace**

They are listed in `V2_PENDING` in `desktop_app.py` so the navigation is honest
about what has been redesigned.

### Verification

- 70 pre-existing tests pass; 15 new assertions added, each verified to fail
  against the code it guards against.
- All 13 screen builds serve cleanly over real HTTP.
- No tracebacks in the application log across a full pass of every screen.
- The React frontend in `frontend/` is unchanged and out of scope for v2.

[2.3.0]: https://github.com/DawnofGenX/uartscope/compare/v2.2.2...v2.3.0
[2.2.2]: https://github.com/DawnofGenX/uartscope/compare/v2.2.1...v2.2.2
[2.2.1]: https://github.com/DawnofGenX/uartscope/compare/v2.2.0...v2.2.1
[2.2.0]: https://github.com/DawnofGenX/uartscope/releases/tag/v2.2.0
[2.0.1]: https://github.com/DawnofGenX/uartscope/releases/tag/v2.0.1
[2.0.0]: https://github.com/DawnofGenX/uartscope/releases/tag/v2.0.0
[Unreleased]: https://github.com/DawnofGenX/uartscope/compare/v2.3.0...HEAD
[2.1.0]: https://github.com/DawnofGenX/uartscope/compare/v2.0.1...v2.1.0
