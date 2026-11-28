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
| `sensor.<charger>_charger_status` | sensor | the charger's own session state: `idle` (no cable), `preparing`, `connected` (cable in, LED flashing yellow, not charging), `charging`, `fault`, else `unknown`; plus the transitional `starting` / `stopping` while one of our own commands waits for telemetry proof. The module's JSON status words are used when it sends them. `sensor.<charger>_charger_status_detail` gives the labelled wording, e.g. `charging (device code 2)` |
| `sensor.<charger>_line_voltage` | sensor | measured supply voltage, V |
| `sensor.<charger>_rated_voltage` | sensor | unit's rated voltage, V (diagnostic) |
| `sensor.<charger>_current_to_car` | sensor | amps delivered, A - only reported by the charger during a live session |
| `sensor.<charger>_power` | sensor | V x A, W |
| `sensor.<charger>_energy` | sensor | kWh as reported by the charger's metering reports |
| `sensor.<charger>_current_limit` | sensor | the limit currently stored in the charger, A |
| `number.<charger>_current_limit_setting` | number | **writes the limit** (6.0 A to the configured ceiling) |
| `switch.<charger>_charging_session` | switch | on = remote start, off = remote stop. It reads **ON only when telemetry proves charging** (current above 0.5 A and/or report byte 2) - never from the charger's `Accepted` reply - so during the arming window it stays OFF while the status sensor reads `starting`. Its attributes carry `pending_action`, `seconds_since_stop`, `start_result` and `stop_result` |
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

## Starting and stopping a session - what actually happens

Stated plainly, from live-unit tests on 2026-11-28 (GAC/CC08 AC wallbox, X-C13SG
Wi-Fi module, TCP `8899`):

* **A start is accepted at `connected`, not only at `preparing`.** With the cable
  in and the contactor open (its report byte 3) a `RemoteStartTransaction` comes
  back `Accepted` and the charger really does resume charging. The payload has to
  be exactly `{"chargerid":"<station id as a string>","connector":1,
  "idtag":"1000","time":<unix epoch seconds>}` - `connector` as an **unquoted JSON
  number**, `chargerid` as a **quoted string**, and all four members present, or
  the reply is `Rejected` before the charger even looks at the session state.
* **`Accepted` does not mean charging.** Between the reply and the contactor
  closing there are typically **two to three minutes**: the firmware holds a
  ~180 s anti-recycling window plus periodic renewal logic. The integration marks
  the session `starting`, and settles it to `charging` only when the `0x54`
  telemetry shows current above 0.5 A and/or report byte 2. If it never arms, the
  status falls back to the device's own state (usually `connected`) and the switch
  stays OFF - it cannot get stuck claiming to charge. One log line says in words
  whether charging was **confirmed by telemetry**; for a stop, the log line gives
  the observed command-to-confirmed latency in seconds.
* **An immediate re-start after a stop can silently fail to arm.** A remote stop
  leaves a "session active" flag set inside the firmware, which clears by itself
  only when the plug flag clears or a periodic supervision loop runs - so a start
  fired straight after a stop is likely to be accepted-but-blocked, or refused by
  internal state. The integration does not fight that: it keeps a **host-side
  cooldown guard and refuses a start for 180 s (`protocol.START_COOLDOWN_S`) after
  it issued a stop**, with a warning in the log and an error naming the remaining
  wait. The firmware exposes no such window, so this guard is ours alone and that
  constant is the knob to change if the field says otherwise.
* **Success is judged from telemetry, never from the reply text** - the reply
  status never reflects whether the session armed or stopped. That is also why the
  switch reads ON only while current is actually flowing.
* **Home Assistant and the vendor web app cannot both hold the module's single TCP
  client.** The module serves exactly one client: while this integration is
  connected the web page cannot open, and while the web page or another script
  holds the connection this integration cannot (it recovers on the next poll once
  the other client lets go).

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
* **Remote start is accepted at `preparing` (report byte 1) and at `connected`
  (report byte 3)** - cable plugged in, contactor open. `connected` was long
  thought un-startable because an earlier attempt was Rejected: that was the
  payload (a quoted `connector`), not the state. The switch refuses a start with a
  warning and an error naming the reason when the charger is **already charging**,
  when **no cable is plugged in** (`idle`, report byte 0, plug flag clear), when the
  state is anything else (`unknown`, `fault`, `starting`, `stopping`), or when a
  start **follows our own stop by less than 180 s**. The charging switch reads OFF
  for `connected` (0.03 A / 7 W, session counters frozen) even though it is
  startable. See "Starting and stopping a session" above.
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
OFF and the fault sensor OFF. It prints `RESULT: all checks passed` when green
(129 checks).

The session half of the suite runs the real `start()` / `stop()` / `poll()` code
paths over a stubbed transport and pins: the start payload shape (`connector` an
unquoted number, `chargerid` a quoted string, all four members present); the gate
allowing a start at report 3 and refusing it at report 0, while charging, and
inside the cooldown after a stop; that a reply of `Accepted` whose telemetry never
shows current ends up **not charging** rather than stuck; that a stop is confirmed
from telemetry with its latency logged; and that `0x53` and the privileged
`0x56`-`0x59` range are never put on the wire. It also compares the state wording
against `charger_web3.py`'s decode map (read as text, never imported) so the two
code paths cannot drift.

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
* Remote start/stop are JSON frames on that bound session:
  `[2,"<id>","RemoteStartTransaction",{"chargerid":"<station id string>",
  "connector":1,"idtag":"1000","time":<epoch seconds>}]`. The firmware
  type-checks every member, so a quoted `connector` or a missing member is
  `Rejected` before the session state is considered at all.
* The `0x54` telemetry record is the only one carrying session state: `B[25]`
  report byte `0` idle / no cable, `1` preparing, `2` charging, `3` connected
  (cable in, contactor open), `4` fault. Whether a start armed and whether a stop
  took effect are read from that byte plus the current - never from the JSON reply
  status. The integration asks for it every poll.
