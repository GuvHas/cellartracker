"""A rack's brightness and locator brightness, as two numbers per rack.

The overview brightness scales everything the rack shows except a located
bin; the locator brightness scales the located bin alone, so a dimmed rack
still points clearly at a bottle. Both run 1-100 %: 1 % is the dimmest a rack
can be while still on, and "off" is the dashboard's Lights off, not a level.

The numbers read and write the settings the integration keeps in its own
storage (rack_settings.py), which the Lighting preset select and the
``set_rack_lighting`` action change too. Moving a number off a preset's level
shows the preset as Custom and keeps its style. Under Manual control the new
level is kept and applied when the rack goes back to Automatic.
"""

from __future__ import annotations

from typing import Literal

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .cellar_data import CellarTrackerConfigEntry, WineCellarData
from .lighting import MAX_LEVEL, MIN_LEVEL
from .rack_lights import SIGNAL_RACK_LIGHTS, lighting
from .racks import Rack
from .sensor import cellar_device_info, rack_slug
from .services import async_change_rack_lighting

_Key = Literal["rack_brightness", "rack_locator_brightness"]
_KEYS: tuple[_Key, ...] = ("rack_brightness", "rack_locator_brightness")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CellarTrackerConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """A Brightness and a Locator brightness for each configured rack."""
    coordinator: WineCellarData = entry.runtime_data
    device_info = cellar_device_info(entry)
    async_add_entities(
        RackLevelNumber(coordinator, device_info, entry.entry_id, rack, key)
        for rack in coordinator.racks
        for key in _KEYS
    )


class RackLevelNumber(NumberEntity):
    """One of a rack's two levels, in %. See the module docstring."""

    _attr_has_entity_name = True
    _attr_native_min_value = MIN_LEVEL
    _attr_native_max_value = MAX_LEVEL
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        coordinator: WineCellarData,
        device_info: DeviceInfo,
        entry_id: str,
        rack: Rack,
        key: _Key,
    ) -> None:
        self._coordinator = coordinator
        self._rack = rack
        self._key = key
        self._attr_translation_key = key
        self._attr_icon = "mdi:brightness-6" if key == "rack_brightness" else "mdi:crosshairs-gps"
        self._attr_unique_id = f"{entry_id}_{key}_{rack_slug(rack.location)}"
        self._attr_device_info = device_info
        self._attr_translation_placeholders = {"rack": rack.location}

    async def async_added_to_hass(self) -> None:
        """Follow every change, whichever way it was made."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_RACK_LIGHTS, self.async_write_ha_state)
        )

    @property
    def native_value(self) -> float | None:
        hass: HomeAssistant | None = self.hass
        if hass is None:
            return None
        settings = lighting(hass, self._rack.location)
        if self._key == "rack_brightness":
            return settings.brightness
        return settings.locator_brightness

    async def async_set_native_value(self, value: float) -> None:
        level = round(value)
        if self._key == "rack_brightness":
            await async_change_rack_lighting(
                self.hass, self._coordinator, [self._rack], brightness=level
            )
        else:
            await async_change_rack_lighting(
                self.hass, self._coordinator, [self._rack], locator_brightness=level
            )
