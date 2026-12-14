"""Camera platform for the Lorex 4K Doorbell integration."""

from __future__ import annotations

import logging
import re

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.ffmpeg import async_get_image
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LorexConfigEntry
from .coordinator import LorexDoorbellCoordinator
from .entity import LorexDoorbellEntity

_LOGGER = logging.getLogger(__name__)

_RE_URL_CREDENTIALS = re.compile(r"(rtsp://)[^@/\s]+@", re.IGNORECASE)


def _redact_credentials(text: str) -> str:
    """Strip user:password from any RTSP URL that ends up in an error message."""
    return _RE_URL_CREDENTIALS.sub(r"\1***:***@", text)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LorexConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Lorex 4K Doorbell camera entities (main stream + substream)."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            LorexDoorbellCamera(
                coordinator=coordinator,
                key="camera_main",
                translation_key="main",
                subtype=0,
            ),
            LorexDoorbellCamera(
                coordinator=coordinator,
                key="camera_sub",
                translation_key="sub",
                subtype=1,
            ),
        ]
    )


class LorexDoorbellCamera(LorexDoorbellEntity, Camera):
    """RTSP camera entity with live streaming and on-demand JPEG snapshots."""

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self,
        coordinator: LorexDoorbellCoordinator,
        key: str,
        translation_key: str,
        subtype: int,
    ) -> None:
        Camera.__init__(self)
        LorexDoorbellEntity.__init__(self, coordinator, key)
        self._attr_translation_key = translation_key
        self._subtype = subtype

    @property
    def use_stream_for_stills(self) -> bool:
        """Grab snapshots on demand via ffmpeg instead of keeping a stream worker open."""
        return False

    async def stream_source(self) -> str | None:
        """Return the RTSP stream URL for Home Assistant's stream/WebRTC pipeline."""
        return self.coordinator.client.rtsp_url(subtype=self._subtype)

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a JPEG snapshot grabbed from the RTSP stream over TCP."""
        url = self.coordinator.client.rtsp_url(subtype=self._subtype)
        try:
            return await async_get_image(
                self.hass,
                url,
                extra_cmd="-rtsp_transport tcp",
                width=width,
                height=height,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to grab snapshot from %s (subtype=%d): %s",
                self.coordinator.client.host,
                self._subtype,
                _redact_credentials(str(err)),
            )
            return None
