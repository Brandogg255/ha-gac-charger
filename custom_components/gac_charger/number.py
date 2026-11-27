"""Current-limit number entity (this writes one flash page per change)."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, FIRMWARE_MIN_AMPS
from .coordinator import GacChargerCoordinator
from .entity import GacEntity


async def async_setup_entry(hass: HomeAssistant, entry, async_add: AddEntitiesCallback) -> None:
    coordinator: GacChargerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add([GacLimitNumber(coordinator)])


class GacLimitNumber(GacEntity, NumberEntity):
    _attr_step = 0.5
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = "A"
    _attr_icon = "mdi:current-ac"

    def __init__(self, coordinator: GacChargerCoordinator) -> None:
        super().__init__(coordinator, "limit_set", "Current limit setting", "mdi:current-ac")
        self._attr_native_min_value = FIRMWARE_MIN_AMPS
        self._attr_native_max_value = coordinator.max_amps

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data or {}
        return data.get("limit_a")

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_amps(float(value))
