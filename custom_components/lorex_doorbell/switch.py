"""Switch platform for Lorex 4K Doorbell configuration controls."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LorexConfigEntry
from .coordinator import LorexDoorbellCoordinator, LorexDoorbellState
from .entity import LorexDoorbellEntity


@dataclass(frozen=True, kw_only=True)
class LorexSwitchDescription(SwitchEntityDescription):
    """Describe a Lorex doorbell switch."""

    value_fn: Callable[[LorexDoorbellState], bool | None]
    set_fn: Callable[[LorexDoorbellCoordinator, bool], Awaitable[None]]


SWITCHES: tuple[LorexSwitchDescription, ...] = (
    LorexSwitchDescription(
        key="status_led",
        translation_key="status_led",
        icon="mdi:led-on",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda state: state.status_led,
        set_fn=lambda coord, val: coord.async_set_status_led(val),
    ),
    LorexSwitchDescription(
        key="silence_chime",
        translation_key="silence_chime",
        icon="mdi:bell-off",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda state: state.silence_chime,
        set_fn=lambda coord, val: coord.async_set_silence_chime(val),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LorexConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Lorex 4K Doorbell switch entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        LorexDoorbellSwitch(coordinator, description) for description in SWITCHES
    )


class LorexDoorbellSwitch(LorexDoorbellEntity, SwitchEntity):
    """Configuration switch backed by 0xF6 configManager.setConfig."""

    entity_description: LorexSwitchDescription

    def __init__(
        self,
        coordinator: LorexDoorbellCoordinator,
        description: LorexSwitchDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return True if the switch is currently on."""
        return self.entity_description.value_fn(self.coordinator.state)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        await self.entity_description.set_fn(self.coordinator, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        await self.entity_description.set_fn(self.coordinator, False)
