from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceEntryType,
    DeviceInfo,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .board_link import board_link
from .cellar_data import CellarData, CellarTrackerConfigEntry, RackState, WineCellarData
from .const import (
    CONF_CURRENCY,
    DEFAULT_CURRENCY,
    DOMAIN,
    SIGNAL_BOARD_HEALTH,
    normalize_currency,
)
from .rack_lights import SIGNAL_RACK_LIGHTS, locator, rack_attributes
from .rack_power import estimate
from .rack_status import LIGHTING_STATES, lighting_status
from .racks import Rack, location_key

# One typed place for what five constructors used to spell out. The key is
# also the translation key and the unique-id suffix, so nothing can drift
# between the registry, strings.json and the entity.
SENSOR_DESCRIPTIONS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="total_bottles",
        translation_key="total_bottles",
        icon="mdi:bottle-wine",
        native_unit_of_measurement="bottles",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="total_value",
        translation_key="total_value",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="ready_to_drink",
        translation_key="ready_to_drink",
        icon="mdi:glass-wine",
        native_unit_of_measurement="bottles",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="past_drink_window",
        translation_key="past_drink_window",
        icon="mdi:clock-alert-outline",
        native_unit_of_measurement="bottles",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="rack_grid",
        translation_key="rack_grid",
        icon="mdi:grid",
    ),
    SensorEntityDescription(
        key="rack_off_rack",
        translation_key="rack_off_rack",
        icon="mdi:map-marker-question",
        native_unit_of_measurement="bottles",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="rack_lighting",
        translation_key="rack_lighting",
        icon="mdi:led-strip-variant",
        device_class=SensorDeviceClass.ENUM,
        options=LIGHTING_STATES,
    ),
    SensorEntityDescription(
        key="rack_current",
        translation_key="rack_current",
        icon="mdi:current-dc",
        native_unit_of_measurement="A",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="last_synchronised",
        translation_key="last_synchronised",
        icon="mdi:cloud-check-outline",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

DESCRIPTIONS_BY_KEY = {description.key: description for description in SENSOR_DESCRIPTIONS}

# Enough to work through after a rack is rebuilt; more means the rack line is wrong.
MAX_OFF_RACK_LISTED = 25


def _count(
    data: CellarData | None,
    key: Literal["total_bottles", "ready_to_drink", "past_drink_window"],
) -> int:
    """Read a count from the payload, defaulting rather than raising.

    Both defences are deliberate and covered by F-15. ``data`` is None until
    the first refresh succeeds, which is the state a sensor is in if its
    entity is read during a failed setup; and a payload that predates a key -
    the drink-window counters were added after the totals - has no such key at
    all. Neither should turn a state read into a traceback.
    """
    return 0 if data is None else data.get(key, 0)


def cellar_device_info(entry: CellarTrackerConfigEntry) -> DeviceInfo:
    """The one device every entity of an entry belongs to, sensors and switches.

    Named after the account so two configured cellars are distinguishable.
    entry.title is the username by default and follows a rename of the config
    entry; a device the user renamed themselves keeps their name regardless.
    The identifiers are unchanged, so this renames the existing device rather
    than creating a second one.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title or "CellarTracker",
        manufacturer="CellarTracker",
        model="Inventory",
        # The enum rather than the string it happens to equal: a typo in a
        # bare "service" would silently produce a normal device.
        entry_type=DeviceEntryType.SERVICE,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CellarTrackerConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""
    coordinator: WineCellarData = entry.runtime_data

    currency = normalize_currency(
        entry.options.get(CONF_CURRENCY, entry.data.get(CONF_CURRENCY, DEFAULT_CURRENCY))
    )

    device_info = cellar_device_info(entry)

    sensors = [
        TotalBottlesSensor(coordinator, device_info, entry.entry_id),
        TotalValueSensor(coordinator, device_info, entry.entry_id, currency),
        ReadyToDrinkSensor(coordinator, device_info, entry.entry_id),
        PastDrinkWindowSensor(coordinator, device_info, entry.entry_id),
        CellarLastSyncSensor(coordinator, device_info, entry.entry_id),
    ]

    # Three per configured rack, and none for a cellar without LEDs.
    for rack in coordinator.racks:
        sensors.append(RackGridSensor(coordinator, device_info, entry.entry_id, rack))
        sensors.append(RackOffRackSensor(coordinator, device_info, entry.entry_id, rack))
        sensors.append(RackLightingSensor(coordinator, device_info, entry.entry_id, rack))
    if coordinator.racks:
        sensors.append(RackCurrentSensor(coordinator, device_info, entry.entry_id))

    async_add_entities(sensors)
    # A Delivery sensor per board as the board directory finds them (docs 8.7).
    entry.async_on_unload(
        async_track_board_delivery(hass, entry.entry_id, device_info, async_add_entities)
    )


class TotalBottlesSensor(CoordinatorEntity[WineCellarData], SensorEntity):
    """How many bottles the cellar currently holds."""

    # Home Assistant composes the friendly name as "<device> <entity>", so the
    # entity name must not repeat the integration's own name. The name itself
    # comes from strings.json via the translation key, not from a literal here.
    _attr_has_entity_name = True

    def __init__(self, coordinator: WineCellarData, device_info: DeviceInfo, entry_id: str) -> None:
        super().__init__(coordinator)
        self.entity_description = DESCRIPTIONS_BY_KEY["total_bottles"]
        self._attr_unique_id = f"{entry_id}_total_bottles"
        self._attr_device_info = device_info

    @property
    def native_value(self) -> int:
        return _count(self.coordinator.data, "total_bottles")


class TotalValueSensor(CoordinatorEntity[WineCellarData], SensorEntity):
    """What the cellar is worth, in the configured currency.

    MONETARY with state_class TOTAL, so Home Assistant keeps a long-term
    statistic - cellar value over time being the reason to have the sensor.
    That also means the unit cannot change without invalidating the existing
    statistic, which is why the options flow warns before letting it happen.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: WineCellarData,
        device_info: DeviceInfo,
        entry_id: str,
        currency: str = DEFAULT_CURRENCY,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = DESCRIPTIONS_BY_KEY["total_value"]
        self._attr_unique_id = f"{entry_id}_total_value"
        self._attr_device_info = device_info
        # The one field the description cannot hold: it is per-entry.
        self._attr_native_unit_of_measurement = currency

    @property
    def native_value(self) -> float:
        data = self.coordinator.data
        return 0.0 if data is None else data.get("total_value", 0.0)


class _BottleCountSensor(CoordinatorEntity[WineCellarData], SensorEntity):
    """Shared shape for the drink-window counters.

    Both are plain counts the coordinator computed during the parse, so they
    add no work at read time and - importantly - no entity per bottle. That is
    the property that keeps a 1,000-bottle cellar cheap, and these counters
    exist to give drink-window information without giving it up.
    """

    _attr_has_entity_name = True
    # A literal union rather than a bare str: it is used to index CellarData,
    # and only a literal lets the checker confirm the key exists at all.
    _data_key: Literal["ready_to_drink", "past_drink_window"]

    def __init__(self, coordinator: WineCellarData, device_info: DeviceInfo, entry_id: str) -> None:
        super().__init__(coordinator)
        self.entity_description = DESCRIPTIONS_BY_KEY[self._data_key]
        self._attr_unique_id = f"{entry_id}_{self._data_key}"
        self._attr_device_info = device_info

    @property
    def native_value(self) -> int:
        return _count(self.coordinator.data, self._data_key)


class ReadyToDrinkSensor(_BottleCountSensor):
    """Bottles whose drinking window includes this year."""

    _data_key = "ready_to_drink"


class PastDrinkWindowSensor(_BottleCountSensor):
    """Bottles whose drinking window ended before this year."""

    _data_key = "past_drink_window"


class CellarLastSyncSensor(CoordinatorEntity[WineCellarData], SensorEntity):
    """When the cellar last synchronised with CellarTracker.

    This replaces a status sensor that reported "Connected" or "Empty". After
    the first refresh ``coordinator.data`` is always a non-empty dict - an
    empty cellar still yields ``{"total_bottles": 0, ...}`` - and before it the
    entity is unavailable anyway, so "Empty" was unreachable and "Connected"
    only restated the availability the entity already reports.

    It keeps the old unique id, so the existing entity is repurposed rather
    than orphaned and a second one is not created. Nothing could have been
    triggering on the old value, which never changed.

    A timestamp is what a user actually needs from a diagnostic entity here: it
    is how you tell that an integration polling every six hours is still alive.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: WineCellarData, device_info: DeviceInfo, entry_id: str) -> None:
        super().__init__(coordinator)
        self.entity_description = DESCRIPTIONS_BY_KEY["last_synchronised"]
        self._attr_unique_id = f"{entry_id}_inventory_status"
        self._attr_device_info = device_info

    @property
    def native_value(self) -> datetime | None:
        """The last successful refresh, or None if none has happened yet."""
        return self.coordinator.last_success


def rack_slug(location: str) -> str:
    """A unique-id fragment for a rack, stable across renames of its sensors.

    Readable, plus a short hash of the exact location: the readable part alone
    collapses "Wine Rack 1" and "Wine-Rack-1", or any two all non-ASCII names,
    into one id, and Home Assistant would then drop one rack's sensors.
    """
    readable = re.sub(r"[^a-z0-9]+", "_", location.casefold()).strip("_") or "rack"
    return f"{readable}_{hashlib.sha256(location.encode('utf-8')).hexdigest()[:8]}"


class _RackSensor(CoordinatorEntity[WineCellarData], SensorEntity):
    """Shared shape for the per-rack sensors.

    Keyed by the rack's CellarTracker location, which is what the user typed
    and what the bottles are filed under. Renaming a location in CellarTracker
    and in the options therefore makes a new entity, which is right: the old
    one described a rack that no longer has that name anywhere.
    """

    _attr_has_entity_name = True
    _key: Literal["rack_grid", "rack_off_rack", "rack_lighting"]

    def __init__(
        self,
        coordinator: WineCellarData,
        device_info: DeviceInfo,
        entry_id: str,
        rack: Rack,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = DESCRIPTIONS_BY_KEY[self._key]
        self._rack = rack
        self._attr_unique_id = f"{entry_id}_{self._key}_{rack_slug(rack.location)}"
        self._attr_device_info = device_info
        self._attr_translation_placeholders = {"rack": rack.location}

    def _state(self) -> RackState | None:
        data = self.coordinator.data
        racks = None if data is None else data.get("racks")
        return None if racks is None else racks.get(self._rack.location)


class RackGridSensor(_RackSensor):
    """One state character per bin of a rack, for its LED node to paint.

    The node's ``light_rack`` action takes this string as it is. Characters
    are row-major over the rack's whole envelope - ``.NARUP``: empty, no
    window, aging, ready, drink this year, past - and bins the rack does not
    have are always ``.``, so the length never depends on the shape.
    """

    _key = "rack_grid"
    # Copies of the grid's own size and counters, changing with every
    # dashboard request: needed now, by the paint automation, not as history.
    _unrecorded_attributes = frozenset({"highlight_grid", "picture", "locator", "revision"})

    def __init__(
        self,
        coordinator: WineCellarData,
        device_info: DeviceInfo,
        entry_id: str,
        rack: Rack,
    ) -> None:
        super().__init__(coordinator, device_info, entry_id, rack)
        # Static, so an automation can check it is talking to the rack it
        # thinks it is without parsing the options.
        self._shape = {
            "location": rack.location,
            "rows": rack.rows,
            "columns": rack.cols,
        }

    async def async_added_to_hass(self) -> None:
        """Say so whenever the racks are asked to show something else."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_RACK_LIGHTS, self.async_write_ha_state)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The rack's shape, and what its lights were last asked to show.

        ``showing`` is what the paint automation checks before a background
        repaint, so a sync neither lights a rack that went dark nor wipes a
        highlight someone is looking at. ``picture`` and ``locator`` are what
        a board that has just come back should get; ``revision`` is how the
        automation tells a request that is still the newest from one a later
        request has replaced; ``manual`` is the rack's Manual control switch.
        ``highlight_grid`` is kept for automations written before ``picture``.
        See rack_lights.py.
        """
        # Home Assistant types hass as always set, but it is None until the
        # entity is added.
        hass: HomeAssistant | None = self.hass
        if hass is None:
            return dict(self._shape)
        return {
            **self._shape,
            **rack_attributes(
                hass,
                self._rack,
                self.native_value,
                self.coordinator.racks_idle_off,
                dt_util.utcnow(),
                self.coordinator.lighting_options,
            ),
        }

    @property
    def native_value(self) -> str | None:
        """None until the first poll that knew about this rack."""
        state = self._state()
        return None if state is None else state["grid"]


class RackOffRackSensor(_RackSensor):
    """Bottles filed at a rack that no bin on it will light.

    A bin outside the rack, in a gap the rack does not have, or unreadable.
    Typically what a rebuild leaves behind; re-bin them in CellarTracker.
    """

    _key = "rack_off_rack"
    # The list is for finding the bottles now, not for history: kept out of
    # the recorder, like the grid would be if it were not the state.
    _unrecorded_attributes = frozenset({"bottles"})

    @property
    def native_value(self) -> int | None:
        state = self._state()
        return None if state is None else state["off_rack"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Which bottles, so they can be found and re-binned in CellarTracker.

        Capped: a rack line with the wrong shape can put a whole rack here,
        and an entity's attributes are not the place for a cellar listing.
        """
        state = self._state()
        off = [] if state is None else state.get("off_rack_bottles", [])
        attributes: dict[str, Any] = {"bottles": off[:MAX_OFF_RACK_LISTED]}
        if len(off) > MAX_OFF_RACK_LISTED:
            attributes["not_listed"] = len(off) - MAX_OFF_RACK_LISTED
        return attributes


# The rack's requested lighting, on its lighting sensor.
_LIGHTING_SETTINGS = (
    "preset",
    "style",
    "brightness",
    "effective_brightness",
    "power_limited",
    "locator_brightness",
    "ambient_rgb",
)


class RackLightingSensor(_RackSensor):
    """What a rack's lights are doing, as one state a dashboard can show.

    ``manual`` while the rack's Manual control is on, ``locate`` while a
    located bin is lit, and otherwise what every rack was last asked to show:
    ``overview``, ``highlight`` or ``off``. Like the grid's attributes it is
    what the integration asked for, not a reading from the boards.

    ``lit_bins`` counts the bins the rack is asked to light (the located one
    alone during a locate; unknown under Manual control or before the first
    sync). ``bin``, ``until`` and ``bottles`` describe a locate: ``until`` is
    None when it is held until something else changes the rack. The state is
    written again the moment a locate's hold runs out.

    ``preset`` (or ``custom``), ``style``, ``brightness`` and
    ``locator_brightness`` are the rack's requested lighting; ``ambient_rgb``
    is the colour of an Ambient bin at full brightness.
    """

    _key = "rack_lighting"
    # Changes with every dashboard request; the state itself is the history.
    _unrecorded_attributes = frozenset({"lit_bins", "bin", "until", "bottles"})

    def __init__(
        self,
        coordinator: WineCellarData,
        device_info: DeviceInfo,
        entry_id: str,
        rack: Rack,
    ) -> None:
        super().__init__(coordinator, device_info, entry_id, rack)
        self._cancel_wait: Any = None

    async def async_added_to_hass(self) -> None:
        """Follow every change to the racks, and the end of a locate's hold."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_RACK_LIGHTS, self._lights_changed)
        )
        self.async_on_remove(self._stop_waiting)
        self._wait_for_locator()

    @callback
    def _lights_changed(self) -> None:
        self._wait_for_locator()
        self.async_write_ha_state()

    @callback
    def _locator_ran_out(self, _now: object) -> None:
        self._cancel_wait = None
        self.async_write_ha_state()

    def _stop_waiting(self) -> None:
        if self._cancel_wait is not None:
            self._cancel_wait()
            self._cancel_wait = None

    def _wait_for_locator(self) -> None:
        """Write the state again when the current locate's hold runs out."""
        self._stop_waiting()
        now = dt_util.utcnow()
        current = locator(self.hass, self._rack.location, now)
        if current is None or current.until is None:
            return
        self._cancel_wait = async_call_later(
            self.hass, (current.until - now).total_seconds(), self._locator_ran_out
        )

    def _status(self) -> dict[str, Any] | None:
        hass: HomeAssistant | None = self.hass
        if hass is None:
            return None
        state = self._state()
        data = self.coordinator.data
        return lighting_status(
            hass,
            self._rack,
            None if state is None else state["grid"],
            None if data is None else data["bottles"],
            self.coordinator.racks_idle_off,
            dt_util.utcnow(),
            options=self.coordinator.lighting_options,
        )

    @property
    def native_value(self) -> str | None:
        status = self._status()
        return None if status is None else status["state"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        status = self._status()
        if status is None:
            return {
                "location": self._rack.location,
                **dict.fromkeys(_LIGHTING_SETTINGS),
                "lit_bins": None,
                "bin": None,
                "until": None,
                "bottles": [],
            }
        return {
            key: status[key]
            for key in ("location", *_LIGHTING_SETTINGS, "lit_bins", "bin", "until", "bottles")
        }


class RackCurrentSensor(CoordinatorEntity[WineCellarData], SensorEntity):
    """What every LED rack together is estimated to draw, in amps.

    The same estimate the shared power budget works with (power.py): from
    the pictures and levels the racks were sent, not a measurement. Under
    Manual control a rack's rows set by hand are unknown, so the estimate
    says it is incomplete and names the racks.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: WineCellarData, device_info: DeviceInfo, entry_id: str) -> None:
        super().__init__(coordinator)
        self.entity_description = DESCRIPTIONS_BY_KEY["rack_current"]
        self._attr_unique_id = f"{entry_id}_rack_current"
        self._attr_device_info = device_info
        self._shown: tuple[Any, ...] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # What Home Assistant writes once this returns.
        self._shown = self._view()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_RACK_LIGHTS, self._write_if_changed)
        )

    def _view(self) -> tuple[Any, ...]:
        return (self.available, self.native_value, repr(self.extra_state_attributes))

    @callback
    def _write_if_changed(self) -> None:
        """Written only when what it shows changed: a CellarTracker poll or a
        rack event that leaves the estimate as it was writes nothing (review
        of the 0.0.48 validation, P3-3)."""
        view = self._view()
        if view != self._shown:
            self._shown = view
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._write_if_changed()

    @property
    def native_value(self) -> float | None:
        hass: HomeAssistant | None = self.hass
        return None if hass is None else estimate(hass)["amps"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        hass: HomeAssistant | None = self.hass
        if hass is None:
            return {}
        shown = estimate(hass)
        return {
            "budget": shown["budget"],
            "budget_configured": shown["budget_configured"],
            "estimate_complete": shown["complete"],
            "manual_racks": shown["manual_racks"],
            "limited_racks": shown["limited_racks"],
            "uncertain_racks": shown["uncertain_racks"],
            "unseen_a": shown["unseen_a"],
        }


# --- board delivery (docs/board-protocol.md 8.7)

#: A board's delivery as the controller decides it (board_power.delivery).
DELIVERY_STATES = ["confirmed", "pending", "unknown", "unconfirmed", "offline"]

#: Inventory fields that are the sensor's identity or state, not attributes.
_NOT_ATTRIBUTES = frozenset({"key", "name", "delivery", "older", "first_row"})


def _delivery_uid(entry_id: str, key: str) -> str:
    return f"{entry_id}_delivery_" + "".join(c if c.isalnum() else "_" for c in key)


def _board_view(inventory: dict[str, Any], key: str) -> tuple[Any, ...] | None:
    """(state, attributes) of a board or a rack of older boards, None when
    the inventory no longer lists it."""
    if key.startswith("rack:"):
        for rack in inventory["racks"]:
            older = rack["older"]
            if older is not None and f"rack:{location_key(rack['location'])}" == key:
                attrs = {k: v for k, v in older.items() if k != "delivery"}
                attrs["driver"] = rack["driver"]
                return older["delivery"], attrs
        return None
    for board in inventory["boards"]:
        if board["key"] == key and not board["older"]:
            attrs = {k: v for k, v in board.items() if k not in _NOT_ATTRIBUTES}
            return board["delivery"], attrs
    return None


def _delivery_keys(inventory: dict[str, Any]) -> list[tuple[str, str | None]]:
    """(key, location) of every sensor the inventory calls for: one per
    0.0.48 board (location None), one per rack driven by older boards."""
    found: list[tuple[str, str | None]] = [
        (board["key"], None)
        for board in inventory["boards"]
        if not board["older"] and board["key"].startswith("mac:")
    ]
    found += [
        (f"rack:{location_key(rack['location'])}", rack["location"])
        for rack in inventory["racks"]
        if rack["older"] is not None
    ]
    return found


def _attaches_by_device_entry() -> bool:
    """Whether Home Assistant attaches an entity to another integration's
    device through ``entity.device_entry`` (its helpers have
    ``async_entity_id_to_device`` since then). From 2026 devices belong to one
    config entry: a device_info naming the ESPHome device's MAC no longer
    finds it and creates a device of the integration's own instead (seen in
    2026.10 by the compatibility run, docs/validation-0.0.48.md)."""
    try:
        from homeassistant.helpers import device as device_helpers  # noqa: PLC0415
    except ImportError:
        return False
    return hasattr(device_helpers, "async_entity_id_to_device")


def _board_sensor(hass: HomeAssistant, entry_id: str, key: str) -> BoardDeliverySensor:
    """A 0.0.48 board's Delivery sensor, on the board's own ESPHome device."""
    connection = (CONNECTION_NETWORK_MAC, key.removeprefix("mac:"))
    if _attaches_by_device_entry():
        device = dr.async_get(hass).async_get_device(connections={connection})
        sensor = BoardDeliverySensor(entry_id, key, None, None)
        sensor.device_entry = device
        return sensor
    # Home Assistant before 2026 finds the device by its MAC connection.
    return BoardDeliverySensor(entry_id, key, DeviceInfo(connections={connection}), None)


@callback
def async_track_board_delivery(
    hass: HomeAssistant,
    entry_id: str,
    device_info: DeviceInfo,
    async_add_entities: Callable[[list[SensorEntity]], Any],
) -> Callable[[], None]:
    """Add a Delivery sensor for every board and older rack the link lists,
    now and whenever a new one appears; each is added once per setup.
    Returns what undoes the tracking (the entry unloads it)."""
    added: set[str] = set()

    @callback
    def _add_new() -> None:
        link = board_link(hass)
        if link is None:
            return
        new: list[SensorEntity] = []
        for key, location in _delivery_keys(link.snapshot()):
            if key in added:
                continue
            added.add(key)
            if location is None:
                sensor = _board_sensor(hass, entry_id, key)
            else:
                sensor = BoardDeliverySensor(entry_id, key, device_info, location)
            new.append(sensor)
        if new:
            async_add_entities(new)

    _add_new()
    return async_dispatcher_connect(hass, SIGNAL_BOARD_HEALTH, _add_new)


class BoardDeliverySensor(SensorEntity):
    """Whether a board shows what it was asked to, confirmed by its own
    report: one per 0.0.48 board on its ESPHome device, one per rack of
    older boards on the integration's device (docs 8.7). It writes only when
    its own part of the inventory changes; times are timestamps."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = DELIVERY_STATES

    def __init__(
        self, entry_id: str, key: str, device_info: DeviceInfo | None, location: str | None
    ) -> None:
        self._key = key
        self._attr_unique_id = _delivery_uid(entry_id, key)
        self._attr_device_info = device_info
        if location is None:
            self._attr_translation_key = "board_delivery"
            self._attr_icon = "mdi:check-network-outline"
        else:
            self._attr_translation_key = "rack_delivery"
            self._attr_translation_placeholders = {"location": location}
            self._attr_icon = "mdi:help-network-outline"
        self._shown: tuple[Any, ...] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._shown = self._view()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_BOARD_HEALTH, self._changed)
        )

    def _view(self) -> tuple[Any, ...] | None:
        hass: HomeAssistant | None = self.hass
        link = board_link(hass) if hass is not None else None
        return None if link is None else _board_view(link.snapshot(), self._key)

    @callback
    def _changed(self) -> None:
        view = self._view()
        if view != self._shown:
            self._shown = view
            self.async_write_ha_state()

    @property
    def device_info(self) -> DeviceInfo | None:
        return self._attr_device_info

    @property
    def available(self) -> bool:
        return self._shown is not None

    @property
    def native_value(self) -> str | None:
        return None if self._shown is None else self._shown[0]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {} if self._shown is None else dict(self._shown[1])
