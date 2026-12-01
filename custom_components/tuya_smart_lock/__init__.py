"""Tuya Smart Lock integration."""

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_ACCESS_ID, CONF_ACCESS_SECRET, CONF_API_REGION, DOMAIN
from .push import TuyaPushClient
from .tuya_api import TuyaCloudApi

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.LOCK]

# Message Service clients shared by the entries of one cloud project:
# {(access_id, region): {"client": TuyaPushClient, "entries": set of entry ids}}
PUSH_CLIENTS = f"{DOMAIN}_push_clients"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tuya Smart Lock from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    api = TuyaCloudApi(
        access_id=entry.data[CONF_ACCESS_ID],
        access_secret=entry.data[CONF_ACCESS_SECRET],
        region=entry.data[CONF_API_REGION],
    )

    hass.data[DOMAIN][entry.entry_id] = {
        "api": api,
        "entry_data": entry.data,
        "push": _acquire_push_client(hass, entry),
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        await _release_push_client(hass, entry)
    return unload_ok


def _push_key(entry: ConfigEntry) -> tuple[str, str]:
    return entry.data[CONF_ACCESS_ID], entry.data[CONF_API_REGION]


def _acquire_push_client(hass: HomeAssistant, entry: ConfigEntry) -> TuyaPushClient:
    """Return the project's Message Service client, starting it for the first lock.

    Tuya splits a project's messages between the consumers of its subscription,
    so every lock of one project has to share a single connection.
    """
    shared_clients = hass.data.setdefault(PUSH_CLIENTS, {})
    key = _push_key(entry)
    shared = shared_clients.get(key)
    if shared is None:
        client = TuyaPushClient(
            async_get_clientsession(hass),
            access_id=entry.data[CONF_ACCESS_ID],
            access_secret=entry.data[CONF_ACCESS_SECRET],
            region=entry.data[CONF_API_REGION],
        )
        client.start(
            lambda coro: hass.async_create_background_task(coro, f"{DOMAIN} message service")
        )
        shared = shared_clients[key] = {"client": client, "entries": set()}
    shared["entries"].add(entry.entry_id)
    return shared["client"]


async def _release_push_client(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Stop the project's Message Service client once its last lock is unloaded."""
    shared_clients = hass.data.get(PUSH_CLIENTS, {})
    key = _push_key(entry)
    shared = shared_clients.get(key)
    if shared is None:
        return
    shared["entries"].discard(entry.entry_id)
    if not shared["entries"]:
        shared_clients.pop(key, None)
        await shared["client"].async_stop()
