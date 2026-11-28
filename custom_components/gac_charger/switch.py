"""Charging session switch: on = remote start, off = remote stop.

Two facts from the live unit drive this entity (see protocol.py, session-rules
block, for the evidence):

  * A RemoteStart IS accepted at report byte 3 ("connected": cable in, contactor
    open) and at byte 1 ("preparing"), and the unit really does start charging -
    but typically two to three MINUTES later, because the firmware holds a ~180 s
    anti-recycling window plus periodic renewal logic.  So this entity gates a
    start on state, on the cable being present, and on a host-side cooldown after
    our own remote stop (protocol.START_COOLDOWN_S); the firmware itself does not
    expose that window, so refusing to fight it is our job.

  * The reply status NEVER says whether the session armed or stopped.  is_on is
    therefore telemetry-only: ON only while the 0x54 record shows current above
    protocol.ARM_AMPS and/or report byte 2.  Between the Accepted reply and the
    contactor closing, poll() marks the snapshot "starting" and the switch still
    reads OFF; if the session never arms, the snapshot falls back to the device's
    own state (usually "connected") after protocol.START_SETTLE_S and the switch
    stays OFF - it cannot get stuck as charging.
"""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import protocol
from .const import CHARGING_STATES, DOMAIN
from .coordinator import GacChargerCoordinator
from .entity import GacEntity

_LOGGER = logging.getLogger(__name__)

# Snapshot keys worth surfacing on the switch, so the UI can show what the
# integration is waiting for instead of a bare OFF.
_ATTR_KEYS = ("pending_action", "seconds_since_stop", "start_result",
              "stop_result", "report_code", "state_detail")


async def async_setup_entry(hass: HomeAssistant, entry, async_add) -> None:
    coordinator: GacChargerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add([GacChargingSwitch(coordinator)])


class GacChargingSwitch(GacEntity, SwitchEntity):
    def __init__(self, coordinator: GacChargerCoordinator) -> None:
        super().__init__(coordinator, "charging", "Charging session", "mdi:ev-station")

    @property
    def is_on(self) -> bool:
        # Telemetry-only: "charging" is the device's own report byte 2 / current
        # above ARM_AMPS.  "starting" and "connected" deliberately read OFF.
        return (self.coordinator.data or {}).get("state") in CHARGING_STATES

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        return {k: data.get(k) for k in _ATTR_KEYS if data.get(k) is not None}

    async def async_turn_on(self, **kwargs) -> None:
        data = self.coordinator.data or {}
        # Gating lives in protocol.start_guard (pure, offline-tested by
        # tests/test_protocol.py) so the entity cannot drift from the facts.
        reason = protocol.start_guard(data.get("state"),
                                      data.get("seconds_since_stop"),
                                      data.get("plug_present"))
        if reason:
            _LOGGER.warning("gac: remote start refused: %s", reason)
            raise HomeAssistantError(reason)
        # Returns as soon as the charger has answered.  Whether the session armed
        # is settled from telemetry by the coordinator's next polls.
        await self.coordinator.async_start()

    async def async_turn_off(self, **kwargs) -> None:
        # The stop reply is not proof either: poll() confirms the stop from
        # telemetry (current ~0 and report byte no longer 2) and logs the observed
        # latency, and this arms the host-side anti-recycling cooldown.
        await self.coordinator.async_stop()
