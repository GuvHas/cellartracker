"""Where each rack's brightness and style are kept across restarts.

In the integration's own storage rather than in the entities' restored states,
so the settings are back before the first paint and the first entity, and a
disabled entity or one removed from a dashboard does not lose them. One file
for every rack, keyed like the rack's other state by its Location, ignoring
case and spacing.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .lighting import MAX_LEVEL, MIN_LEVEL, STYLE_AMBIENT, STYLE_COLOURS, LightingSettings
from .rack_lights import all_lighting, set_lighting
from .racks import location_key

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.rack_lighting"
STORAGE_VERSION = 1

_LOADED = f"{DOMAIN}_rack_lighting_loaded"
_STORE = f"{DOMAIN}_rack_lighting_store"


def _store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    store: Store[dict[str, Any]] | None = hass.data.get(_STORE)
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        hass.data[_STORE] = store
    return store


def _level(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if MIN_LEVEL <= value <= MAX_LEVEL else None


def _settings(stored: Any) -> LightingSettings | None:
    """One rack's stored settings, or None if any part is unusable."""
    if not isinstance(stored, Mapping):
        return None
    default = LightingSettings()
    brightness = _level(stored.get("brightness", default.brightness))
    locator_brightness = _level(stored.get("locator_brightness", default.locator_brightness))
    style = stored.get("style", default.style)
    if (
        brightness is None
        or locator_brightness is None
        or style
        not in (
            STYLE_COLOURS,
            STYLE_AMBIENT,
        )
    ):
        return None
    return LightingSettings(brightness, locator_brightness, style)


async def async_load_lighting(hass: HomeAssistant) -> None:
    """Load the stored settings, once per Home Assistant run.

    Later calls, from a reload of the entry, keep what is in memory: it is
    newer than the file, which is saved after every change anyway. A file that
    cannot be read or holds nonsense leaves the racks at full brightness in
    their colours, which is how they behaved before there were settings.
    """
    if hass.data.get(_LOADED):
        return
    hass.data[_LOADED] = True
    try:
        stored = await _store(hass).async_load()
    except Exception:  # noqa: BLE001 - a broken file must not stop the integration
        _LOGGER.warning("Could not read the racks' brightness settings; using full brightness")
        return
    if not isinstance(stored, Mapping):
        return
    restored: dict[str, LightingSettings] = {}
    for key, value in stored.items():
        settings = _settings(value)
        if settings is None:
            _LOGGER.warning("Ignoring unusable brightness settings stored for rack %s", key)
            continue
        restored[key] = settings
    set_lighting(hass, restored)


async def async_store_lighting(
    hass: HomeAssistant, changes: Mapping[str, LightingSettings]
) -> bool:
    """Apply new settings by Location and save them; True when any changed."""
    if not set_lighting(hass, {location_key(loc): s for loc, s in changes.items()}):
        return False
    await _store(hass).async_save(
        {
            key: {
                "brightness": s.brightness,
                "locator_brightness": s.locator_brightness,
                "style": s.style,
            }
            for key, s in all_lighting(hass).items()
        }
    )
    return True
