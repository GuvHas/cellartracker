"""Whether each rack's boards are installed (0.0.49).

The integration cannot tell an unpowered board from one that dropped off
Wi-Fi with its LEDs lit, so it keeps a rack whose boards it cannot reach
reserved at their maximum. For a rack whose boards are not there yet that is
wrong, and it holds back every other rack. The rack's **Boards installed**
switch says so: off, the rack reserves nothing and is sent nothing - unless a
reporting board places itself on it, which is proof that it is there
(board_link.board_accounting).

Kept in the integration's own storage, read before the board link starts, so
the first reservation after a restart already leaves the rack out. Keyed by
the rack's Location as compared (racks.location_key). Every rack is
installed unless marked otherwise.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .racks import location_key

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.rack_boards"
STORAGE_VERSION = 1
#: Sent when a rack is marked installed or not.
SIGNAL_RACK_INSTALLED = f"{DOMAIN}_rack_installed"

_DATA = f"{DOMAIN}_racks_not_installed"
_LOADED = f"{DOMAIN}_racks_not_installed_loaded"
_STORE = f"{DOMAIN}_racks_not_installed_store"


def _store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    store: Store[dict[str, Any]] | None = hass.data.get(_STORE)
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        hass.data[_STORE] = store
    return store


def absent(hass: HomeAssistant) -> frozenset[str]:
    """The racks (location_key) marked as having no boards installed."""
    found: frozenset[str] = hass.data.get(_DATA, frozenset())
    return found


def installed(hass: HomeAssistant, location: str) -> bool:
    return location_key(location) not in absent(hass)


@callback
def set_installed(hass: HomeAssistant, location: str, value: bool) -> bool:
    """Mark a rack; True when that changed anything (then signalled)."""
    key = location_key(location)
    now = absent(hass)
    new = now - {key} if value else now | {key}
    if new == now:
        return False
    hass.data[_DATA] = new
    async_dispatcher_send(hass, SIGNAL_RACK_INSTALLED)
    return True


async def async_load_installed(hass: HomeAssistant) -> None:
    """Read the marks once per Home Assistant run (a reload keeps memory,
    which is saved after every change). An unreadable file marks nothing:
    every rack installed, held conservatively as before."""
    if hass.data.get(_LOADED):
        return
    hass.data[_LOADED] = True
    try:
        stored = await _store(hass).async_load()
    except Exception:  # noqa: BLE001 - a broken file must not stop the integration
        _LOGGER.warning("Could not read which racks have their boards installed")
        return
    if not isinstance(stored, Mapping):
        return
    marked = stored.get("not_installed")
    if isinstance(marked, list):
        hass.data[_DATA] = frozenset(location_key(m) for m in marked if isinstance(m, str))


async def async_store_installed(hass: HomeAssistant, location: str, value: bool) -> None:
    """Mark a rack and save the marks."""
    if set_installed(hass, location, value):
        await _store(hass).async_save({"not_installed": sorted(absent(hass))})
