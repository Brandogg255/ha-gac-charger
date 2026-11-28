"""Constants for the GAC AC wallbox integration."""

DOMAIN = "gac_charger"
PLATFORMS = ["sensor", "binary_sensor", "number", "switch"]

CONF_HOST = "host"
CONF_PORT = "port"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_MAX_AMPS = "max_amps"
CONF_STATION_ID = "station_id"
CONF_CONNECTOR = "connector"
CONF_CHARGER_ID = "charger_id"
CONF_KEY = "key"
CONF_ALLOW_OVER_AMPS = "allow_over_max"

DEFAULT_PORT = 8899
DEFAULT_SCAN_INTERVAL = 5
DEFAULT_MAX_AMPS = 32.0
DEFAULT_STATION_ID = "31260717116"
DEFAULT_CONNECTOR = "1"
DEFAULT_CHARGER_ID = "3"
DEFAULT_KEY = "123456"

FIRMWARE_MIN_AMPS = 6.0
FIRMWARE_MAX_AMPS = 80.0

# Legacy OCPP-ish connector vocabulary, kept only because it documents where the
# early naming came from.  It is NOT the device's own report-status byte and no
# entity uses it: the device codes differ (its fault code is 4, not 5, and it
# has never been seen reporting "finishing").  The real map lives in
# protocol.REPORT_CODE_SLUG / REPORT_CODE_TEXT.
OCC_STATES = {
    0: "idle",
    1: "preparing",
    2: "charging",
    3: "finishing",
    4: "suspended",
    5: "fault",
    6: "unavailable",
}
# State slugs are produced by protocol.poll() from the 0x54 report byte
# (0 idle, 1 preparing, 2 charging, 3 connected, 4 fault - others "unknown") or,
# when present, from the module's JSON StatusNotification text.  "charging" must
# stay here: the live unit reports device code 2 while charging (observed
# 2026-11-27), so the charging switch reads ON from the binary telemetry path
# alone.  "connected" (device code 3 - cable plugged in, LED flashing yellow,
# 0.03 A / 7 W, session counters frozen; observed 2026-11-27, and unplug took it
# 3 -> 0) must stay OUT of both tuples: the charging switch reads OFF for a
# plugged-in-but-not-charging connector and the fault sensor is not triggered by
# it.  tests/test_protocol.py asserts both.  "connected" is nevertheless a
# STARTABLE state: a RemoteStart from code 3 was Accepted and the unit resumed
# charging (live test 2026-11-28) - see protocol.STARTABLE_SLUGS, which is what
# the charging switch gates turn_on on.  The transitional slugs "starting" and
# "stopping" are set by the client while one of our own commands waits for
# telemetry proof; they stay OUT of CHARGING_STATES so the switch reads OFF
# until charging is actually observed.
CHARGING_STATES = ("charging", "finishing")
FAULT_STATES = ("fault",)

ERROR_TEXT = {
    "NoError": "",
    "OverVoltage": "over voltage",
    "OverCurrent": "over current",
    "OverCurrentShort": "short circuit",
    "PowerShareFailure": "power sharing fault",
    "LossOfPhaseSupply": "loss of phase supply",
    "EmergencyStop": "emergency stop",
    "EVDisconnected": "car disconnected",
    "GroundFailure": "ground fault",
    "HighTemperature": "over temperature",
    "ConnectorLockFailure": "connector lock fault",
    "UnlockFailed": "unlock failed",
}
