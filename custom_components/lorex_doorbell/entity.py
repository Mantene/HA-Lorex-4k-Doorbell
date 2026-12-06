"""Base entity for the Lorex 4K Doorbell integration."""

from __future__ import annotations

from homeassistant.helpers.entity import Entity

from .coordinator import LorexDoorbellCoordinator


class LorexDoorbellEntity(Entity):
    """Common base class for all Lorex 4K Doorbell entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: LorexDoorbellCoordinator, key: str) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.unique_device_id}_{key}"
        self._attr_device_info = coordinator.ha_device_info

    @property
    def available(self) -> bool:
        """Return True if the doorbell control channel is connected."""
        return self.coordinator.available

    async def async_added_to_hass(self) -> None:
        """Subscribe to push coordinator updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )
