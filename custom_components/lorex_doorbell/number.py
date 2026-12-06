"""Number platform for Lorex 4K Doorbell ring volume control."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LorexConfigEntry
from .coordinator import LorexDoorbellCoordinator
from .entity import LorexDoorbellEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LorexConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Lorex 4K Doorbell number entities."""
    coordinator = entry.runtime_data
    async_add_entities([LorexDoorbellRingVolumeNumber(coordinator)])


class LorexDoorbellRingVolumeNumber(LorexDoorbellEntity, NumberEntity):
    """Slider controlling DoorBellSound.RingVolume (0-100%)."""

    _attr_translation_key = "ring_volume"
    _attr_icon = "mdi:volume-high"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0.0
    _attr_native_max_value = 100.0
    _attr_native_step = 5.0
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: LorexDoorbellCoordinator) -> None:
        super().__init__(coordinator, "ring_volume")

    @property
    def native_value(self) -> float | None:
        """Return the current doorbell ring volume (0-100)."""
        vol = self.coordinator.state.ring_volume
        return float(vol) if vol is not None else None

    async def async_set_native_value(self, value: float) -> None:
        """Update the doorbell ring volume."""
        await self.coordinator.async_set_ring_volume(int(round(value)))
