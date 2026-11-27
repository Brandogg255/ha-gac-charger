"""Base entity for the GAC wallbox integration."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import GacChargerCoordinator


class GacEntity(CoordinatorEntity):
    """Shared identity and availability for every entity of one charger."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: GacChargerCoordinator, key: str, name: str,
                 icon: str | None = None) -> None:
        super().__init__(coordinator)
        self._key = key
        self._entry_id = coordinator.entry.entry_id
        self._attr_unique_id = f"{self._entry_id}-{key}"
        self._attr_name = name
        if icon:
            self._attr_icon = icon
        host = coordinator.entry.data.get("host")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._entry_id)},
            name="GAC wallbox",
            manufacturer="GAC",
            model="CC08 AC wallbox (X-C13SG)",
            sw_version=(coordinator.data or {}).get("version"),
            configuration_url=f"http://{host}/",
        )

    @property
    def available(self) -> bool:
        return bool(self.coordinator.data) and self.coordinator.data.get("connected", False)
