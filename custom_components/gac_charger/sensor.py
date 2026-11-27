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
    SensorEntityDescription(
        key="volts", name="Line voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class="voltage", state_class="measurement"),
    SensorEntityDescription(
        key="rated_v", name="Rated voltage", entity_category="diagnostic",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class="voltage"),
    SensorEntityDescription(
        key="amps", name="Current to car",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class="current", state_class="measurement"),
    SensorEntityDescription(
        key="watts", name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class="power", state_class="measurement"),
    SensorEntityDescription(
        key="energy_kwh", name="Energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class="energy", state_class="total",
        suggested_display_precision=2),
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
        if isinstance(value, float):
            return round(value, 2)
        return value
