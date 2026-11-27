"""Binary sensors: link health and fault state."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, FAULT_STATES
from .coordinator import GacChargerCoordinator
from .entity import GacEntity


async def async_setup_entry(hass: HomeAssistant, entry, async_add: AddEntitiesCallback) -> None:
    coordinator: GacChargerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add([GacLinkSensor(coordinator), GacFaultSensor(coordinator)])


class GacLinkSensor(GacEntity, BinarySensorEntity):
    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "link", "Link", "mdi:lan-connect")
        self._attr_device_class = "connectivity"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data) and self.coordinator.data.get("connected", False)

    @property
    def available(self) -> bool:
        return True


class GacFaultSensor(GacEntity, BinarySensorEntity):
    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "fault", "Fault", "mdi:alert-octagon")
        self._attr_device_class = "problem"

    @property
    def is_on(self) -> bool:
        data = self.coordinator.data or {}
        return data.get("fault_code", "NoError") not in ("NoError", "none", None, "") \
            or data.get("state") in FAULT_STATES
