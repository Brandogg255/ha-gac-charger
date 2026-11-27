"""Offline tests for the GAC wallbox protocol layer.

No network access and no Home Assistant needed:
  python tests/test_protocol.py

The fixture in tests/fixtures/accepted_config_frames.txt is the real set of 8
config-download frames the live unit accepted on 2026-11-26 (charger_cfg.py
--set 10.0, 32.0 A -> 10.0 A, verified by reading the value back).  Rebuilding
that exact byte sequence is the regression test for the write path.
"""
import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "custom_components", "gac_charger"))

import protocol  # noqa: E402
import const  # noqa: E402  (pure constants, no Home Assistant imports - same dir)

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                   "accepted_config_frames.txt")


def load_fixture():
    frames = {}
    for line in open(FIX, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        idx, hexstr = line.split()
        frames[int(idx)] = bytes.fromhex(hexstr)
    return frames


def main():
    failures = []

    def check(name, cond, detail=""):
        print(("PASS  " if cond else "FAIL  ") + name + ("  " + detail if detail else ""))
        if not cond:
            failures.append(name)

    # 1. CRC self-test vector (MODBUS check value 0x4B37, appended low byte first
    #    which is why captured frames show "37 4B")
    check("crc16('123456789') == 0x4B37", protocol.crc16(b"123456789") == 0x4B37)
    check("CRC appended low then high",
          protocol.add_crc(b"123456789")[-2:] == b"\x37\x4b")

    accepted = load_fixture()
    check("fixture has 8 frames", sorted(accepted) == list(range(1, 9)))
    check("every accepted frame passes its own CRC",
          all(protocol.frame_ok(f) for f in accepted.values()))

    # 2. the config blocks as the charger reports them
    cfg = {k: v[4:30] for k, v in accepted.items()}
    check("block 1 magic is 5A5A5A0F", cfg[1][:4] == bytes.fromhex("5a5a5a0f"))
    check("all payloads are 26 bytes", all(len(v) == 26 for v in cfg.values()))
    check("block 7 carries 10.0 A in the fixture",
          int.from_bytes(cfg[7][12:14], "big") == 100)

    # 3. rebuilding the accepted set byte for byte
    rebuilt = protocol.build_write_frames(cfg, 10.0)
    check("10.0 A rebuild reproduces the accepted frames exactly",
          rebuilt == [accepted[k] for k in range(1, 9)])

    # 4. a different value touches only the limit field and the CRC
    other = protocol.build_write_frames(cfg, 16.0)
    diff_ok = True
    for sub in range(1, 9):
        touched = [i for i in range(32) if other[sub - 1][i] != accepted[sub][i]]
        if sub == 7:
            diff_ok &= set(touched) <= {16, 17, 30, 31} and 17 in touched
        else:
            diff_ok &= (touched == [])
    check("16.0 A changes only block 7 B[16..17] plus CRC", diff_ok)
    check("16.0 A block 7 field reads 160",
          int.from_bytes(other[6][16:18], "big") == 160)
    check("rebuilt frames validate their own CRC",
          all(protocol.frame_ok(f) for f in other))

    # 5. parsing: round-trip a synthetic status block 1 record through the
    #    decoder.  NOTE: the old version of this test asserted a "state code"
    #    at block 1 p[8] and a "rated" voltage at p[0].  The disassembly (see
    #    confirmed_findings/status-frame-decode.md) proves block 1 has NO state
    #    byte at all - p[8] is the top byte of the current dword - and that the
    #    p[0] slot is a session-record value, not a rating.  Asserting those
    #    old labels would now assert facts the firmware does not have, so they
    #    are replaced by the corrected decode (numbers below are fed in by us,
    #    so every expectation is exactly known).
    body = bytes([0x5A, 0x01, 0x20, 0x01]) + (2300).to_bytes(4, "big") + \
        (2443).to_bytes(4, "big") + (250).to_bytes(4, "big") + \
        (100000).to_bytes(8, "big") + b"\x00" * 6
    rec = protocol.add_crc(body)
    client = protocol.GacChargerClient("0.0.0.0")
    client._binary(rec)
    check("status block 1: slot raw 2300 parsed (candidate field, raw)",
          client.telem.get("recorded_v_raw") == 2300)
    check("status block 1: candidate rated_v = raw/10 = 230.0",
          client.telem.get("rated_v") == 230.0)
    check("status block 1: measured 244.3 V parsed", client.telem.get("volts") == 244.3)
    check("status block 1: current 2.50 A parsed (x100)", client.telem.get("amps") == 2.5)
    check("status block 1: uptime 100.0 s from full BE64 ms tick",
          client.telem.get("uptime_s") == 100.0)
    check("status block 1: no state invented (no report byte exists in it)",
          client.telem.get("report_code") is None)

    # 6. parsing the real config frames sets limit and revision
    client2 = protocol.GacChargerClient("0.0.0.0")
    for k in range(1, 9):
        client2._binary(accepted[k])
    check("config parse: limit 10.0 A", client2.telem.get("limit_a") == 10.0)
    check("config parse: revision 22", client2.telem.get("cfg_rev") == 22)

    # 7. a JSON bound-session reply is understood
    client2._json(b'[3, "1", "boot", {"status":"Accepted"}]')
    client2._json(b'[2, "t1", "RemoteStopTransaction", {"status":"Rejected"}]')
    check("json: command reply captured",
          (client2.telem.get("last_command") or {}).get("status") == "Rejected")

    # 8. poll() asks for the config blocks, otherwise the limit/revision sensors
    #    stay unknown forever.  Stubbed transport, no socket, no waiting.
    class FakeClient(protocol.GacChargerClient):
        def __init__(self, accepted):
            super().__init__("0.0.0.0")
            self._sock = object()
            self.bind = lambda: None
            self._accepted = accepted
            self.requested = []

        def _ask(self, payload, wait, label=""):
            self.requested.append(payload)
            if payload == protocol.FR_CONFIG:
                return [self._accepted[k] for k in range(1, 9)]
            return []

    fc = FakeClient(accepted)
    snap1 = fc.poll()
    snap2 = fc.poll()
    check("poll 1 reads the config blocks", protocol.FR_CONFIG in fc.requested)
    check("poll 1 returns the limit", snap1.get("limit_a") == 10.0)
    check("poll 1 returns the config revision", snap1.get("cfg_rev") == 22)
    check("poll 2 does not re-read config (cadence respected)",
          fc.requested.count(protocol.FR_CONFIG) == 1)
    snap3 = fc.poll()
    check("state honest without telemetry: 'unknown' (never a fake 'idle'/'charging')",
          snap3.get("state") == "unknown")
    check("state_detail explains where state comes from",
          "telemetry" in (snap3.get("state_detail") or ""))

    # 9. the real charging-burst fixture (four captured frames, block 02 x4).
    #    Only CERTAIN decodes are asserted here - see the findings doc for what
    #    is not yet certain (block 03 units, which of the firmware's two code-3
    #    write sites means "connected", and any code we have never seen).  This
    #    burst is 0x50 status frames only, so it carries no report byte; the
    #    report-code checks are in section 10b below.
    CHFIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                         "charging_status_frames.txt")
    burst = [bytes.fromhex(l.strip()) for l in open(CHFIX, encoding="utf-8")
             if l.strip() and not l.startswith("#")]
    check("charging fixture has 7 records (01, 03, 04, 02 x4)", len(burst) == 7)
    check("every captured frame passes CRC-16/MODBUS (validator FUN_08011b54 scheme)",
          all(protocol.frame_ok(f) for f in burst))
    client3 = protocol.GacChargerClient("0.0.0.0")
    for f in burst:
        client3._binary(f)
    t3 = client3.telem
    check("block 1 captured: line voltage 245.0 V (0x2000405C x10)",
          t3.get("volts") == 245.0)
    check("block 1 captured: current 15.41 A (0x20004064 x100, below the 16.0 A cap)",
          t3.get("amps") == 15.41)
    check("block 1 captured: session-record slot raw 4520 (grows in session, NOT a rating)",
          t3.get("recorded_v_raw") == 4520)
    check("block 1 captured: uptime 14113.275 s (BE64 ms tick 0xd759fb)",
          t3.get("uptime_s") == 14113.275)
    check("block 3 captured: five raw dwords [2073, 1462, 60, 126, 592] (units unpinned)",
          t3.get("status3_raw") == [2073, 1462, 60, 126, 592])
    check("block 3 captured: CP-candidate byte = 60 while charging (116 idle)",
          t3.get("cp_state_raw") == 60)
    check("block 4 captured: nine input states verbatim [0,0,0,0,1,0,0,1,1]",
          t3.get("input_states") == [0, 0, 0, 0, 1, 0, 0, 1, 1])
    check("block 4 captured: auto-charge interlock state = 1",
          t3.get("auto_charge_interlock") == 1)
    check("block 2 captured: announcement requests poll of 0x53",
          t3.get("announcement_cmd") == 0x53)
    check("no report code after 0x50 status frames alone (state stays unresolved)",
          t3.get("report_code") is None)

    # 10. telemetry (0x54) decoder round-trip on a frame WE build (parse test,
    #     not a device-fact test): scaling per FUN_0800f2c8.
    tbody = bytes([0x5A, 0x04, 0x20, 0x00]) + (2450).to_bytes(4, "big") + \
        (1541).to_bytes(4, "big") + (3775).to_bytes(4, "big") + \
        (7).to_bytes(4, "big") + (592).to_bytes(4, "big") + \
        bytes([0x01, 0x01, 0x00, 0x00]) + (9).to_bytes(2, "big")
    client4 = protocol.GacChargerClient("0.0.0.0")
    client4._binary(protocol.add_crc(tbody))
    t4 = client4.telem
    check("telemetry: 245.0 V / 15.41 A / 3775 W firmware-computed",
          (t4.get("volts"), t4.get("amps"), t4.get("watts")) == (245.0, 15.41, 3775))
    check("telemetry: session energy raw 7 + session time raw 592 kept raw (units unpinned)",
          (t4.get("energy_session_raw"), t4.get("session_time_raw")) == (7, 592))
    check("telemetry: plug present + report code 1 -> 'preparing'",
          t4.get("plug_present") is True and t4.get("report_text") == "preparing (device code 1)")
    class TelFeed(protocol.GacChargerClient):
        def __init__(self, frame):
            super().__init__("0.0.0.0")
            self._sock = object()
            self.bind = lambda: None
            self._frame = frame

        def _ask(self, payload, wait, label=""):
            return [self._frame] if payload == protocol.FR_TELEM else []

    client5 = TelFeed(protocol.add_crc(tbody))
    client5._json(b'[2, "u1", "StatusNotification", {"status":"Charging"}]')
    snap4 = client5.poll()
    check("JSON StatusNotification path drives state (wins over the numeric byte)",
          snap4.get("state") == "charging")
    snap5 = TelFeed(protocol.add_crc(tbody)).poll()
    check("telemetry report code 1 -> slug 'preparing' (switch/fault matching intact)",
          snap5.get("state") == "preparing")
    check("state_detail keeps the firmware wording",
          snap5.get("state_detail") == "preparing (device code 1)")
    tbody_bad = tbody[:25] + bytes([14]) + tbody[26:]
    snap6 = TelFeed(protocol.add_crc(bytes(tbody_bad))).poll()
    check("unproven report code 14 stays 'unknown', never a made-up word",
          snap6.get("state") == "unknown" and "14" in (snap6.get("state_detail") or ""))
    check("code 14 has no entry in the report-code maps at all",
          14 not in protocol.REPORT_CODE_SLUG and 14 not in protocol.REPORT_CODE_TEXT)

    # 10b. the report-code map as OBSERVED on the live unit 2026-11-27 (see
    #      confirmed_findings/status-frame-decode.md):
    #        code 2 while actively charging: volts_x10 2471, amps_x100 1549,
    #          firmware power 3826 W, plug_present true, report_code 2
    #        code 0 with NOTHING plugged in: amps_x100 3, power 7 W,
    #          plug_present false, report_code 0, no session
    #        code 3 while plugged in but NOT charging - the unit's LED was
    #          FLASHING YELLOW, which the owner's manual calls "plugged in":
    #          amps_x100 3, power 7 W, plug_present true, report_code 3, session
    #          counters frozen (energy_raw 30, session_time 2852).  Unplugging
    #          the cable took the byte 3 -> 0 and plug_present went false.
    #      Codes 1 (preparing) and 4 (fault) are proven in the firmware itself.
    #      Every other code must stay unknown - no invented slugs, no invented words.
    check("named report codes are exactly 0, 1, 2, 3, 4 in both maps",
          sorted(protocol.REPORT_CODE_SLUG) == [0, 1, 2, 3, 4]
          and sorted(protocol.REPORT_CODE_TEXT) == [0, 1, 2, 3, 4])
    check("slug map and text map cover exactly the same codes (no half-named code)",
          sorted(protocol.REPORT_CODE_SLUG) == sorted(protocol.REPORT_CODE_TEXT))
    check("code 2 slug is a charging state, so the HA switch reads ON from 0x54 alone",
          protocol.REPORT_CODE_SLUG[2] in const.CHARGING_STATES)
    check("code 4 slug is a fault state for the fault binary sensor",
          protocol.REPORT_CODE_SLUG[4] in const.FAULT_STATES)
    # Code 3 = "connected", named on 2026-11-27 evening from two independent
    # pieces of evidence: (a) while the byte read 3 the unit's LED was FLASHING
    # YELLOW and the owner's manual legend says flashing yellow = plugged in
    # (cable connected, not charging), with telemetry plug_present true, 0.03 A,
    # 7 W and the session counters frozen (session_time 2852, energy_raw 30);
    # (b) unplugging the cable took the byte 3 -> 0 and the page went to
    # "idle (device code 0)" with plug absent.  RemoteStart while the byte was 3
    # was Rejected (firmware gate 0x08006156 wants 1 = preparing), which fits a
    # connected-but-not-startable state.  The firmware's two write sites for 3
    # (0x080074AC, 0x080077A0) are still unexplained - see the findings doc.
    check("code 3 maps to the 'connected' slug, not unknown",
          protocol.REPORT_CODE_SLUG.get(3) == "connected"
          and protocol.REPORT_CODE_TEXT.get(3) == "connected (device code 3)")
    check("code 3 'connected' is NOT a charging state, so the charging switch reads OFF",
          protocol.REPORT_CODE_SLUG[3] not in const.CHARGING_STATES)
    check("code 3 'connected' does NOT trigger the fault binary sensor",
          protocol.REPORT_CODE_SLUG[3] not in const.FAULT_STATES)
    check("code 0 keeps the 'idle' slug (now also backed by 'no cable present')",
          protocol.REPORT_CODE_SLUG[0] == "idle")
    check("every named slug is lowercase and underscore-safe (switch/fault matching intact)",
          all(isinstance(s, str) and s == s.strip().lower() and " " not in s
              for s in protocol.REPORT_CODE_SLUG.values()))
    for code, want_slug, want_detail in (
            (0, "idle", "idle (device code 0)"),          # OBSERVED, nothing plugged in
            (1, "preparing", "preparing (device code 1)"),  # proven in firmware
            (2, "charging", "charging (device code 2)"),    # OBSERVED while charging
            (3, "connected", "connected (device code 3)"),  # OBSERVED cable in, LED flashing yellow
            (4, "fault", "fault/forced (device code 4)")):  # proven in firmware
        tbody_c = tbody[:25] + bytes([code]) + tbody[26:]
        frame = protocol.add_crc(bytes(tbody_c))
        raw_client = protocol.GacChargerClient("0.0.0.0")
        raw_client._binary(frame)
        check("telemetry B[25]=%d parses report_code %d with labelled text" % (code, code),
              raw_client.telem.get("report_code") == code
              and raw_client.telem.get("report_text") == want_detail)
        snap_c = TelFeed(frame).poll()
        check("poll(): device code %d -> state slug '%s'" % (code, want_slug),
              snap_c.get("state") == want_slug and snap_c.get("state_detail") == want_detail)

    # the observed idle record: plug absent, 0.03 A, 7 W, code 0 (the volts slot
    # here is OUR synthetic value; the capture quoted in the findings doc did not
    # record it, so nothing about it is asserted)
    idle_body = (bytes([0x5A, 0x04, 0x20, 0x00]) + (2450).to_bytes(4, "big")
                 + (3).to_bytes(4, "big") + (7).to_bytes(4, "big")
                 + (0).to_bytes(4, "big") + (0).to_bytes(4, "big")
                 + bytes([0x00, 0x00, 0x00, 0x00]) + (0).to_bytes(2, "big"))
    idle_snap = TelFeed(protocol.add_crc(idle_body)).poll()
    check("observed idle record: code 0 + plug absent + 0.03 A -> 'idle' (was 'unknown')",
          idle_snap.get("state") == "idle" and idle_snap.get("plug_present") is False
          and idle_snap.get("amps") == 0.03 and idle_snap.get("watts") == 7)
    check("session energy raw 0 stays raw (no invented kWh scale)",
          idle_snap.get("energy_session_raw") == 0 and "energy_kwh" not in idle_snap)

    # the observed code-3 record, rebuilt from the values the live web app
    # logged (charger_history.csv, 93 rows 23:00:19-23:09:12 on 2026-11-27:
    # report_code 3, 0.03 A, 7 W, session_energy_raw 30) plus plug_present true
    # and session_time 2852 read off GET http://127.0.0.1:876/api/state while
    # the unit's LED was FLASHING YELLOW.  The volts are OUR synthetic value -
    # the CSV row carried 247.x but nothing about volts is asserted here.
    conn_body = (bytes([0x5A, 0x04, 0x20, 0x00]) + (2474).to_bytes(4, "big")
                 + (3).to_bytes(4, "big") + (7).to_bytes(4, "big")
                 + (30).to_bytes(4, "big") + (2852).to_bytes(4, "big")
                 + bytes([0x01, 0x03, 0x00, 0x00]) + (0).to_bytes(2, "big"))
    conn_snap = TelFeed(protocol.add_crc(conn_body)).poll()
    check("observed code-3 record: plug present + 0.03 A + 7 W -> 'connected', not unknown",
          conn_snap.get("state") == "connected"
          and conn_snap.get("state_detail") == "connected (device code 3)"
          and conn_snap.get("report_code") == 3
          and conn_snap.get("plug_present") is True
          and conn_snap.get("amps") == 0.03 and conn_snap.get("watts") == 7
          and conn_snap.get("energy_session_raw") == 30
          and conn_snap.get("session_time_raw") == 2852)
    # Entity logic, evaluated exactly the way switch.py / binary_sensor.py do it
    # (those files import Home Assistant, so the expressions are mirrored here):
    #   switch.is_on        -> state in CHARGING_STATES
    #   fault_sensor.is_on  -> fault_code not benign or state in FAULT_STATES
    check("charging switch reads OFF for 'connected' (switch.is_on expression)",
          (conn_snap.get("state") in const.CHARGING_STATES) is False)
    check("fault binary sensor stays OFF for 'connected' (binary_sensor.is_on expression)",
          (conn_snap.get("fault_code", "NoError") not in ("NoError", "none", None, "")
           or conn_snap.get("state") in const.FAULT_STATES) is False)
    check("charging switch still reads ON for code 2 (no regression from adding code 3)",
          (TelFeed(protocol.add_crc(bytes(tbody[:25] + bytes([2]) + tbody[26:]))).poll()
           .get("state") in const.CHARGING_STATES) is True)

    # switch.py only allows a remote start from "preparing" - matching what the
    # live unit did: RemoteStart while the report byte was 3 came back Rejected
    # (the firmware gate `cmp r0,#1` at 0x08006156 wants 1 = preparing).
    sw_path = os.path.join(ROOT, "custom_components", "gac_charger", "switch.py")
    gate = re.search(r'if state not in \(([^)]*)\):',
                     open(sw_path, encoding="utf-8").read())
    allowed = [w.strip().strip('"').strip("'")
               for w in (gate.group(1).split(",") if gate else []) if w.strip()]
    check("switch.py start gate accepts 'preparing' only, so 'connected' is refused (matches live Rejected)",
          allowed == ["preparing"] and "connected" not in allowed,
          "gate accepts %s" % (allowed,))

    # The live web page and this integration must show the same words for the
    # same code.  charger_web3.py is read as TEXT (never imported: importing it
    # would open a socket to the charger), and its REPORT_TEXT literal is
    # compared with protocol.REPORT_CODE_TEXT.
    web_src = os.path.join(os.path.dirname(ROOT), "charger_web3.py")
    if os.path.exists(web_src):
        web_map = None
        for node in ast.parse(open(web_src, encoding="utf-8").read()).body:
            if (isinstance(node, ast.Assign)
                    and getattr(node.targets[0], "id", "") == "REPORT_TEXT"):
                web_map = ast.literal_eval(node.value)
        check("charger_web3.py REPORT_TEXT == protocol.REPORT_CODE_TEXT (code paths do not drift)",
              web_map == protocol.REPORT_CODE_TEXT,
              "web map %s" % (web_map,))
    else:
        print("SKIP  charger_web3.py is not beside this repo: web-page map not compared")

    # JSON StatusNotification keeps precedence over the numeric byte (unchanged)
    js_feed = TelFeed(protocol.add_crc(bytes(tbody[:25] + bytes([2]) + tbody[26:])))
    js_feed._json(b'[2, "u2", "StatusNotification", {"status":"Preparing"}]')
    js_snap = js_feed.poll()
    check("JSON status wins over report code 2 (precedence unchanged)",
          js_snap.get("state") == "preparing"
          and js_snap.get("state_detail") == "from JSON StatusNotification")

    # 11. never emit command 0x53: the device's 0x53 handler writes
    #     SYSRESETREQ to AIRCR (0xE000ED0C <- 0x05FA0004) and reboots the MCU.
    request_cmds = [v for k, v in vars(protocol).items()
                    if k.startswith("FR_") and isinstance(v, str)]
    check("no outgoing frame uses command 0x53 (MCU reset)",
          all(bytes.fromhex(v)[6] != 0x53 for v in request_cmds))

    print()
    print("RESULT:", "all checks passed" if not failures else "FAILED %s" % failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
