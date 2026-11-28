"""Data coordinator: owns the single TCP session to the wallbox."""
from __future__ import annotations

import logging

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_CHARGER_ID,
    CONF_CONNECTOR,
    CONF_HOST,
    CONF_KEY,
    CONF_MAX_AMPS,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    CONF_STATION_ID,
    DEFAULT_CHARGER_ID,
    DEFAULT_CONNECTOR,
    DEFAULT_KEY,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STATION_ID,
    DOMAIN,
    FIRMWARE_MAX_AMPS,
    FIRMWARE_MIN_AMPS,
)
from .protocol import ChargerError, GacChargerClient

_LOGGER = logging.getLogger(__name__)


class GacChargerCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, entry):
        self.entry = entry
        self.client = GacChargerClient(
            entry.data.get(CONF_HOST),
            entry.data.get(CONF_PORT, DEFAULT_PORT),
            entry.data.get(CONF_STATION_ID, DEFAULT_STATION_ID),
            entry.data.get(CONF_CONNECTOR, DEFAULT_CONNECTOR),
            entry.data.get(CONF_CHARGER_ID, DEFAULT_CHARGER_ID),
            entry.data.get(CONF_KEY, DEFAULT_KEY),
        )
        self._interval = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        self.max_amps = float(entry.options.get(CONF_MAX_AMPS, entry.data.get(CONF_MAX_AMPS, 32.0)))
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=self._interval),
            config_entry=entry,
        )

    # ------------------------------------------------------------- lifecycle
    async def async_setup(self):
        try:
            await self.hass.async_add_executor_job(self.client.connect)
        except (ChargerError, OSError) as err:
            raise ConfigEntryNotReady("cannot reach charger: %s" % err) from err

    async def _async_update_data(self):
        try:
            return await self.hass.async_add_executor_job(self.client.poll)
        except (ChargerError, OSError) as err:
            self.client.close()
            raise UpdateFailed(str(err)) from err

    async def async_shutdown(self):
        await self.hass.async_add_executor_job(self.client.close)
        await super().async_shutdown()

    # --------------------------------------------------------------- actions
    async def async_set_amps(self, amps: float):
        if not (FIRMWARE_MIN_AMPS <= amps <= FIRMWARE_MAX_AMPS):
            raise HomeAssistantError(
                "charger firmware only accepts %.1f-%.1f A" % (FIRMWARE_MIN_AMPS, FIRMWARE_MAX_AMPS))
        if amps > self.max_amps:
            raise HomeAssistantError(
                "%.1f A exceeds the configured ceiling of %.1f A - raise the ceiling option "
                "only if the cable and circuit are rated for it" % (amps, self.max_amps))
        try:
            res = await self.hass.async_add_executor_job(
                self.client.set_amps, amps, FIRMWARE_MIN_AMPS, FIRMWARE_MAX_AMPS)
        except (ChargerError, OSError) as err:
            raise HomeAssistantError("current limit change failed: %s" % err) from err
        _LOGGER.info("current limit set to %.1f A (%s)", amps, res)
        await self.async_request_refresh()
        return res

    async def async_start(self):
        try:
            res = await self.hass.async_add_executor_job(self.client.start)
        except (ChargerError, OSError) as err:
            raise HomeAssistantError("remote start failed: %s" % err) from err
        # The reply only says the charger TOOK the request.  On this firmware the
        # contactor typically closes two to three minutes later, so nothing here is
        # reported as success: the client marks the session "starting" and each
        # following poll decides from telemetry whether it armed, settling the
        # entity to charging, or back to the device's own state if it never did.
        _LOGGER.info("gac: RemoteStart reply '%s' - arming is decided from telemetry, "
                     "not from this reply", res.get("status"))
        await self.async_request_refresh()
        return res

    async def async_stop(self):
        try:
            res = await self.hass.async_add_executor_job(self.client.stop)
        except (ChargerError, OSError) as err:
            raise HomeAssistantError("remote stop failed: %s" % err) from err
        # Same rule in the other direction: the stop reply proves nothing, and the
        # firmware keeps its session-active flag set after a remote stop.  poll()
        # confirms from telemetry and logs the command-to-confirmed latency; the
        # timestamp the client recorded also arms the host-side anti-recycling
        # cooldown that start_guard() enforces on the next turn_on.
        _LOGGER.info("gac: RemoteStop reply '%s' - the stop is confirmed from telemetry, "
                     "not from this reply", res.get("status"))
        await self.async_request_refresh()
        return res
