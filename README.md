# ha-gac-charger

Home Assistant integration for a **GAC / CC08 AC wallbox** controlled over Wi-Fi
through its **X-C13SG** module, plus remote start/stop and a network-settable
current limit.

Reverse-engineered from the firmware image and verified against a live unit.
Nothing in here requires cloud access, and no third-party Python packages are
needed.

---

## What you get

| Entity | Type | Notes |
|---|---|---|
| `sensor.<charger>_charger_status` | sensor | the charger's own session state: `idle` (no cable), `preparing`, `connected` (cable in, LED flashing yellow, not charging), `charging`, `fault`, else `unknown`; the module's JSON status words are used when it sends them. `sensor.<charger>_charger_status_detail` gives the labelled wording, e.g. `charging (device code 2)` |
| `sensor.<charger>_line_voltage` | sensor | measured supply voltage, V |
| `sensor.<charger>_rated_voltage` | sensor | unit's rated voltage, V (diagnostic) |
| `sensor.<charger>_current_to_car` | sensor | amps delivered, A - only reported by the charger during a live session |
| `sensor.<charger>_power` | sensor | V x A, W |
| `sensor.<charger>_energy` | sensor | kWh as reported by the charger's metering reports |
| `sensor.<charger>_current_limit` | sensor | the limit currently stored in the charger, A |
| `number.<charger>_current_limit_setting` | number | **writes the limit** (6.0 A to the configured ceiling) |
| `switch.<charger>_charging_session` | switch | on = remote start, off = remote stop |
| `binary_sensor.<charger>_link` | binary_sensor | TCP link to the module is up |
| `binary_sensor.<charger>_fault` | binary_sensor | on when a fault code is reported or state is `fault` |
| `sensor.<charger>_fault_code` | sensor | the raw fault code, `none` when healthy |
| `sensor.<charger>_firmware`, `_config_revision`, `_uptime`, `_temperature` | sensor | diagnostics |

## Install

1. Copy `custom_components/gac_charger` into `<config>/custom_components/gac_charger`.
2. Restart Home Assistant.
3. Settings -> Devices & Services -> Add Integration -> **GAC AC Wallbox (X-C13SG)**.
4. Enter the charger's IP (the module's address, default port `8899`) and the
   station id used for start/stop.
5. After it is added, open the integration's **Configure** to set the current
   limit ceiling, poll interval, connector, charger id and module key.

## Read this before you change the current limit

* **The module serves exactly ONE TCP client.** This integration holds that
  connection. Stop any other tool (the standalone web page or scripts) or the
  integration will fail to connect.
* **Every accepted limit change makes the charger erase and re-program one flash
  page.** Set it deliberately, not from a loop or a frequently-triggered
  automation.
* **The firmware will happily accept up to 80 A on a unit rated far less**, and it
  will not stop you. This integration therefore enforces a ceiling itself
  (default **32 A**, configurable in the integration options). Raise it only when
  you know the cable and circuit are rated for it. The ceiling is enforced in
  code, so an automation cannot talk the charger into something higher than the
  number you configured.
* **Do not power-cycle the wallbox casually.** On boot the firmware sends the
  module an `AT+RESTORE`, which drops it back to AP mode `192.168.1.254`. The
  station credentials survive, but the IP this integration uses stops answering.
* **Never send sub-command `0x53`** (privileged upgrade/reset) and never write the
  port descriptor bytes in config blocks 4/5. This integration does neither.

## Known limits, stated honestly

* **Current, power and energy appear only while a session is running.** The
  charger does not report them when idle; the binary status frames do not carry a
  decoded amps value. Expect `unknown` on those three until the car is plugged in
  and drawing.
* **Remote start is only accepted while the connector is in `preparing`** -
  cable plugged in, session not yet running. The switch raises an error with the
  current state instead of silently doing nothing.  A plug that the unit calls
  `connected` (its report byte 3: cable in, LED flashing yellow, 0.03 A / 7 W,
  seen live on 2026-11-27) is **not** startable - a remote start sent in that
  state was Rejected by the firmware - and the charging switch is OFF for it.
* **There is no acknowledgement for a config commit.** The integration proves the
  write by reading the value back and checking the charger's internal config
  revision counter (which advances by 2 per accepted set) and raises
  `HomeAssistantError` if either check fails.
* Fault detail is limited to the fault code the module reports; the deeper fault
  bits live in RAM that is not exposed over the network.

## Tests

The protocol layer has no Home Assistant dependency and is tested offline against
frames captured from a real unit:

```
python tests/test_protocol.py
```

`tests/fixtures/accepted_config_frames.txt` holds the eight config-download
frames the live charger accepted on 2026-11-26 (`--set 10.0`, 32.0 A -> 10.0 A,
verified by read-back). The suite rebuilds that exact byte sequence, so any
regression in the write path fails the build.

The suite also pins the state map itself: codes 0/1/2/3/4 map to
`idle`/`preparing`/`charging`/`connected`/`fault`, an unseen code (14) still
renders `unknown (device code 14)`, and `connected` leaves the charging switch
OFF and the fault sensor OFF. It prints `RESULT: all checks passed` when green.

## Protocol notes

* TCP server on `8899`, one client, 300 s idle drop.
* Fixed 32-byte records, CRC-16/MODBUS over bytes 0..29, appended **low byte first**.
* The MCU stages a record only after >= 5 ms of RX silence, so `TCP_NODELAY` is
  **required** and frames are sent one per write, ~30 ms apart. Without it Nagle
  merges frames, the CRC fails, and a config download is silently rolled back.
* Config download = 8 records `5A 03 08 <1..8> <26 payload bytes> <crc>`, read
  first with `0x52` and replayed verbatim except the field being changed. Blocks
  must arrive 1..8, once each, inside one ~5 s window.
* Current limit = block 7 wire `B[16..17]`, big-endian, units of 0.1 A, clamped
  by the firmware to 60..800.
* A JSON session must be bound (boot `command: 2`) before the charger reports
  current/energy or honours remote start/stop.
