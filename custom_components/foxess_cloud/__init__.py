"""FoxESS Cloud integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import FoxESSApiClient, FoxESSApiError, FoxESSAuthenticationError
from .const import (
    CONF_DEVICE_SNS,
    DOMAIN,
    LEGACY_SERVICE_SET_CHARGE_PERIODS,
    PLATFORMS,
    SERVICE_SET_MIN_SOC,
    UNLOAD_PLATFORMS,
)
from .coordinator import FoxESSDataUpdateCoordinator

FoxESSRuntimeData = dict[str, Any]
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up FoxESS from a config entry."""
    session = async_get_clientsession(hass)
    api = FoxESSApiClient(session, entry.data[CONF_API_KEY])
    try:
        devices = await api.async_list_devices()
    except FoxESSAuthenticationError as err:
        _LOGGER.warning("FoxESS setup authentication failed: %s", err)
        raise ConfigEntryAuthFailed(str(err)) from err
    except FoxESSApiError as err:
        _LOGGER.warning("FoxESS setup device discovery failed errno=%s msg=%s", err.errno, err)
        raise ConfigEntryNotReady(str(err)) from err

    selected_sns = set(entry.data.get(CONF_DEVICE_SNS, []))
    if selected_sns:
        devices = [device for device in devices if device.device_sn in selected_sns]
    if not devices:
        raise ConfigEntryNotReady("No FoxESS devices were returned for this account")

    coordinators: dict[str, FoxESSDataUpdateCoordinator] = {}
    for device in devices:
        coordinator = FoxESSDataUpdateCoordinator(hass, entry, api, device)
        await coordinator.async_config_entry_first_refresh()
        coordinators[device.device_sn] = coordinator

    runtime_data: FoxESSRuntimeData = {
        "api": api,
        "coordinators": coordinators,
    }
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime_data

    if not hass.services.has_service(DOMAIN, SERVICE_SET_MIN_SOC):
        _register_services(hass)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, UNLOAD_PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, SERVICE_SET_MIN_SOC)
            hass.services.async_remove(DOMAIN, "get_schedule")
            hass.services.async_remove(DOMAIN, LEGACY_SERVICE_SET_CHARGE_PERIODS)
    return unload_ok


def _register_services(hass: HomeAssistant) -> None:
    """Register writable FoxESS services."""

    async def async_handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        coordinator = _find_coordinator(hass, call.data["device_sn"])
        flag = await coordinator.api.async_get_scheduler_flag(coordinator.device_sn)
        snapshot = await coordinator.api.async_get_scheduler(coordinator.device_sn)
        return {"flag": flag, "schedule": snapshot}

    hass.services.async_register(
        DOMAIN,
        "get_schedule",
        async_handle_get_schedule,
        schema=vol.Schema({vol.Required("device_sn"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )

    async def async_handle_set_min_soc(call: ServiceCall) -> None:
        coordinator = _find_coordinator(hass, call.data["device_sn"])
        await coordinator.async_set_battery_soc_settings(
            min_soc=call.data.get("min_soc"),
            min_soc_on_grid=call.data.get("min_soc_on_grid"),
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_MIN_SOC,
        async_handle_set_min_soc,
        schema=vol.Schema(
            {
                vol.Required("device_sn"): cv.string,
                vol.Optional("min_soc"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
                vol.Optional("min_soc_on_grid"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=100)
                ),
            }
        ),
    )
def _find_coordinator(
    hass: HomeAssistant,
    device_sn: str,
) -> FoxESSDataUpdateCoordinator:
    """Locate a coordinator by device serial number."""
    for runtime_data in hass.data.get(DOMAIN, {}).values():
        coordinators: Mapping[str, FoxESSDataUpdateCoordinator] = runtime_data["coordinators"]
        coordinator = coordinators.get(device_sn)
        if coordinator is not None:
            return coordinator
    raise vol.Invalid(f"Unknown FoxESS device serial number: {device_sn}")
