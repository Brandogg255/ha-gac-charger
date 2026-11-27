"""Offline tests for the GAC wallbox protocol layer.

No network access and no Home Assistant needed:
  python tests/test_protocol.py

The fixture in tests/fixtures/accepted_config_frames.txt is the real set of 8
config-download frames the live unit accepted on 2026-11-26 (charger_cfg.py
--set 10.0, 32.0 A -> 10.0 A, verified by reading the value back).  Rebuilding
that exact byte sequence is the regression test for the write path.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "custom_components", "gac_charger"))

import protocol  # noqa: E402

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

    # 5. parsing: round-trip a status block 1 record through the decoder
    body = bytes([0x5A, 0x01, 0x20, 0x01]) + (2300).to_bytes(4, "big") + \
        (2443).to_bytes(4, "big") + bytes([0x02]) + b"\x00\x00\x00\x64" + b"\x00" * 13
    rec = protocol.add_crc(body)
    client = protocol.GacChargerClient("0.0.0.0")
    client._binary(rec)
    check("status block 1: rated 230.0 V parsed", client.telem.get("rated_v") == 230.0)
    check("status block 1: measured 244.3 V parsed", client.telem.get("volts") == 244.3)
    check("status block 1: state code 2 parsed", client.telem.get("state_code") == 2)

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
    check("state is decoded as text", snap3.get("state") in (
        "idle", "preparing", "charging", "finishing", "suspended", "fault", "unavailable", "unknown"))

    print()
    print("RESULT:", "all checks passed" if not failures else "FAILED %s" % failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
