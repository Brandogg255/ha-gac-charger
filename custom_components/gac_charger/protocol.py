"""Protocol client for the GAC/CC08 wallbox behind an X-C13SG Wi-Fi module.

This module deliberately has no Home Assistant imports so it can be unit tested
offline against captured frames.  All calls are blocking; Home Assistant runs
them in an executor thread.

Protocol facts (proven against the live unit and the decompiled firmware):
  * module is a TCP server on 8899, ONE client, 300 s idle drop
  * fixed 32-byte records, CRC-16/MODBUS over bytes 0..29, appended low then high
  * the MCU stages a record only after >=5 ms of RX silence, therefore
    TCP_NODELAY is mandatory and frames must be spaced ~30 ms apart, otherwise
    the module merges them, the CRC fails and a config download rolls back
  * config download = 8 records 5A 03 08 <1..8> <26 payload bytes> <crc>, read
    first with 0x52 and replayed verbatim except the field being changed
  * there is no ack for a config commit; the proof of acceptance is the config
    revision dword in block 1 advancing by 2
  * a JSON session must be bound (boot command 2) before the charger reports
    current/energy, and before RemoteStart/RemoteStop are acted on

Status-frame decode (see confirmed_findings/status-frame-decode.md; every byte
below is traced to the builder function in the firmware disassembly):
  * 5A 01 20 01 (FUN_0800fe04): B[4..7] = RAM 0x20004080, a session-record slot
      whose producer and consumer are both unresolved (address-checked: the
      MeterValues JSON does NOT read it - voltage/current/energy/power/time
      read P+0x2C/P+0x34/P+0x74/P+0x54/P+0xB0, see FUN_08006754).  It grows
      (idle ~229.0 -> charging 452.0+ in x0.1 units), so it is NOT a rating -
      kept raw, candidate only.
    B[8..11] = 0x2000405C x10 = measured AC input voltage (firmware multiplies
      it by current x100 and divides by 1000 to get watts - scaling PROVEN;
      same field the JSON "voltage" key reads, /10).
    B[12..15] = 0x20004064 x100 = current in A (firmware divides it by 100 for
      its JSON "current", and 15.41 A vs a 16.0 A cap live confirms it).
    B[16..23] = big-endian 64-bit milliseconds uptime counter (0x20000204 hi,
      0x20000200 lo).
    There is NO session-state byte anywhere in this record.
  * 5A 01 20 02 (FUN_0800ffac): announcement asking the HOST to poll a command;
      B[4..6] = 5A 5A 5A, B[7] = 0x50 + n.  n=3 (byte 0x53) means "please send
      0x53", and the device's 0x53 handler performs an MCU system reset
      (SYSRESETREQ via AIRCR).  We never answer announcements; 0x53 in
      particular must never be sent.
  * 5A 01 20 03 (FUN_0800f1a0): five big-endian dwords.  First four come from
      a pointer block Q = *(0x20008284); [Q+0] holds a second voltage-like
      reading (stable 207.2-207.4 in idle AND charging).  B[12..15] is not a
      dword: the builder copies a single byte at 0x20000002, so the top three
      bytes are always zero (observed 116 idle -> 60 charging, consistent with
      control-pilot voltage x10 - candidate only).
  * 5A 01 20 04 (FUN_0800f678): B[4..12] = nine bytes copied verbatim from
      0x200083C0..0x200083C8.  FUN_08007be0 builds them as debounced states of
      nine hardware inputs (0=low, 1=high, 2=mixed).  Byte 7 is also read by
      the session task as an auto-start interlock condition.  Observed during
      charging: states[0] and states[1] drop 1 -> 0.
  * 5A 04 20 00 (FUN_0800f2c8, asked with command 0x54): the only record that
      carries session state and power.  B[4..7] voltage x10 (same field as
      block 1 B[8..11]), B[8..11] current x100 (same as block 1 B[12..15]),
      B[12..15] power in W computed by the firmware itself, B[16..19] =
      0x200040A4 session energy counter (the JSON "energy" key is this value
      x100; wire unit unpinned), B[20..23] = 0x200040E0 session time-like
      counter (the JSON "time" key reads it), B[24] plug/CC present byte
      (0x2000403A), B[25] report status byte (0x20004050+gun) = the device's
      own session state code: 0 idle, 2 charging and 3 connected OBSERVED on
      the live unit 2026-11-27, 1 preparing and 4 fault PROVEN in the firmware;
      every other value stays unknown (citations in REPORT_CODE_TEXT),
      B[28..29] u16 at 0x20000144.
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import time

_LOGGER = logging.getLogger(__name__)

FR_STATUS = "5a00005a5a5a50e952"
FR_VERSION = "5a00005a5a5a512892"
FR_CONFIG = "5a00005a5a5a526893"
GAP_S = 0.03
CFG_MAGIC = bytes.fromhex("5a5a5a0f")
LIMIT_WIRE_OFF = 16          # block 7 wire B[16..17], big-endian 0.1 A units

# Report-status byte (0x54 telemetry B[25], RAM 0x20004050+gun) - the device's
# own session state.  Certainty is labelled per code, honestly:
#   0 = idle      OBSERVED on the live unit 2026-11-27 with nothing plugged in
#                 (plug_present false, amps_x100 3 = 0.03 A, 7 W, report_code 0,
#                 no session).  The session task also writes 0: `bl #0x800a7b4`
#                 at 0x08007216, 0x08007230 and 0x0800725C, each preceded two
#                 bytes earlier by `movs r0,#0` (firmware_disassembly.txt:12233,
#                 12243, 12259).
#   1 = preparing PROVEN in firmware: the session task calls FUN_0800a7b4(1, gun)
#                 when it opens a session (rs_mk.txt:16-18; movs r0,#1 /
#                 bl #0x800a7b4 at 0x08007272/0x08007274).
#   2 = charging  OBSERVED on the live unit 2026-11-27 while actively charging
#                 (volts_x10 2471, amps_x100 1549, firmware power 3826 W,
#                 plug_present true, report_code 2).  Supported by firmware call
#                 sites that write 2: 0x08007332, 0x080073CC, 0x080074D2,
#                 0x0800762E (firmware_disassembly.txt:12357, 12417, 12522, 12671).
#   3 = connected OBSERVED on the live unit 2026-11-27 23:00-23:09: 93 rows in
#                 STARTABLE on the live unit 2026-11-28: RemoteStartTransaction
#                 while the byte was 3 came back Accepted and the unit really
#                 did resume charging (contactor closed ~2-3 min later).  The
#                 Rejected result recorded on 2026-11-27 was the payload, not
#                 the state: with "connector" sent as a QUOTED string the
#                 firmware's JSON type-check bails out before it ever looks at
#                 the session state (see aa5c496).  With the correct payload all
#                 four members ("chargerid" quoted string, "connector" unquoted
#                 number, "idtag", "time") are required or the reply is Rejected.
#                 charger_history.csv carry report_code 3 (0.03 A, 7 W, session
#                 counters frozen: energy_raw 30, session_time 2852) while the
#                 live page showed plug_present true and the unit's LED was
#                 FLASHING YELLOW.  The owner's manual legend says flashing
#                 yellow = plugged in (cable connected, not charging).  Pulling
#                 the cable took the byte 3 -> 0 with plug_present going false,
#                 so 3 really is "cable connected, no session running".
#                 Control-path caveat kept for the record: the disassembly gate
#                 at 0x08006156 appears to want 1 (preparing), yet the live unit
#                 starts fine from 3 with a correctly typed payload, so that read
#                 of the gate is NOT what decides startability in the field.
#                 "connected" is still not a charging state (0.03 A, 7 W, frozen
#                 counters).  The firmware writes 3 at two
#                 sites in the session task (movs r0,#3 before bl #0x800a7b4 at
#                 0x080074AC and 0x080077A0, disassembly 12508/12819); which of
#                 those paths produced this capture is still an open item.
#   4 = fault     PROVEN: FUN_0800a7b4 stores 4 whenever the force byte
#                 0x2000404F (P+0x1F) != 0 (firmware_decompiled.c:9802-9812).
# Every other value has no evidence here, so it gets NO slug and no wording -
# inventing one is exactly what this file refuses to do: unknown (device code N).
# "connected" (3) is deliberately kept OUT of const.CHARGING_STATES and out of
# const.FAULT_STATES: for a plugged-in-but-not-charging connector the charging
# switch must read OFF and the fault binary sensor must stay OFF.
REPORT_CODE_SLUG = {0: "idle", 1: "preparing", 2: "charging", 3: "connected",
                    4: "fault"}
REPORT_CODE_TEXT = {
    0: "idle (device code 0)",           # OBSERVED idle; firmware writes 0 too
    1: "preparing (device code 1)",      # FUN_0800a7b4(1, gun) at session open
    2: "charging (device code 2)",       # OBSERVED charging; firmware writes 2
    3: "connected (device code 3)",      # OBSERVED: LED flashing yellow = plugged
                                         # in; unplug took it 3 -> 0; RemoteStart
                                         # in; unplug took it 3 -> 0; a correctly typed RemoteStart while 3 was
                                         # Accepted and the unit did resume charging
                                         # (live re-test 2026-11-28)
    4: "fault/forced (device code 4)",   # FUN_0800a7b4 forces 4 when P+0x1F != 0
}


# -----------------------------------------------------------------------------
# Session start/stop rules - PROVEN on the live unit (GAC/CC08 AC wallbox,
# X-C13SG module) on 2026-11-28.  These are pure helpers (no Home Assistant) so
# tests/test_protocol.py can exercise the real gating and the real
# confirmation-from-telemetry logic offline.
#
# 1. RemoteStartTransaction IS accepted at report byte 3 ("connected": cable in,
#    contactor open) and the unit really does resume charging.  It is also
#    accepted at byte 1 ("preparing").  The payload must be exactly
#    {"chargerid":"<station id STRING>","connector":<NUMBER unquoted>,
#     "idtag":"1000","time":<unix epoch seconds>} - the firmware type-checks each
#    member, and a missing member or a quoted connector gives Rejected before it
#    ever looks at the session state.
# 2. The Accepted reply and the contactor closing are NOT simultaneous: roughly
#    two to three minutes elapse in the field.  The firmware holds a ~180 s
#    anti-recycling window plus periodic renewal logic, so a start fired
#    immediately after a stop is accepted-but-blocked or refused by internal
#    state.  START_COOLDOWN_S is a HOST-SIDE guard only - the firmware does not
#    expose the window and does not accept a start inside it in practice.  This
#    constant is the knob to change if the field says otherwise.
# 3. The reply status NEVER says whether the session armed (or stopped).  Both
#    must be judged from telemetry: current above ARM_AMPS and/or report byte 2
#    for "charging"; current back at/below IDLE_AMPS and report byte no longer 2
#    for "stopped".
# 4. A remote stop leaves an internal "session active" flag set in the firmware;
#    it clears by itself only when the plug flag clears or a periodic supervision
#    loop runs, which is exactly why back-to-back stop-then-start can fail to arm
#    even though the reply said Accepted.
# -----------------------------------------------------------------------------
STARTABLE_SLUGS = ("preparing", "connected")     # device report bytes 1 and 3
CHARGING_SLUGS = ("charging", "finishing")       # kept aligned with const.CHARGING_STATES
START_COOLDOWN_S = 180.0   # host-side guard for the firmware's ~180 s anti-recycling window
START_SETTLE_S = 300.0     # must exceed the observed 2-3 min Accepted -> contactor delay
STOP_SETTLE_S = 60.0
ARM_AMPS = 0.5             # above this current the contactor is closed (idle reads 0.03 A)
IDLE_AMPS = 0.5            # at/below this no current is flowing
REPORT_CHARGING = 2        # 0x54 B[25]: charging


def charging_seen(t: dict) -> bool:
    """True only when TELEMETRY proves current is actually flowing.

    Never inferred from the RemoteStart reply text: Accepted arrives 2-3 minutes
    before the contactor closes, and an Accepted that never arms is a real
    outcome on this firmware (see fact 4 above)."""
    amps = t.get("amps")
    if amps is not None and amps >= ARM_AMPS:
        return True
    code = t.get("report_code")
    if code == REPORT_CHARGING:
        return True
    return str(t.get("state") or "").strip().lower() in CHARGING_SLUGS


def stopped_seen(t: dict) -> bool:
    """True only when TELEMETRY proves charging has stopped: current back at/below
    IDLE_AMPS AND the device's own report byte is no longer 2.  The RemoteStop
    reply text proves nothing."""
    code = t.get("report_code")
    if code is None and not t.get("reported_status"):
        return False          # no telemetry yet: cannot claim it stopped
    if code == REPORT_CHARGING:
        return False
    if str(t.get("state") or "").strip().lower() in CHARGING_SLUGS:
        return False
    amps = t.get("amps")
    return amps is not None and amps <= IDLE_AMPS


def start_guard(state, since_stop=None, plug_present=None,
                cooldown_s: float = START_COOLDOWN_S):
    """Return a plain-language reason to REFUSE a remote start, or None if allowed.

    Refuses: already charging; no cable at all (report byte 0 = idle / plug flag
    clear); any state that is not preparing (1) or connected (3) - including the
    transitional "starting"/"stopping" this integration sets; and a start that
    follows our own accepted remote stop by less than the anti-recycling window.
    """
    s = str(state or "").strip().lower()
    if s in CHARGING_SLUGS:
        return "the charger is already charging; a remote start would do nothing"
    if plug_present is False or s == "idle":
        return ("no cable is plugged in (report byte 0 = idle, plug flag clear); "
                "a remote start needs the connector connected")
    if s not in STARTABLE_SLUGS:
        return ("a remote start is only accepted while the connector is preparing "
                "(report byte 1) or connected (report byte 3); current state is '%s'"
                % (state,))
    if since_stop is not None and since_stop < cooldown_s:
        return ("a remote stop was issued %.0f s ago: the firmware keeps a session-active "
                "flag set after a remote stop and holds a ~%.0f s anti-recycling window, "
                "so a start inside it is accepted-but-blocked - retry in %.0f s"
                % (since_stop, cooldown_s, cooldown_s - since_stop))
    return None


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def add_crc(body: bytes) -> bytes:
    c = crc16(body)
    return body + bytes([c & 0xFF, c >> 8])


# 0x54 telemetry request; CRC computed here, not hand-typed.
FR_TELEM = add_crc(bytes.fromhex("5a00005a5a5a54")).hex()


def frame_ok(rec: bytes) -> bool:
    if len(rec) < 32:
        return False
    c = crc16(rec[:30])
    return rec[30] == (c & 0xFF) and rec[31] == (c >> 8)


def be(b: bytes, off: int, n: int) -> int:
    return int.from_bytes(b[off:off + n], "big")


def build_write_frames(cfg: dict, amps: float) -> list:
    """Build the 8 config-download frames from the charger's own block payloads.

    Every byte is replayed exactly as read except block 7 wire B[16..17]
    (big-endian 0.1 A units).  Blocks must go out 1..8, once each.
    """
    if sorted(cfg) != [1, 2, 3, 4, 5, 6, 7, 8]:
        raise ChargerError("need all 8 config blocks, have %s" % sorted(cfg))
    out = []
    for sub in range(1, 9):
        pl = bytearray(cfg[sub])
        if len(pl) != 26:
            raise ChargerError("block %d payload is %d bytes, expected 26" % (sub, len(pl)))
        if sub == 7:
            pl[LIMIT_WIRE_OFF - 4:LIMIT_WIRE_OFF - 2] = int(round(amps * 10)).to_bytes(2, "big")
        out.append(add_crc(bytes([0x5A, 3, 8, sub]) + bytes(pl)))
    return out


class ChargerError(RuntimeError):
    pass


class GacChargerClient:
    """One persistent connection; the charger only serves one client."""

    def __init__(self, host, port=8899, station_id="31260717116", connector="1",
                 charger_id="3", key="123456"):
        self.host, self.port = host, int(port)
        self.station_id, self.connector = str(station_id), str(connector)
        self.charger_id, self.key = str(charger_id), str(key)
        self._lock = threading.Lock()
        self._sock = None
        self._last_bind = 0.0
        self._cfg = {}
        self._polls = 0
        self.cfg_every = 10          # fetch the 8 config blocks every N polls
        self._last_seen = None
        self.telem = {}
        # Host-side memory of our own session commands, used for the anti-recycling
        # cooldown and for deciding (from telemetry, never from the reply text)
        # whether a start or a stop actually took effect.
        self._last_stop = None          # monotonic clock of our last accepted RemoteStop
        self._pending = None            # {"kind": "start"/"stop", "at": monotonic}

    # ------------------------------------------------------------- transport
    def connect(self):
        self.close()
        s = socket.create_connection((self.host, self.port), timeout=8)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(1.5)
        self._sock = s
        self._drain(0.5)
        self._last_bind = 0.0

    def close(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None

    @property
    def connected(self):
        return self._sock is not None

    def _tx(self, data):
        if self._sock is None:
            raise ChargerError("not connected")
        self._sock.sendall(data if isinstance(data, (bytes, bytearray)) else data.encode())

    def _drain(self, secs):
        out, end = [], time.time() + secs
        while time.time() < end:
            try:
                d = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError as exc:
                raise ChargerError("link lost: %s" % exc) from exc
            if not d:
                raise ChargerError("closed by charger")
            self._last_seen = time.time()
            out.append(d)
        return out

    def _ask(self, payload, wait, label=""):
        self._tx(payload if isinstance(payload, (bytes, bytearray)) else bytes.fromhex(payload))
        return self._drain(wait)

    def _feed(self, chunks):
        for data in chunks:
            if data[:1] == b"[":
                self._json(data)
            else:
                self._binary(data)

    # ------------------------------------------------------------- sessions
    def bind(self):
        req = '[2,"1","boot",{"chargerid":"%s","key":"%s","command":2}]' % (self.charger_id, self.key)
        self._tx(req)
        self._feed(self._drain(2.5))
        self._last_bind = time.time()

    def _json(self, data):
        try:
            obj = json.loads(data.decode("ascii", "replace"))
        except ValueError:
            return
        if not (isinstance(obj, list) and len(obj) >= 4 and isinstance(obj[3], dict)):
            return
        p = obj[3]
        act = obj[2] if len(obj) > 2 else ""
        t = self.telem
        if "errorCode" in p:
            t["fault_code"] = p.get("errorCode", "NoError")
        if act == "StatusNotification" and "status" in p:
            t["reported_status"] = p["status"]
        if act == "RemoteStopTransaction" or act == "RemoteStartTransaction":
            t["last_command"] = {"action": act, "status": p.get("status")}
            t["last_command_at"] = time.time()
        for k in ("current", "current_A", "measured_current"):
            if k in p:
                t["amps"] = float(p[k])
        for k in ("voltage", "voltage_V", "measured_voltage"):
            if k in p:
                t["json_volts"] = float(p[k])
        for k in ("energy", "energy_Wh", "Wh", "kWh", "meterStop", "meterStart"):
            if k in p:
                v = float(p[k])
                t["energy_kwh"] = v / 1000.0 if v > 2000 else v
        for k in ("temperature", "temp", "temperature_C"):
            if k in p:
                t["temp_c"] = float(p[k])
        t["last_json"] = {k: p[k] for k in list(p)[:12]}

    def _binary(self, data):
        t = self.telem
        for i in range(0, len(data) - 31, 32):
            rec = data[i:i + 32]
            ok = frame_ok(rec)
            head, sub = rec[:3], rec[3]
            if head == bytes.fromhex("5a0220"):
                t["version"] = rec[3:20].rstrip(b"\x00").decode("ascii", "replace")
            elif head == bytes.fromhex("5a0308"):
                if ok:
                    self._cfg[sub] = rec[4:30]
                if sub == 1:
                    t["cfg_rev"] = be(rec, 8, 4)      # magic B[4..7], revision B[8..11]
                elif sub == 7:
                    t["limit_a"] = be(rec, LIMIT_WIRE_OFF, 2) / 10.0
            elif head == bytes.fromhex("5a0120"):
                p = rec[4:30]
                if sub == 1:
                    # Block 01, FUN_0800fe04 (see module docstring for sources).
                    t["recorded_v_raw"] = be(p, 0, 4)      # 0x20004080 session-record slot
                    t["rated_v"] = t["recorded_v_raw"] / 10.0   # CANDIDATE label kept
                    t["volts"] = be(p, 4, 4) / 10.0        # 0x2000405C, scaling proven
                    t["amps"] = be(p, 8, 4) / 100.0        # 0x20004064, scale proven
                    t["uptime_s"] = be(p, 12, 8) / 1000.0 if len(p) >= 20 else None
                    t["state_code"] = None                 # NOT in this record; never invent
                elif sub == 2:
                    # Announcement: the device asks the HOST to send command 0x50+B[7].
                    # We log it and deliberately never answer (0x53 = MCU reset).
                    t["announcement_cmd"] = rec[7]
                elif sub == 3:
                    # Block 03, FUN_0800f1a0.  B[12..15] is one RAM byte (0x20000002),
                    # upper three bytes structurally zero; others are raw Q values.
                    t["status3_raw"] = [be(p, j, 4) for j in range(0, 20, 4)]
                    t["v2_raw"] = t["status3_raw"][0]      # second voltage-like sensor
                    t["cp_state_raw"] = rec[15]            # LSB of that dword = the RAM byte
                elif sub == 4:
                    # Block 04, FUN_0800f678: nine debounced hardware input states
                    # (0 low, 1 high, 2 mixed) copied verbatim from 0x200083C0..C8.
                    t["input_states"] = list(rec[4:13])
                    t["auto_charge_interlock"] = rec[4 + 7]
            elif head == bytes.fromhex("5a0420") and sub == 0 and ok:
                # Telemetry, FUN_0800f2c8 - the only status-ish record.
                v, a = be(rec, 4, 4), be(rec, 8, 4)
                t["volts"] = v / 10.0
                t["amps"] = a / 100.0
                t["watts"] = be(rec, 12, 4)        # firmware-computed W
                t["energy_session_raw"] = be(rec, 16, 4)   # 0x200040A4; JSON "energy" = this x100
                t["session_time_raw"] = be(rec, 20, 4)     # 0x200040E0; JSON "time" reads this
                t["plug_present"] = bool(rec[24])
                t["report_code"] = rec[25]
                t["report_text"] = REPORT_CODE_TEXT.get(rec[25], "unknown (device code %d)" % rec[25])
                t["flags_raw"] = [rec[26], rec[27], be(rec, 28, 2)]

    # ------------------------------------------------------------ operations
    def read_config(self, tries=3):
        self._cfg = {}
        for n in range(tries):
            self._feed(self._ask(FR_CONFIG, 5.0))
            if len(self._cfg) == 8:
                return dict(self._cfg)
            time.sleep(2)
        raise ChargerError("config read incomplete (%d/8 blocks)" % len(self._cfg))

    def poll(self):
        """One status round-trip.  Returns a telemetry snapshot."""
        with self._lock:
            if self._sock is None:
                self.connect()
            if time.time() - self._last_bind > 220:
                self.bind()
            self._feed(self._ask(FR_STATUS, 1.5))
            # 0x54 telemetry is the only binary record carrying session state
            # (report status byte), plug-present, device-computed power and the
            # session energy counters.  It is one record - cheap, ask every poll.
            self._feed(self._ask(FR_TELEM, 1.5))
            # The current limit and config revision only come from the 0x52 config
            # reply, so read it once up front and then periodically (never more
            # often than needed - it is a bulk read, not a cheap one).
            self._polls += 1
            if self._polls == 1 or self._polls % max(1, self.cfg_every) == 0:
                try:
                    self._feed(self._ask(FR_CONFIG, 4.0))
                except ChargerError:
                    pass
            t = dict(self.telem)
            # Session state comes from the device's own report-status byte
            # (0x54 B[25]) or the JSON StatusNotification vocabulary - never
            # from a byte we make up.  "state" stays a lowercase slug so the
            # switch / fault binary sensors keep matching const.CHARGING_STATES
            # / FAULT_STATES; the labelled explanation goes into state_detail.
            # Slugs come from REPORT_CODE_SLUG: code 2 -> "charging" (OBSERVED
            # charging on 2026-11-27), which is why CHARGING_STATES must contain
            # "charging" for the switch to read on from the binary path alone.
            # Code 3 -> "connected" (OBSERVED 2026-11-27: cable plugged in, LED
            # flashing yellow, 0.03 A / 7 W, session counters frozen) is in
            # NEITHER tuple, so the charging switch reads OFF and the fault
            # sensor stays OFF while the car is connected but not drawing.  It IS
            # a startable state (STARTABLE_SLUGS): a RemoteStart from 3 was
            # Accepted and the unit resumed charging on 2026-11-28.
            code = t.get("report_code")
            if t.get("reported_status"):
                t["state"] = str(t["reported_status"]).strip().lower()
                t["state_detail"] = "from JSON StatusNotification"
            elif code is None:
                t["state"] = "unknown"
                t["state_detail"] = "no telemetry record yet - status frames carry no state byte"
            else:
                t["state"] = REPORT_CODE_SLUG.get(code, "unknown")
                t["state_detail"] = REPORT_CODE_TEXT.get(
                    code, "unknown (device code %d)" % code)
            # Confirmation of our own start/stop commands is TELEMETRY-ONLY (see
            # the session-rules block near the top of this file): an Accepted
            # reply only says the charger took the request, and between that
            # reply and the contactor moving there are 2-3 minutes in the field.
            self._resolve_pending(t)
            t["fault_code"] = t.get("fault_code", "NoError")
            if t.get("watts") is None and t.get("volts") is not None and t.get("amps") is not None:
                t["watts"] = round(t["volts"] * t["amps"], 1)
            t["connected"] = True
            t["last_seen"] = self._last_seen
            # Feeds switch.start_guard: the host-side anti-recycling cooldown.
            t["seconds_since_stop"] = (None if self._last_stop is None
                                       else round(time.monotonic() - self._last_stop, 1))
            return t

    def _resolve_pending(self, t):
        """Settle a start/stop WE issued against telemetry, never against the reply.

        While unproven, the snapshot state is the transitional "starting" /
        "stopping".  Once telemetry proves the outcome - or once the settle window
        expires without proof - the snapshot carries the device's own state again,
        so the charging switch can never sit stuck as charging (or as starting).
        Each resolution leaves one plain log line saying which way it went.
        """
        p = self._pending
        if not p:
            return
        age = time.monotonic() - p["at"]
        if p["kind"] == "start":
            if charging_seen(t):
                t["start_result"] = ("charging CONFIRMED by telemetry (report code %s, %s A) "
                                     "%.1f s after RemoteStart"
                                     % (t.get("report_code"), t.get("amps"), age))
                _LOGGER.info(
                    "gac: charging CONFIRMED by telemetry %.1f s after RemoteStart "
                    "(the reply only said Accepted): report code %s, %s A, state %s",
                    age, t.get("report_code"), t.get("amps"), t.get("state"))
                self._pending = None
            elif age >= START_SETTLE_S:
                t["start_result"] = ("NOT confirmed: telemetry never showed current / report byte 2 "
                                     "within %.0f s of RemoteStart, even though the reply said "
                                     "Accepted" % age)
                _LOGGER.warning(
                    "gac: charging NOT confirmed by telemetry after %.1f s (report code %s, %s A, "
                    "state %s) - the session never armed despite the Accepted reply, so the switch "
                    "falls back to the device's own state",
                    age, t.get("report_code"), t.get("amps"), t.get("state"))
                self._pending = None      # back to the device's own state, never stuck
            else:
                t["state"] = "starting"
                t["state_detail"] = ("RemoteStart accepted %d s ago; the contactor typically closes "
                                     "2-3 min later (firmware anti-recycling window) - still "
                                     "unproven by telemetry" % int(age))
                t["pending_action"] = "start"
            return
        if stopped_seen(t):
            t["stop_result"] = ("stopped CONFIRMED by telemetry (current %s A, report code %s) "
                                "%.1f s after RemoteStop"
                                % (t.get("amps"), t.get("report_code"), age))
            _LOGGER.info("gac: charging STOPPED, confirmed by telemetry %.1f s after RemoteStop "
                         "(current %s A, report code %s, state %s)",
                         age, t.get("amps"), t.get("report_code"), t.get("state"))
            self._pending = None
        elif age >= STOP_SETTLE_S:
            t["stop_result"] = ("NOT confirmed: telemetry still showed current / report byte 2 "
                                "after %.0f s, even though the reply said Accepted" % age)
            _LOGGER.warning("gac: charging stop NOT confirmed by telemetry after %.1f s "
                            "(current %s A, report code %s, state %s)",
                            age, t.get("amps"), t.get("report_code"), t.get("state"))
            self._pending = None
        else:
            t["state"] = "stopping"
            t["state_detail"] = ("RemoteStop accepted %d s ago; telemetry still shows the session "
                                 "running (the firmware keeps its session-active flag until the plug "
                                 "flag clears or its supervision loop runs)" % int(age))
            t["pending_action"] = "stop"

    def set_amps(self, amps, floor=6.0, ceiling=80.0):
        """Read-modify-write of the 8 config blocks.  Only block 7 B[16..17] is
        changed; every other byte is replayed exactly as the charger reported it."""
        amps = float(amps)
        if not (floor <= amps <= ceiling):
            raise ChargerError("requested %.1f A is outside %.1f-%.1f A" % (amps, floor, ceiling))
        with self._lock:
            if self._sock is None:
                self.connect()
            rev_before = self.telem.get("cfg_rev")
            cfg = self.read_config()
            if cfg[1][:4] != CFG_MAGIC or any(len(v) != 26 for v in cfg.values()):
                raise ChargerError("config blocks look wrong, refusing to write")
            for frame_bytes in build_write_frames(cfg, amps):
                self._tx(frame_bytes)
                time.sleep(GAP_S)
            time.sleep(1.2)
            try:
                self.read_config()
            except ChargerError:
                pass
            after = self.telem.get("limit_a")
            rev_after = self.telem.get("cfg_rev")
            if after is None or abs(after - amps) > 0.05:
                raise ChargerError("limit read back as %s after writing %.1f A "
                                   "(config revision %s -> %s)" % (after, amps, rev_before, rev_after))
            return {"ok": True, "limit_a": after, "rev_before": rev_before, "rev_after": rev_after}

    def _command(self, action, body):
        with self._lock:
            if self._sock is None:
                self.connect()
            if time.time() - self._last_bind > 220:
                self.bind()
            n = int(time.time()) % 10000
            self._tx('[2,"%s","%s",%s]' % (action[0] + str(n), action, body))
            self._feed(self._drain(3.0))
            last = self.telem.get("last_command") or {}
            if last.get("status", "").lower() not in ("accepted", "acceptedpartial"):
                raise ChargerError("%s refused: %s" % (action, last.get("status", "no reply")))
            return last

    def start(self):
        """Send RemoteStartTransaction.

        An Accepted reply is NOT proof of charging: on the live unit the contactor
        typically closes two to three minutes later (firmware anti-recycling window
        plus periodic renewal logic), and a start fired immediately after a stop can
        be accepted-but-blocked.  Whether the session actually armed is decided from
        telemetry by poll() / _resolve_pending(); callers must not report success
        from this return value.

        Payload (proven on the live unit 2026-11-28 from report byte 3, "connected"):
        the firmware JSON validator type-checks every member - "connector" must be an
        UNQUOTED number, "chargerid" a quoted string, and all four members
        (chargerid / connector / idtag / time) must be present, or the reply is
        Rejected before the session state is even considered.
        """
        body = ('{"chargerid":"%s","connector":%s,"idtag":"1000","time":%d}'
                % (self.station_id, int(self.connector), int(time.time())))
        last = self._command("RemoteStartTransaction", body)
        self._pending = {"kind": "start", "at": time.monotonic()}
        return last

    def stop(self):
        """Send RemoteStopTransaction.

        Accepted is not proof here either: a remote stop leaves an internal
        "session active" flag set in the firmware, which clears by itself only when
        the plug flag clears or a periodic supervision loop runs - that is exactly
        why back-to-back stop-then-start can fail to arm.  poll() /
        _resolve_pending() confirms the stop from telemetry (current back to ~0 and
        report byte no longer 2) and logs the observed latency, and the timestamp
        recorded here drives the host-side anti-recycling cooldown in start_guard().
        """
        body = '{"chargerid":"%s","connector":%s}' % (self.station_id, int(self.connector))
        last = self._command("RemoteStopTransaction", body)
        now = time.monotonic()
        self._last_stop = now
        self._pending = {"kind": "stop", "at": now}
        return last
