"""Charging session switch: on = remote start, off = remote stop."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CHARGING_STATES, DOMAIN
from .coordinator import GacChargerCoordinator
from .entity import GacEntity


async def async_setup_entry(hass: HomeAssistant, entry, async_add) -> None:
    coordinator: GacChargerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add([GacChargingSwitch(coordinator)])


class GacChargingSwitch(GacEntity, SwitchEntity):
    def __init__(self, coordinator: GacChargerCoordinator) -> None:
        super().__init__(coordinator, "charging", "Charging session", "mdi:ev-station")

    @property
    def is_on(self) -> bool:
        return (self.coordinator.data or {}).get("state") in CHARGING_STATES

    async def async_turn_on(self, **kwargs) -> None:
        state = (self.coordinator.data or {}).get("state")
        if state in CHARGING_STATES:
            return
        # The firmware accepts RemoteStart only while the report byte is 1
        # (preparing) - gate `cmp r0,#1` at 0x08006156.  A RemoteStart sent while
        # the byte was 3 ("connected": cable in, LED flashing yellow, 0.03 A)
        # came back Rejected on the live unit 2026-11-27, so "connected" stays
        # refused here instead of being attempted; is_on is already False for it
        # because "connected" is not in CHARGING_STATES.
        if state not in ("preparing",):
            raise HomeAssistantError(
                "the charger only accepts a remote start while the connector is preparing "
                "(cable plugged in, session not yet running); current state is '%s'" % state)
        await self.coordinator.async_start()

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_stop()
