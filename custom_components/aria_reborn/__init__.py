"""Local Home Assistant integration for the 1st generation Fitbit Aria scale."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .const import (
    ATTR_MEASUREMENT_ID,
    ATTR_PROFILE,
    DATA_VIEWS_REGISTERED,
    DOMAIN,
    SERVICE_ASSIGN,
    SERVICE_DISMISS,
    SERVICE_LIST,
)
from .http import AriaRegisterView, AriaUploadView, AriaValidateView
from .hub import AriaHub, log_store, profile_store, readings_store
from .matching import Status

PLATFORMS: list[Platform] = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type AriaConfigEntry = ConfigEntry[AriaHub]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions for stored weigh-ins."""

    def hub() -> AriaHub:
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError("Aria Reborn isn't running")
        return entries[0].runtime_data

    async def assign(call: ServiceCall) -> None:
        wanted = call.data[ATTR_PROFILE].casefold()
        for profile in hub().profiles.values():
            if profile.name.casefold() == wanted:
                hub().async_assign(call.data[ATTR_MEASUREMENT_ID], profile.user_id)
                return
        raise ServiceValidationError(f"There is no user profile named {call.data[ATTR_PROFILE]}")

    async def dismiss(call: ServiceCall) -> None:
        hub().async_dismiss(call.data[ATTR_MEASUREMENT_ID])

    async def list_measurements(call: ServiceCall) -> ServiceResponse:
        since = call.data.get("since")
        if since is not None:
            since = dt_util.as_utc(since)
        return {"measurements": hub().weigh_ins(set(call.data.get("status", [])), since)}

    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST,
        list_measurements,
        vol.Schema(
            {
                vol.Optional("status"): vol.All(cv.ensure_list, [vol.In(list(map(str, Status)))]),
                vol.Optional("since"): cv.datetime,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ASSIGN,
        assign,
        vol.Schema(
            {vol.Required(ATTR_MEASUREMENT_ID): cv.string, vol.Required(ATTR_PROFILE): cv.string}
        ),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DISMISS, dismiss, vol.Schema({vol.Required(ATTR_MEASUREMENT_ID): cv.string})
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AriaConfigEntry) -> bool:
    """Set up Aria Reborn from a config entry."""
    hub = AriaHub(hass, entry)
    await hub.async_load()
    entry.runtime_data = hub

    # Views can't be unregistered, so register them once per HA run; they look
    # up the loaded entry on each request.
    if not hass.data.get(DATA_VIEWS_REGISTERED):
        hass.http.register_view(AriaUploadView())
        hass.http.register_view(AriaRegisterView())
        hass.http.register_view(AriaValidateView())
        hass.data[DATA_VIEWS_REGISTERED] = True

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(hub.async_listen_for_answers())
    hub.async_show_questions()
    # Adding, editing or removing a user profile reloads the entry.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AriaConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_unload()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: AriaConfigEntry) -> None:
    """Delete stored data when the integration is removed."""
    await profile_store(hass, entry.entry_id).async_remove()
    await readings_store(hass, entry.entry_id).async_remove()
    await log_store(hass, entry.entry_id).async_remove()


async def _async_update_listener(hass: HomeAssistant, entry: AriaConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
