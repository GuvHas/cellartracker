"""Manual control of a rack's LEDs: one switch per rack, whatever its boards.

Off - Automatic, the default - the rack shows what the integration asks for:
the cellar, a dashboard search, a located bottle, or nothing once it has been
left alone. On, the rack is yours: rows set by hand in Home Assistant keep
their colour and brightness, and nothing in the background paints over them -
not a sync, not the idle timer, not a door sensor, not a board coming back
from a reboot.

Anything asked for on purpose from the dashboard - a search, a located
bottle, the overview button - turns the switch off first and then does what
was asked. So does turning it off by hand, which puts the latest picture back
at full brightness. The switch's ``changed_by`` attribute says which, and the
change shows in the logbook like any switch.

A rack is one switch even when it has two boards: the paint automation sends
every board on the rack the same instruction. The state survives a Home
Assistant restart. A board that reboots under manual control comes back dark
(its strands start off) and is told it is under manual control again; the
colours set by hand on it are gone and have to be set again.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .cellar_data import CellarTrackerConfigEntry, WineCellarData
from .rack_installed import SIGNAL_RACK_INSTALLED, async_store_installed, installed
from .rack_lights import SIGNAL_RACK_LIGHTS, manual, manual_changed_by, set_manual
from .racks import Rack
from .sensor import cellar_device_info, rack_slug
from .services import async_set_manual_control


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CellarTrackerConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """One Manual control switch per configured rack."""
    coordinator: WineCellarData = entry.runtime_data
    device_info = cellar_device_info(entry)
    async_add_entities(
        [
            *(
                RackManualControlSwitch(coordinator, device_info, entry.entry_id, rack)
                for rack in coordinator.racks
            ),
            *(
                RackBoardsInstalledSwitch(device_info, entry.entry_id, rack)
                for rack in coordinator.racks
            ),
        ]
    )


class RackManualControlSwitch(SwitchEntity, RestoreEntity):
    """A rack's Manual control. See the module docstring."""

    _attr_has_entity_name = True
    _attr_translation_key = "rack_manual_control"
    _attr_icon = "mdi:hand-back-right"

    def __init__(
        self,
        coordinator: WineCellarData,
        device_info: DeviceInfo,
        entry_id: str,
        rack: Rack,
    ) -> None:
        self._coordinator = coordinator
        self._rack = rack
        self._attr_unique_id = f"{entry_id}_rack_manual_control_{rack_slug(rack.location)}"
        self._attr_device_info = device_info
        self._attr_translation_placeholders = {"rack": rack.location}

    async def async_added_to_hass(self) -> None:
        """Pick up where Home Assistant left off, and follow every change.

        Restored without telling the boards: if they kept running they are
        still under manual control, and one that rebooted is told so when it
        reconnects.
        """
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == "on":
            set_manual(self.hass, self._rack.location, True, "restored")
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_RACK_LIGHTS, self.async_write_ha_state)
        )

    @property
    def is_on(self) -> bool:
        hass: HomeAssistant | None = self.hass
        return hass is not None and manual(hass, self._rack.location)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """What last turned it on or off: by hand, or a dashboard request."""
        hass: HomeAssistant | None = self.hass
        return {
            "location": self._rack.location,
            "changed_by": None if hass is None else manual_changed_by(hass, self._rack.location),
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        async_set_manual_control(self.hass, self._coordinator, self._rack, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        async_set_manual_control(self.hass, self._coordinator, self._rack, False)


class RackBoardsInstalledSwitch(SwitchEntity):
    """Whether a rack's boards are installed (rack_installed). Off, the rack
    reserves nothing in the power budget and is sent nothing - unless one of
    its boards reports anyway, which proves it is there."""

    _attr_has_entity_name = True
    _attr_translation_key = "rack_boards_installed"
    _attr_icon = "mdi:led-strip-variant"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(self, device_info: DeviceInfo, entry_id: str, rack: Rack) -> None:
        self._rack = rack
        self._attr_unique_id = f"{entry_id}_rack_boards_installed_{rack_slug(rack.location)}"
        self._attr_device_info = device_info
        self._attr_translation_placeholders = {"rack": rack.location}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_RACK_INSTALLED, self.async_write_ha_state)
        )

    @property
    def is_on(self) -> bool:
        hass: HomeAssistant | None = self.hass
        return hass is None or installed(hass, self._rack.location)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"location": self._rack.location}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_store_installed(self.hass, self._rack.location, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await async_store_installed(self.hass, self._rack.location, False)
