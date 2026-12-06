"""The Lorex 4K Doorbell integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .const import (
    CONF_RTSP_PORT,
    DEFAULT_PORT,
    DEFAULT_RTSP_PORT,
    DEFAULT_USERNAME,
)
from .coordinator import LorexDoorbellCoordinator
from .protocol import LorexAuthError, LorexDoorbellClient, LorexError

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.CAMERA,
    Platform.EVENT,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.NUMBER,
]

type LorexConfigEntry = ConfigEntry[LorexDoorbellCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: LorexConfigEntry) -> bool:
    """Set up Lorex 4K Doorbell from a config entry."""
    client = LorexDoorbellClient(
        host=entry.data[CONF_HOST],
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        rtsp_port=entry.data.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT),
        username=entry.data.get(CONF_USERNAME, DEFAULT_USERNAME),
        password=entry.data[CONF_PASSWORD],
    )
    coordinator = LorexDoorbellCoordinator(hass, entry, client)

    try:
        await coordinator.async_start()
    except LorexAuthError as err:
        await coordinator.async_stop()
        raise ConfigEntryAuthFailed(
            f"Authentication failed for Lorex doorbell {client.host}: {err}"
        ) from err
    except LorexError as err:
        await coordinator.async_stop()
        raise ConfigEntryNotReady(
            f"Unable to connect to Lorex doorbell {client.host}:{client.port}: {err}"
        ) from err

    entry.runtime_data = coordinator

    async def _async_stop_on_shutdown(_event: Event) -> None:
        await coordinator.async_stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop_on_shutdown)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LorexConfigEntry) -> bool:
    """Unload a Lorex 4K Doorbell config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_stop()
    return unload_ok
