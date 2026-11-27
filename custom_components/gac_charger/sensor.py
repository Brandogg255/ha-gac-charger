"""Sensors for the GAC wallbox."""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity, SensorEntityDescription
from homeassistant.const import (
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import GacChargerCoordinator
from .entity import GacEntity

SENSORS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(key="state", name="Charger status", icon="mdi:ev-station"),
        # The device's own session state, as a slug (this is the sensor a
        # dashboard/automation should read): the JSON StatusNotification text
        # when present, else the 0x54 telemetry report byte B[25] mapped by
        # protocol.REPORT_CODE_SLUG -> 0 idle, 1 preparing, 2 charging,
        # 3 connected, 4 fault.  0, 2 and 3 are OBSERVED on the live unit
        # 2026-11-27 (3 = cable plugged in, LED flashing yellow, not charging),
        # 1 and 4 are proven
        # in the firmware; any other code yields "unknown" with the raw code in
        # the report_code diagnostic sensor and the wording in state_detail
        # below.  Nothing is ever guessed into a slug.
    SensorEntityDescription(
        key="state_detail", name="Charger status detail", entity_category="diagnostic",
        icon="mdi:information-outline"),
        # Honest explanation of where the slug came from ("preparing (device
        # code 1)", "unknown (device code 14)", "from JSON StatusNotification").
    SensorEntityDescription(
        key="volts", name="Line voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class="voltage", state_class="measurement"),
    SensorEntityDescription(
        key="rated_v", name="Recorded voltage (candidate)", entity_category="diagnostic",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT),
        # NOT a rating: block 01 B[4..7] is session-record slot 0x20004080;
        # neither its producer nor a consumer is identified (address-checked:
        # the MeterValues JSON does NOT read it) and it grows during charging
        # (229.0 idle -> 452.0+ charging), so it is kept as a labelled
        # candidate, never presented as "rated voltage".
    SensorEntityDescription(
        key="v2_raw", name="Second voltage reading (raw, unpinned)",
        entity_category="diagnostic", icon="mdi:gauge"),
        # block 03 [Q+0]: stable 2072-2074 in idle AND charging while the block 1
        # sensor moves 2430-2470.  Which physical node it measures is unresolved,
        # so it is exposed raw next to "Line voltage" instead of being averaged
        # or hidden.
    SensorEntityDescription(
        key="energy_session_raw", name="Session energy (raw counter)",
        entity_category="diagnostic", state_class="total", icon="mdi:lightning-bolt"),
        # state_class TOTAL = a running meter that legitimately resets: this
        # one is zeroed by the session task at session start (rs_mk
        # 0x080070CE-70D6) -> per-session, NOT a total meter.  The firmware
        # multiplies it by 100 for its JSON "energy" key (FUN_08006754 line
        # 7323); the wire unit is unpinned, so raw.  There is no
        # total/lifetime meter in any status record.
        # STILL OPEN (not guessed): on 2026-11-27 this read 0 after 46 s of
        # ~3.8 kW charging (a later sample in the same session read 2 at 233 s),
        # so neither the unit nor the update period is confirmed.  No kWh scale
        # is applied to it anywhere.
    SensorEntityDescription(
        key="session_time_raw", name="Session time counter (raw)",
        entity_category="diagnostic", state_class="total",
        icon="mdi:timer-outline"),
        # telemetry B[20..23] (0x200040E0); the JSON "time" key reads this same
        # dword (FUN_08006754 line 7331); zeroed at session start; unit
        # candidate seconds, unpinned, so exposed raw.
    SensorEntityDescription(
        key="amps", name="Current to car",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class="current", state_class="measurement"),
    SensorEntityDescription(
        key="watts", name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class="power", state_class="measurement"),
    SensorEntityDescription(
        key="energy_kwh", name="Energy this session (JSON-reported)",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class="energy", state_class="total",
        suggested_display_precision=2),
        # Session-scoped JSON meter; state_class TOTAL because it legitimately
        # resets: the firmware zeroes the session counters at session start
        # (rs_mk 0x080070CE-70D6).  No total/lifetime meter exists on the wire.
    SensorEntityDescription(
        key="limit_a", name="Current limit",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class="current"),
    SensorEntityDescription(
        key="temp_c", name="Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class="temperature", state_class="measurement"),
    SensorEntityDescription(
        key="uptime_s", name="Uptime", entity_category="diagnostic",
        native_unit_of_measurement=UnitOfTime.SECONDS, device_class="duration",
        icon="mdi:timer-outline"),
    SensorEntityDescription(
        key="cfg_rev", name="Config revision", entity_category="diagnostic",
        icon="mdi:file-document-variant-outline"),
    SensorEntityDescription(
        key="plug_present", name="Plug present", entity_category="diagnostic",
        icon="mdi:ev-plug-type2"),
        # telemetry B[24] = byte 0x2000403A maintained by the control-pilot task
    SensorEntityDescription(
        key="report_code", name="Report status code", entity_category="diagnostic",
        icon="mdi:information-outline"),
        # raw device code from telemetry B[25] (0x20004050+gun).  Named here: 0
        # idle, 2 charging and 3 connected OBSERVED on the live unit 2026-11-27
        # (3 = cable in, LED flashing yellow, 0.03 A / 7 W, unplug took it 3 ->
        # 0), 1 preparing and 4 fault proven in the firmware.  Codes with no
        # evidence stay raw and unlabelled here.
    SensorEntityDescription(
        key="cp_state_raw", name="CP pilot byte (raw, candidate 0.1 V)",
        entity_category="diagnostic", icon="mdi:waveform"),
        # block 03 dword 3 carries one RAM byte (0x20000002) in its last byte:
        # 116 idle -> 60 charging; matches the "CP_changeto6v_timeout" fault
        # vocabulary, so likely pilot x0.1 V.  Top three bytes structurally zero.
    SensorEntityDescription(
        key="auto_charge_interlock", name="Auto-charge interlock",
        entity_category="diagnostic", icon="mdi:shield-check-outline"),
        # block 04 input state index 7 (0x200083C7), read by the session task as
        # the auto-start condition; debounce state 0 low / 1 high / 2 mixed
    SensorEntityDescription(
        key="fault_code", name="Fault code", entity_category="diagnostic",
        icon="mdi:alert-outline"),
    SensorEntityDescription(
        key="version", name="Firmware", entity_category="diagnostic",
        icon="mdi:chip"),
)


async def async_setup_entry(hass: HomeAssistant, entry, async_add: AddEntitiesCallback) -> None:
    coordinator: GacChargerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add(GacSensor(coordinator, desc) for desc in SENSORS)


class GacSensor(GacEntity, SensorEntity):
    def __init__(self, coordinator, description: SensorEntityDescription) -> None:
        super().__init__(coordinator, description.key, description.name, description.icon)
        self.entity_description = description
        self._attr_native_unit_of_measurement = description.native_unit_of_measurement
        self._attr_state_class = description.state_class

    @property
    def native_value(self):
        data = self.coordinator.data or {}
        value = data.get(self._key)
        if self._key == "fault_code" and value in (None, "NoError"):
            return "none"
        if self._key == "plug_present":
            if value is None:
                return None
            return "present" if value else "absent"
        if self._key == "auto_charge_interlock":
            return {0: "low (0)", 1: "high (1)", 2: "mixed (2)"}.get(value)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, float):
            return round(value, 2)
        return value
