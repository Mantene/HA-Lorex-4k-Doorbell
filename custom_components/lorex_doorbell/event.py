"""Event platform for Lorex 4K Doorbell button presses."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LorexConfigEntry
from .const import EVENT_DOORBELL_RING
from .coordinator import LorexDoorbellCoordinator
from .entity import LorexDoorbellEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LorexConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Lorex doorbell press event entity."""
    coordinator = entry.runtime_data
    async_add_entities([LorexDoorbellEventEntity(coordinator)])


class LorexDoorbellEventEntity(LorexDoorbellEntity, EventEntity):
    """Event entity that fires 'ring' whenever the doorbell button is pressed."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = [EVENT_DOORBELL_RING]
    _attr_translation_key = "doorbell"

    def __init__(self, coordinator: LorexDoorbellCoordinator) -> None:
        super().__init__(coordinator, "doorbell_event")

    async def async_added_to_hass(self) -> None:
        """Subscribe to doorbell ring events."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_ring_listener(self._handle_ring)
        )

    @callback
    def _handle_ring(self, data: dict[str, Any]) -> None:
        """Fire the Home Assistant doorbell ring event."""
        self._trigger_event(EVENT_DOORBELL_RING, data)
        self.async_write_ha_state()
