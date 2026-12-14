"""Coordinator managing the persistent Lorex doorbell session and push events."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo

from .const import (
    CONFIG_REFRESH_INTERVAL_SECONDS,
    DOMAIN,
    DOORBELL_RING_FALLBACK_TIMEOUT,
    RECONNECT_INITIAL_DELAY,
    RECONNECT_MAX_DELAY,
)
from .protocol import (
    LorexAuthError,
    LorexConnectionError,
    LorexDeviceInfo,
    LorexDoorbellClient,
    LorexError,
    LorexEvent,
)

_LOGGER = logging.getLogger(__name__)

# Debounce duplicate ring triggers sent together on one press
# (VideoTalk Invite + CallNoAnswered Start + AlarmLocal Start)
_RING_DEBOUNCE_SECONDS = 3.0


@dataclass
class LorexDoorbellState:
    """Live state tracked from push events and config tables."""

    connected: bool = False
    ringing: bool = False
    motion: bool = False
    person: bool = False
    night_light: bool = False
    status_led: bool | None = None
    silence_chime: bool | None = None
    ring_volume: int | None = None
    last_motion_attrs: dict[str, Any] = field(default_factory=dict)
    last_person_attrs: dict[str, Any] = field(default_factory=dict)
    last_ring_attrs: dict[str, Any] = field(default_factory=dict)


class LorexDoorbellCoordinator:
    """Manage connection lifecycle, event dispatch, and control commands."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: LorexDoorbellClient,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.device_info_data = LorexDeviceInfo()
        self.state = LorexDoorbellState()

        self._listeners: list[CALLBACK_TYPE] = []
        self._ring_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._running = False
        self._reconnect_event = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._config_poll_task: asyncio.Task[None] | None = None
        self._ring_clear_handle: asyncio.TimerHandle | None = None
        self._last_ring_monotonic: float = 0.0

    @property
    def available(self) -> bool:
        """Return True if the doorbell control channel is connected."""
        return self.state.connected and self.client.connected

    @property
    def unique_device_id(self) -> str:
        """Return a stable unique identifier for this doorbell."""
        if self.device_info_data.serial:
            return self.device_info_data.serial
        return self.entry.unique_id or f"{self.client.host}_{self.client.port}"

    @property
    def ha_device_info(self) -> DeviceInfo:
        """Return Home Assistant DeviceInfo for grouping all entities."""
        connections: set[tuple[str, str]] = set()
        if self.device_info_data.mac:
            connections.add((CONNECTION_NETWORK_MAC, self.device_info_data.mac))
        return DeviceInfo(
            identifiers={(DOMAIN, self.unique_device_id)},
            connections=connections,
            manufacturer=self.device_info_data.manufacturer or "Lorex",
            model=self.device_info_data.model or "B862AJ",
            name=self.device_info_data.name or self.entry.title,
            sw_version=self.device_info_data.firmware or None,
            serial_number=self.device_info_data.serial or None,
        )

    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Register a state-update listener and return an unsubscribe callback."""
        self._listeners.append(update_callback)

        @callback
        def _remove() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return _remove

    @callback
    def async_add_ring_listener(
        self, ring_callback: Callable[[dict[str, Any]], None]
    ) -> CALLBACK_TYPE:
        """Register a doorbell-ring event listener and return an unsubscribe callback."""
        self._ring_listeners.append(ring_callback)

        @callback
        def _remove() -> None:
            if ring_callback in self._ring_listeners:
                self._ring_listeners.remove(ring_callback)

        return _remove

    @callback
    def _notify_listeners(self) -> None:
        for cb in list(self._listeners):
            cb()

    @callback
    def _notify_ring_listeners(self, data: dict[str, Any]) -> None:
        for cb in list(self._ring_listeners):
            cb(data)

    async def async_start(self) -> None:
        """Establish the initial connection, fetch state, subscribe, and start supervisor."""
        self._running = True
        self._reconnect_event.clear()
        await self._connect_and_subscribe()

        self._supervisor_task = self.hass.async_create_background_task(
            self._supervisor_loop(),
            name=f"{DOMAIN}_supervisor_{self.client.host}",
        )
        self._config_poll_task = self.hass.async_create_background_task(
            self._config_poll_loop(),
            name=f"{DOMAIN}_config_poll_{self.client.host}",
        )

    async def async_stop(self) -> None:
        """Stop supervisor tasks and disconnect cleanly."""
        self._running = False
        self._cancel_ring_timer()
        self.client.set_disconnect_callback(None)

        for task in (self._config_poll_task, self._supervisor_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._config_poll_task, self._supervisor_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._config_poll_task = None
        self._supervisor_task = None

        await self.client.async_close()
        self.state.connected = False
        self._notify_listeners()

    async def _connect_and_subscribe(self) -> None:
        """Connect, fetch identity & config tables, and attach eventManager."""
        await self.client.async_connect()
        self.client.set_disconnect_callback(self._handle_disconnect)
        self.device_info_data = await self.client.async_get_device_info()
        await self.async_refresh_config()
        await self.client.async_subscribe_events(self._handle_event)
        self.state.connected = True
        self._notify_listeners()

    async def _drop_half_open_connection(self) -> None:
        """Close a socket left open by a reconnect that failed part-way."""
        self.state.connected = False
        try:
            await self.client.async_close()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Error closing half-open connection", exc_info=True)

    @callback
    def _handle_disconnect(self, err: Exception | None) -> None:
        if not self._running:
            return
        _LOGGER.warning(
            "Lorex doorbell %s disconnected (%s); scheduling reconnect",
            self.client.host,
            err,
        )
        self._cancel_ring_timer()
        self.state.connected = False
        self.state.ringing = False
        self.state.motion = False
        self.state.person = False
        self._notify_listeners()
        self._reconnect_event.set()

    async def _supervisor_loop(self) -> None:
        delay = RECONNECT_INITIAL_DELAY
        try:
            while self._running:
                await self._reconnect_event.wait()
                self._reconnect_event.clear()
                if not self._running:
                    return

                # Loop on our own "fully set up" flag, not the socket state:
                # a reconnect can open the socket and log in, then fail on a
                # later setup RPC. The socket then reports connected while
                # nothing is subscribed, and the entities stay unavailable.
                attempt = 0
                while self._running and not self.state.connected:
                    attempt += 1
                    _LOGGER.debug(
                        "Reconnecting to Lorex doorbell %s in %.1fs (attempt %d)",
                        self.client.host,
                        delay,
                        attempt,
                    )
                    await asyncio.sleep(delay)
                    if not self._running:
                        return
                    try:
                        await self._connect_and_subscribe()
                        _LOGGER.warning(
                            "Reconnected to Lorex doorbell %s after %d attempt(s)",
                            self.client.host,
                            attempt,
                        )
                        delay = RECONNECT_INITIAL_DELAY
                        break
                    except LorexAuthError as err:
                        _LOGGER.error(
                            "Authentication failed reconnecting to %s: %s",
                            self.client.host,
                            err,
                        )
                        await self._drop_half_open_connection()
                        self.entry.async_start_reauth(self.hass)
                        return
                    except Exception as err:  # noqa: BLE001
                        # Anything else (including unexpected parse errors) must
                        # not kill this supervisor task, or the integration would
                        # stay unavailable until Home Assistant restarts.
                        await self._drop_half_open_connection()
                        log = _LOGGER.warning if attempt == 1 else _LOGGER.debug
                        log(
                            "Reconnect attempt %d to Lorex doorbell %s failed: %s",
                            attempt,
                            self.client.host,
                            err,
                        )
                        delay = min(delay * 2, RECONNECT_MAX_DELAY)
        except asyncio.CancelledError:
            return

    async def _config_poll_loop(self) -> None:
        try:
            while self._running:
                await asyncio.sleep(CONFIG_REFRESH_INTERVAL_SECONDS)
                if not self._running or not self.client.connected:
                    continue
                try:
                    await self.async_refresh_config()
                except LorexError as err:
                    _LOGGER.debug(
                        "Periodic config refresh failed for %s: %s",
                        self.client.host,
                        err,
                    )
        except asyncio.CancelledError:
            return

    async def async_refresh_config(self) -> None:
        """Refresh LightGlobal and DoorBellSound config values from the doorbell."""
        changed = False
        try:
            led = await self.client.async_get_status_led()
            if led is not None and led != self.state.status_led:
                self.state.status_led = led
                changed = True
        except LorexError as err:
            _LOGGER.debug("Could not read LightGlobal: %s", err)

        try:
            sound = await self.client.async_get_doorbell_sound()
            if "SilenceEnable" in sound:
                silenced = bool(sound["SilenceEnable"])
                if silenced != self.state.silence_chime:
                    self.state.silence_chime = silenced
                    changed = True
            if "RingVolume" in sound:
                vol = int(sound["RingVolume"])
                if vol != self.state.ring_volume:
                    self.state.ring_volume = vol
                    changed = True
        except LorexError as err:
            _LOGGER.debug("Could not read DoorBellSound: %s", err)

        if changed:
            self._notify_listeners()

    async def async_set_status_led(self, enabled: bool) -> None:
        """Set status LED (LightGlobal) and update cached state."""
        try:
            await self.client.async_set_status_led(enabled)
        except LorexError as err:
            raise HomeAssistantError(f"Could not set status LED: {err}") from err
        self.state.status_led = bool(enabled)
        self._notify_listeners()

    async def async_set_silence_chime(self, silenced: bool) -> None:
        """Set silence chime (DoorBellSound.SilenceEnable) and update cached state."""
        try:
            table = await self.client.async_set_silence_chime(silenced)
        except LorexError as err:
            raise HomeAssistantError(f"Could not set chime silence: {err}") from err
        self.state.silence_chime = bool(table.get("SilenceEnable", silenced))
        if "RingVolume" in table:
            self.state.ring_volume = int(table["RingVolume"])
        self._notify_listeners()

    async def async_set_ring_volume(self, volume: int) -> None:
        """Set ring volume (DoorBellSound.RingVolume) and update cached state."""
        try:
            table = await self.client.async_set_ring_volume(volume)
        except LorexError as err:
            raise HomeAssistantError(f"Could not set ring volume: {err}") from err
        self.state.ring_volume = int(table.get("RingVolume", volume))
        if "SilenceEnable" in table:
            self.state.silence_chime = bool(table["SilenceEnable"])
        self._notify_listeners()

    def _cancel_ring_timer(self) -> None:
        if self._ring_clear_handle is not None:
            self._ring_clear_handle.cancel()
            self._ring_clear_handle = None

    def _schedule_ring_fallback_clear(self) -> None:
        self._cancel_ring_timer()
        loop = self.hass.loop
        self._ring_clear_handle = loop.call_later(
            DOORBELL_RING_FALLBACK_TIMEOUT, self._clear_ring_state
        )

    @callback
    def _clear_ring_state(self) -> None:
        self._ring_clear_handle = None
        if self.state.ringing:
            self.state.ringing = False
            self._notify_listeners()

    @callback
    def _handle_event(self, event: LorexEvent) -> None:
        """Process a normalized push event from client.notifyEventStream."""
        code = event.code
        action = event.action
        data = event.data
        changed = False

        _LOGGER.debug(
            "Lorex event from %s: code=%s action=%s index=%s data=%s",
            self.client.host,
            code,
            action,
            event.index,
            data,
        )

        # 1. Motion detection
        if code == "VideoMotion":
            if action == "Start":
                self.state.motion = True
                self.state.last_motion_attrs = {
                    "regions": data.get("RegionName"),
                    "locale_time": data.get("LocaleTime"),
                }
                changed = True
            elif action == "Stop":
                self.state.motion = False
                changed = True

        # 2. Person detection (B862AJ uses CrossRegionDetection with ObjectType == "Human";
        #    also support SmartMotionHuman as fallback for other firmware variants)
        elif code == "CrossRegionDetection":
            obj = data.get("Object")
            obj_type = obj.get("ObjectType") if isinstance(obj, dict) else None
            if obj_type == "Human":
                if action == "Start":
                    self.state.person = True
                    self.state.last_person_attrs = {
                        "rule_name": data.get("Name"),
                        "object_type": obj_type,
                        "bounding_box": obj.get("BoundingBox"),
                        "locale_time": data.get("LocaleTime"),
                    }
                    changed = True
                elif action == "Stop":
                    self.state.person = False
                    changed = True
        elif code == "SmartMotionHuman":
            if action == "Start":
                self.state.person = True
                self.state.last_person_attrs = {
                    "object_type": "Human",
                    "locale_time": data.get("LocaleTime"),
                }
                changed = True
            elif action == "Stop":
                self.state.person = False
                changed = True

        # 3. Doorbell button press
        #    B862AJ emits VideoTalk(Invite), AlarmLocal(Start), CallNoAnswered(Start) together
        #    and VideoTalk(Hangup), AlarmLocal(Stop), CallNoAnswered(Stop) ~10s later.
        elif (
            (code == "CallNoAnswered" and action == "Start")
            or (
                code == "VideoTalk"
                and action == "Pulse"
                and data.get("Type") == "Invite"
            )
            or (code == "AlarmLocal" and action == "Start")
        ):
            now = time.monotonic()
            is_new_press = (now - self._last_ring_monotonic) >= _RING_DEBOUNCE_SECONDS
            if not self.state.ringing:
                self.state.ringing = True
                changed = True
            self._schedule_ring_fallback_clear()
            if is_new_press:
                self._last_ring_monotonic = now
                ring_attrs = {
                    "source_event": code,
                    "call_id": data.get("CallID"),
                    "locale_time": data.get("LocaleTime"),
                }
                self.state.last_ring_attrs = ring_attrs
                self._notify_ring_listeners(ring_attrs)

        elif (
            (code == "CallNoAnswered" and action == "Stop")
            or (
                code == "VideoTalk"
                and action == "Pulse"
                and data.get("Type") == "Hangup"
            )
            or (code == "AlarmLocal" and action == "Stop")
        ):
            self._cancel_ring_timer()
            if self.state.ringing:
                self.state.ringing = False
                changed = True

        # 4. Night / porch white light status ("WightLight" is the firmware's literal spelling)
        elif code == "LeFunctionStatusSync":
            func = data.get("Function")
            if func in ("WightLight", "WhiteLight") and "Status" in data:
                new_status = bool(data["Status"])
                if new_status != self.state.night_light:
                    self.state.night_light = new_status
                    changed = True

        if changed:
            self._notify_listeners()
