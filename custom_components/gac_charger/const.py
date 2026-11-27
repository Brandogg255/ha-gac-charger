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

OCC_STATES = {
    0: "idle",
    1: "preparing",
    2: "charging",
    3: "finishing",
    4: "suspended",
    5: "fault",
    6: "unavailable",
}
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
