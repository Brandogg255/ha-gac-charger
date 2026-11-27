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
import socket
import threading
import time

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
#                 charger_history.csv carry report_code 3 (0.03 A, 7 W, session
#                 counters frozen: energy_raw 30, session_time 2852) while the
#                 live page showed plug_present true and the unit's LED was
#                 FLASHING YELLOW.  The owner's manual legend says flashing
#                 yellow = plugged in (cable connected, not charging).  Pulling
#                 the cable took the byte 3 -> 0 with plug_present going false,
#                 so 3 really is "cable connected, no session running".
#                 Corroborating control-path evidence: RemoteStart while the byte
#                 was 3 came back Rejected, because the firmware gate at
#                 0x08006156 accepts only 1 (preparing) - see
#                 confirmed_findings/remote-stop-rejected-analysis.md.  So
#                 "connected" is neither a charging state (0.03 A, 7 W, frozen
#                 counters) nor a startable one.  The firmware writes 3 at two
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
                                         # while 3 was Rejected (gate wants 1)
    4: "fault/forced (device code 4)",   # FUN_0800a7b4 forces 4 when P+0x1F != 0
}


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
            # sensor stays OFF while the car is connected but not drawing.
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
            t["fault_code"] = t.get("fault_code", "NoError")
            if t.get("watts") is None and t.get("volts") is not None and t.get("amps") is not None:
                t["watts"] = round(t["volts"] * t["amps"], 1)
            t["connected"] = True
            t["last_seen"] = self._last_seen
            return t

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
        # The charger's JSON validator type-checks each member: "connector" must be
        # an UNQUOTED number (firmware rejects a quoted token before it looks at any
        # session state), while "chargerid" must be a quoted string.
        body = ('{"chargerid":"%s","connector":%s,"idtag":"1000","time":%d}'
                % (self.station_id, int(self.connector), int(time.time())))
        return self._command("RemoteStartTransaction", body)

    def stop(self):
        body = '{"chargerid":"%s","connector":%s}' % (self.station_id, int(self.connector))
        return self._command("RemoteStopTransaction", body)
