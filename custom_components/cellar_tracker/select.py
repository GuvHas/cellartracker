"""A rack's lighting preset, as a select per rack.

Night, Ambient, Normal, Presentation and Full each set the rack's brightness
and style (Ambient's warm white, or the drinking-window colours for the
others); their levels are in the integration's Lighting presets options. The
select shows Custom when the brightness matches no preset, after a slider was
moved; Custom cannot be picked, because it is not a setting of its own.

Like the brightness numbers it reads and writes the settings kept in the
integration's storage, so the dashboard, the action and this select always
agree.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .cellar_data import CellarTrackerConfigEntry, WineCellarData
from .const import DOMAIN
from .lighting import CUSTOM, PRESETS, preset_of
from .rack_lights import SIGNAL_RACK_LIGHTS, lighting
from .racks import Rack
from .sensor import cellar_device_info, rack_slug
from .services import async_change_rack_lighting


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CellarTrackerConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """A Lighting preset select for each configured rack."""
    coordinator: WineCellarData = entry.runtime_data
    device_info = cellar_device_info(entry)
    async_add_entities(
        RackPresetSelect(coordinator, device_info, entry.entry_id, rack)
        for rack in coordinator.racks
    )


class RackPresetSelect(SelectEntity):
    """A rack's lighting preset. See the module docstring."""

    _attr_has_entity_name = True
    _attr_translation_key = "rack_lighting_preset"
    _attr_icon = "mdi:palette"
    _attr_options = [*PRESETS, CUSTOM]

    def __init__(
        self,
        coordinator: WineCellarData,
        device_info: DeviceInfo,
        entry_id: str,
        rack: Rack,
    ) -> None:
        self._coordinator = coordinator
        self._rack = rack
        self._attr_unique_id = f"{entry_id}_rack_lighting_preset_{rack_slug(rack.location)}"
        self._attr_device_info = device_info
        self._attr_translation_placeholders = {"rack": rack.location}

    async def async_added_to_hass(self) -> None:
        """Follow every change, whichever way it was made."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_RACK_LIGHTS, self.async_write_ha_state)
        )

    @property
    def current_option(self) -> str | None:
        hass: HomeAssistant | None = self.hass
        if hass is None:
            return None
        levels = self._coordinator.lighting_options.levels
        return preset_of(lighting(hass, self._rack.location), levels)

    async def async_select_option(self, option: str) -> None:
        if option not in PRESETS:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="custom_is_not_a_preset",
            )
        await async_change_rack_lighting(self.hass, self._coordinator, [self._rack], preset=option)
