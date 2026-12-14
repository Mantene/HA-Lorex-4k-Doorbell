"""Config flow for the Lorex 4K Doorbell integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_RTSP_PORT,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DEFAULT_RTSP_PORT,
    DEFAULT_USERNAME,
    DOMAIN,
)
from .protocol import (
    LorexAuthError,
    LorexConnectionError,
    LorexDeviceInfo,
    LorexDoorbellClient,
    async_discover_devices,
)

_LOGGER = logging.getLogger(__name__)

# Masked input so the device password is never shown in clear text in the UI.
_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
# TCP port numbers must be 1..65535.
_PORT_VALIDATOR = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))


async def _async_validate_connection(
    host: str,
    port: int,
    rtsp_port: int,
    username: str,
    password: str,
) -> LorexDeviceInfo:
    """Connect and authenticate to verify credentials and fetch device metadata."""
    client = LorexDoorbellClient(
        host=host,
        port=port,
        rtsp_port=rtsp_port,
        username=username,
        password=password,
    )
    try:
        await client.async_connect(timeout=10.0)
        return await client.async_get_device_info()
    finally:
        await client.async_close()


class LorexDoorbellConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Lorex 4K Doorbell."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial user setup step."""
        errors: dict[str, str] = {}
        suggested_host = ""
        suggested_port = DEFAULT_PORT

        if user_input is None:
            # Best-effort LAN discovery on UDP 37810 to pre-fill host/port
            try:
                discovered = await async_discover_devices(timeout=1.2)
            except Exception:  # noqa: BLE001
                discovered = []
            configured_ids = {
                entry.unique_id for entry in self._async_current_entries()
            }
            for dev in discovered:
                if (
                    dev.serial not in configured_ids
                    and "lorex" in dev.manufacturer.lower()
                ):
                    suggested_host = dev.host
                    suggested_port = dev.port
                    break
            if not suggested_host and discovered:
                suggested_host = discovered[0].host
                suggested_port = discovered[0].port
        else:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            rtsp_port = int(user_input[CONF_RTSP_PORT])
            username = user_input[CONF_USERNAME].strip()
            password = user_input[CONF_PASSWORD]

            try:
                info = await _async_validate_connection(
                    host, port, rtsp_port, username, password
                )
            except LorexAuthError:
                errors["base"] = "invalid_auth"
            except LorexConnectionError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error validating Lorex doorbell")
                errors["base"] = "unknown"
            else:
                unique_id = info.serial or f"{host}:{port}"
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()

                title = info.name or f"{DEFAULT_NAME} ({info.model})"
                return self.async_create_entry(
                    title=title,
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_RTSP_PORT: rtsp_port,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )

            suggested_host = host
            suggested_port = port

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=suggested_host): str,
                vol.Required(CONF_PORT, default=suggested_port): _PORT_VALIDATOR,
                vol.Required(
                    CONF_RTSP_PORT,
                    default=(
                        user_input.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT)
                        if user_input
                        else DEFAULT_RTSP_PORT
                    ),
                ): _PORT_VALIDATOR,
                vol.Required(
                    CONF_USERNAME,
                    default=(
                        user_input.get(CONF_USERNAME, DEFAULT_USERNAME)
                        if user_input
                        else DEFAULT_USERNAME
                    ),
                ): str,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when the device password changes."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt user for updated credentials."""
        reauth_entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = reauth_entry.data[CONF_HOST]
            port = reauth_entry.data.get(CONF_PORT, DEFAULT_PORT)
            rtsp_port = reauth_entry.data.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT)
            username = user_input[CONF_USERNAME].strip()
            password = user_input[CONF_PASSWORD]
            try:
                await _async_validate_connection(
                    host, port, rtsp_port, username, password
                )
            except LorexAuthError:
                errors["base"] = "invalid_auth"
            except LorexConnectionError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during Lorex reauth")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME,
                    default=reauth_entry.data.get(CONF_USERNAME, DEFAULT_USERNAME),
                ): str,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "name": reauth_entry.title,
                "host": reauth_entry.data[CONF_HOST],
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow reconfiguring host, ports, or credentials."""
        reconf_entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            rtsp_port = int(user_input[CONF_RTSP_PORT])
            username = user_input[CONF_USERNAME].strip()
            password = user_input[CONF_PASSWORD]
            try:
                info = await _async_validate_connection(
                    host, port, rtsp_port, username, password
                )
            except LorexAuthError:
                errors["base"] = "invalid_auth"
            except LorexConnectionError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during Lorex reconfigure")
                errors["base"] = "unknown"
            else:
                # Make sure the new host is the same doorbell, not a different
                # device that would inherit this entry's credentials and entities.
                # (Entries created without a readable serial use a "host:port"
                # fallback ID, which legitimately changes on reconfigure.)
                if info.serial and ":" not in (reconf_entry.unique_id or ":"):
                    await self.async_set_unique_id(info.serial)
                    self._abort_if_unique_id_mismatch(reason="wrong_device")
                return self.async_update_reload_and_abort(
                    reconf_entry,
                    data_updates={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_RTSP_PORT: rtsp_port,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_HOST, default=reconf_entry.data.get(CONF_HOST, "")
                ): str,
                vol.Required(
                    CONF_PORT, default=reconf_entry.data.get(CONF_PORT, DEFAULT_PORT)
                ): _PORT_VALIDATOR,
                vol.Required(
                    CONF_RTSP_PORT,
                    default=reconf_entry.data.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT),
                ): _PORT_VALIDATOR,
                vol.Required(
                    CONF_USERNAME,
                    default=reconf_entry.data.get(CONF_USERNAME, DEFAULT_USERNAME),
                ): str,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": reconf_entry.title},
        )
