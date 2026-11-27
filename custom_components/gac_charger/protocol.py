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
                    t["rated_v"] = be(p, 0, 4) / 10.0
                    t["volts"] = be(p, 4, 4) / 10.0
                    t["state_code"] = p[8] if len(p) > 8 else None
                    t["uptime_s"] = be(p, 12, 4) if len(p) > 15 else None
                elif sub == 3:
                    t["measurements_x10"] = [be(p, j, 4) / 10.0 for j in range(0, 20, 4)]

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
            code = t.get("state_code")
            t["state"] = {0: "idle", 1: "preparing", 2: "charging", 3: "finishing",
                          4: "suspended", 5: "fault", 6: "unavailable"}.get(code, "unknown")
            t["fault_code"] = t.get("fault_code", "NoError")
            if t.get("volts") is not None and t.get("amps") is not None:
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
        body = ('{"chargerid":"%s","connector":"%s","idtag":"1000","time":%d}'
                % (self.station_id, self.connector, int(time.time())))
        return self._command("RemoteStartTransaction", body)

    def stop(self):
        body = '{"chargerid":"%s","connector":"%s"}' % (self.station_id, self.connector)
        return self._command("RemoteStopTransaction", body)
