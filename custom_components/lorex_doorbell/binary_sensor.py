"""Binary sensor platform for Lorex 4K Doorbell push events."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LorexConfigEntry
from .coordinator import LorexDoorbellCoordinator, LorexDoorbellState
from .entity import LorexDoorbellEntity


@dataclass(frozen=True, kw_only=True)
class LorexBinarySensorDescription(BinarySensorEntityDescription):
    """Describe a Lorex doorbell binary sensor."""

    value_fn: Callable[[LorexDoorbellState], bool]
    attrs_fn: Callable[[LorexDoorbellState], dict[str, Any]] | None = None


BINARY_SENSORS: tuple[LorexBinarySensorDescription, ...] = (
    LorexBinarySensorDescription(
        key="ringing",
        translation_key="ringing",
        icon="mdi:doorbell-video",
        value_fn=lambda state: state.ringing,
        attrs_fn=lambda state: state.last_ring_attrs,
    ),
    LorexBinarySensorDescription(
        key="motion",
        translation_key="motion",
        device_class=BinarySensorDeviceClass.MOTION,
        value_fn=lambda state: state.motion,
        attrs_fn=lambda state: state.last_motion_attrs,
    ),
    LorexBinarySensorDescription(
        key="person",
        translation_key="person",
        device_class=BinarySensorDeviceClass.OCCUPANCY,
        icon="mdi:account",
        value_fn=lambda state: state.person,
        attrs_fn=lambda state: state.last_person_attrs,
    ),
    LorexBinarySensorDescription(
        key="night_light",
        translation_key="night_light",
        device_class=BinarySensorDeviceClass.LIGHT,
        value_fn=lambda state: state.night_light,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LorexConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Lorex 4K Doorbell binary sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        LorexDoorbellBinarySensor(coordinator, description)
        for description in BINARY_SENSORS
    )


class LorexDoorbellBinarySensor(LorexDoorbellEntity, BinarySensorEntity):
    """Push-driven binary sensor for a Lorex 4K Doorbell."""

    entity_description: LorexBinarySensorDescription

    def __init__(
        self,
        coordinator: LorexDoorbellCoordinator,
        description: LorexBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        """Return True if the sensor is currently active."""
        return self.entity_description.value_fn(self.coordinator.state)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return event metadata attributes when available."""
        if self.entity_description.attrs_fn is None:
            return None
        attrs = self.entity_description.attrs_fn(self.coordinator.state)
        return {k: v for k, v in attrs.items() if v is not None} or None
