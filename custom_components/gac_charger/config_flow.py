"""Config flow for the GAC wallbox integration."""
from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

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
    DEFAULT_MAX_AMPS,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STATION_ID,
    DOMAIN,
    FIRMWARE_MAX_AMPS,
    FIRMWARE_MIN_AMPS,
)
from .protocol import ChargerError, GacChargerClient

DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)),
        vol.Optional(CONF_STATION_ID, default=DEFAULT_STATION_ID): str,
    }
)

OPTION_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_MAX_AMPS, default=DEFAULT_MAX_AMPS): vol.All(
            vol.Coerce(float), vol.Range(min=FIRMWARE_MIN_AMPS, max=FIRMWARE_MAX_AMPS)),
        vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): vol.All(
            vol.Coerce(int), vol.Range(min=2, max=300)),
        vol.Optional(CONF_CONNECTOR, default=DEFAULT_CONNECTOR): str,
        vol.Optional(CONF_CHARGER_ID, default=DEFAULT_CHARGER_ID): str,
        vol.Optional(CONF_KEY, default=DEFAULT_KEY): str,
    }
)


class GacChargerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up a charger: host, port, station id."""

    VERSION = 1

    async def async_step_user(self, user_input=None) -> FlowResult:
        errors = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            self._async_abort_entries_match({CONF_HOST: host, CONF_PORT: port})
            client = GacChargerClient(host, port, user_input.get(CONF_STATION_ID, DEFAULT_STATION_ID))
            try:
                await self.hass.async_add_executor_job(client.connect)
                await self.hass.async_add_executor_job(client.poll)
            except (ChargerError, OSError) as err:
                errors["base"] = "cannot_connect"
                self.context["reason"] = str(err)
            finally:
                await self.hass.async_add_executor_job(client.close)
            if not errors:
                return self.async_create_entry(
                    title=f"GAC wallbox {host}",
                    data={**user_input, CONF_HOST: host, CONF_PORT: port,
                          CONF_MAX_AMPS: DEFAULT_MAX_AMPS},
                )
        return self.async_show_form(step_id="user", data_schema=DATA_SCHEMA, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        return GacOptionsFlow(config_entry)


try:  # HA 2024.6+
    from homeassistant.config_entries import OptionsFlowWithConfigEntry as _OptionsBase
except ImportError:  # pragma: no cover
    _OptionsBase = config_entries.OptionsFlow


class GacOptionsFlow(_OptionsBase):
    """Runtime options: current ceiling, poll interval, ids and key."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        super().__init__(config_entry)
        self._entry = config_entry

    async def async_step_init(self, user_input=None) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        cur = {**self._entry.data, **self._entry.options}
        schema = {
            k: cur.get(k, d)
            for (k, d) in (
                (CONF_MAX_AMPS, DEFAULT_MAX_AMPS),
                (CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                (CONF_CONNECTOR, DEFAULT_CONNECTOR),
                (CONF_CHARGER_ID, DEFAULT_CHARGER_ID),
                (CONF_KEY, DEFAULT_KEY),
            )
        }
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema({
                vol.Optional(CONF_MAX_AMPS, default=schema[CONF_MAX_AMPS]): vol.All(
                    vol.Coerce(float), vol.Range(min=FIRMWARE_MIN_AMPS, max=FIRMWARE_MAX_AMPS)),
                vol.Optional(CONF_SCAN_INTERVAL, default=schema[CONF_SCAN_INTERVAL]): vol.All(
                    vol.Coerce(int), vol.Range(min=2, max=300)),
                vol.Optional(CONF_CONNECTOR, default=schema[CONF_CONNECTOR]): str,
                vol.Optional(CONF_CHARGER_ID, default=schema[CONF_CHARGER_ID]): str,
                vol.Optional(CONF_KEY, default=schema[CONF_KEY]): str,
            })
        )
