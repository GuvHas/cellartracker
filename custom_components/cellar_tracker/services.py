"""Native actions for the CellarTracker integration.

``refresh`` triggers an immediate sync. ``get_wine_by_bin`` returns what is in a
rack coordinate, for a script or automation to act on - an LED driver asking
"what is in A1?" and lighting the answer.

``locate_bottle``, ``highlight_bottles``, ``show_overview`` and
``turn_off_racks`` are what the dashboard calls to put the cellar on the LED
racks, or to put the racks out. They fire events rather
than calling the boards: the integration knows which rack a bottle is on but
not which ESPHome nodes light it, and the rack's own automation does. The
events name the rack by its Location, so each automation acts on its own.

They are registered once, in async_setup: they are global to the component, and
Home Assistant offers no way to unregister a service, the same reason the HTTP
views are registered there.

Neither creates an entity. The bin lookup reads the index the coordinator
already built during the parse, so answering costs a dictionary walk, not a
scan of the cellar.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

import voluptuous as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .analytics import consume_year, drink_status, find_bottles, is_peak
from .board_directory import async_accept_board_history, async_forget_board
from .const import (
    DEFAULT_HIGHLIGHT_SECONDS,
    DEFAULT_LOCATE_SECONDS,
    DOMAIN,
    EVENT_RACK_LOCATE,
    EVENT_RACK_MANUAL,
    EVENT_RACK_PAINT,
)
from .lighting import PRESETS, apply_change
from .rack_lights import (
    Showing,
    lighting,
    locator,
    manual,
    off_on_request,
    own_showing,
    picture,
    rack_showing,
    revision,
    set_locator,
    set_manual,
    set_rack_showing,
    set_showing,
    showing,
    styled_overview,
)
from .rack_power import send_event
from .rack_settings import async_store_lighting
from .racks import ROW_LETTERS, Rack, location_key, parse_bin, rack_grid

if TYPE_CHECKING:
    from .cellar_data import CellarTrackerConfigEntry, WineCellarData

_LOGGER = logging.getLogger(__name__)

# Why a rack's Manual control was turned off, shown on its switch.
BY_HAND = "switched by hand"
BY_SEARCH = "dashboard search"
BY_LOCATE = "dashboard locate"
BY_OVERVIEW = "dashboard overview"
BY_LIGHTS_OFF = "dashboard lights off"

SERVICE_REFRESH = "refresh"
SERVICE_GET_WINE_BY_BIN = "get_wine_by_bin"
SERVICE_LOCATE_BOTTLE = "locate_bottle"
SERVICE_HIGHLIGHT_BOTTLES = "highlight_bottles"
SERVICE_SHOW_OVERVIEW = "show_overview"
SERVICE_TURN_OFF_RACKS = "turn_off_racks"
SERVICE_SET_RACK_LIGHTING = "set_rack_lighting"
SERVICE_FORGET_BOARD = "forget_board"
SERVICE_ACCEPT_BOARD_HISTORY = "accept_board_history"
ATTR_BOARD = "board"

ATTR_BIN = "bin"
ATTR_LOCATION = "location"
ATTR_BOTTLES = "bottles"
ATTR_SECONDS = "seconds"
ATTR_ONLY_IF_DARK = "only_if_dark"
ATTR_PRESET = "preset"
ATTR_BRIGHTNESS = "brightness"
ATTR_LOCATOR_BRIGHTNESS = "locator_brightness"
ATTR_COLOUR = "colour"

# Where the pending "put the overview back" timer of a highlight lives, so a
# new highlight or an explicit overview replaces it rather than racing it.
_RESTORE_TIMER = f"{DOMAIN}_highlight_restore"

REFRESH_SCHEMA = vol.Schema({})

# Generous bounds on what a caller may send, so a malformed or hostile call
# is refused at the schema rather than walked through. A bottle id is a
# 64-character hash with an optional "_<n>"; a bin is a few characters.
MAX_BIN_LENGTH = 32
MAX_BOTTLE_ID_LENGTH = 100
MAX_HIGHLIGHT_BOTTLES = 10000
_BIN_TEXT = vol.All(cv.string, vol.Length(max=MAX_BIN_LENGTH))

# cv.string rather than str: a bin written as `bin: 12` in a script arrives as
# an int, and a bin is a label, not a number.
GET_WINE_BY_BIN_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_BIN): _BIN_TEXT,
        vol.Optional(ATTR_LOCATION): cv.string,
    }
)


_CHANNEL = vol.All(vol.Coerce(int), vol.Range(min=0, max=255))
_PERCENT = vol.All(vol.Coerce(int), vol.Range(min=1, max=100))

# Custom is what a rack shows off a preset, not something to pick.
SET_RACK_LIGHTING_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_LOCATION): cv.string,
        vol.Optional(ATTR_PRESET): vol.In(PRESETS),
        vol.Optional(ATTR_BRIGHTNESS): _PERCENT,
        vol.Optional(ATTR_LOCATOR_BRIGHTNESS): _PERCENT,
    }
)


LOCATE_BOTTLE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_LOCATION): cv.string,
        vol.Required(ATTR_BIN): _BIN_TEXT,
        vol.Optional(ATTR_SECONDS, default=DEFAULT_LOCATE_SECONDS): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=3600)
        ),
        # [0, 0, 0], the default, is the board's own locator colour.
        vol.Optional(ATTR_COLOUR, default=[0, 0, 0]): vol.All(
            vol.ExactSequence([_CHANNEL, _CHANNEL, _CHANNEL]), list
        ),
    }
)

# Bottles by unique_bottle_id: the dashboard already holds them, and an id
# cannot be misread the way a filter or a search would be if the integration
# had to repeat the page's logic to understand it.
HIGHLIGHT_BOTTLES_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_BOTTLES): vol.All(
            cv.ensure_list,
            vol.Length(max=MAX_HIGHLIGHT_BOTTLES),
            [vol.All(cv.string, vol.Length(max=MAX_BOTTLE_ID_LENGTH))],
        ),
        vol.Optional(ATTR_SECONDS, default=DEFAULT_HIGHLIGHT_SECONDS): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=86400)
        ),
    }
)

# only_if_dark is for a door contact or a motion sensor: light the cellar for
# whoever walked in, but never over something the dashboard is showing.
# A location asks for that rack alone: the controls script's commands.
SHOW_OVERVIEW_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ONLY_IF_DARK, default=False): cv.boolean,
        vol.Optional(ATTR_LOCATION): cv.string,
    }
)

TURN_OFF_RACKS_SCHEMA = vol.Schema({vol.Optional(ATTR_LOCATION): cv.string})

FORGET_BOARD_SCHEMA = vol.Schema({vol.Required(ATTR_BOARD): cv.string})
ACCEPT_BOARD_HISTORY_SCHEMA = vol.Schema({})


def _loaded_coordinators(hass: HomeAssistant) -> list[WineCellarData]:
    """Coordinators of every entry that is currently serving requests.

    Ordered by entry id so a legacy install still holding two entries answers
    deterministically instead of by dictionary order.
    """
    entries: list[CellarTrackerConfigEntry] = hass.config_entries.async_entries(DOMAIN)
    return [
        entry.runtime_data
        for entry in sorted(entries, key=lambda e: e.entry_id)
        # Set at setup and cleared at unload, so its presence is what "loaded"
        # means here - the same test the HTTP views use.
        if getattr(entry, "runtime_data", None) is not None
    ]


def _require_loaded(hass: HomeAssistant) -> list[WineCellarData]:
    coordinators = _loaded_coordinators(hass)
    if not coordinators:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_loaded",
        )
    return coordinators


def _service_bottle(bottle: Mapping[str, Any], year: int) -> dict[str, Any]:
    """One bottle as a service response.

    Only what a script needs to act on it. Notes, the price paid and the barcode
    stay out: service responses land in automation traces and logs, which are
    shared far more freely than the cellar itself.
    """
    return {
        "name": bottle.get("Wine"),
        # 0 is how the export writes a non-vintage wine; None says what it means.
        "vintage": consume_year(bottle.get("Vintage")),
        "wine_id": bottle.get("iWine"),
        "location": bottle.get("Location") or "",
        "bin": bottle.get("Bin") or "",
        "drink_window": {
            "begin": consume_year(bottle.get("BeginConsume")),
            "end": consume_year(bottle.get("EndConsume")),
        },
        "drink_status": drink_status(bottle, year),
        "peak": is_peak(bottle, year),
        "unique_bottle_id": bottle.get("unique_bottle_id"),
    }


class _PendingRestore(NamedTuple):
    cancel: Callable[[], None]
    # time.monotonic() at which the overview is due back.
    due: float
    coordinator: WineCellarData


def _cancel_restore(hass: HomeAssistant) -> None:
    pending: _PendingRestore | None = hass.data.pop(_RESTORE_TIMER, None)
    if pending is not None:
        pending.cancel()


def _schedule_restore(hass: HomeAssistant, coordinator: WineCellarData, seconds: int) -> None:
    """Put the overview back in `seconds`, replacing any restore already due."""
    _cancel_restore(hass)

    # @callback: without it Home Assistant runs a plain function on an
    # executor thread, and firing an event from there is not allowed.
    @callback
    def restore(_now: object) -> None:
        hass.data.pop(_RESTORE_TIMER, None)
        if not ((live := _loaded_coordinators(hass)) and live[0] is coordinator):
            return
        if coordinator.racks_idle_off:
            _paint_off(hass, coordinator)
        else:
            # A rack turned off on its own since stays off.
            _paint_overview(hass, coordinator, keep_off=True)

    hass.data[_RESTORE_TIMER] = _PendingRestore(
        async_call_later(hass, seconds, restore), time.monotonic() + seconds, coordinator
    )


def _keep_lit(hass: HomeAssistant, coordinator: WineCellarData) -> None:
    """With the racks set to go dark, start their countdown again from now.

    Every request does this, so the racks stay lit while someone is using the
    dashboard and go dark a set time after the last thing they did.
    """
    if coordinator.racks_idle_off:
        _schedule_restore(hass, coordinator, coordinator.racks_idle_off)


def _keep_restore_off_a_locator(hass: HomeAssistant, hold: int) -> None:
    """Hold back a pending restore until a new locator has had its time.

    The restore repaints with replace_rack, which ends a locator. Without
    this, a bottle opened a few seconds before a highlight expires would be
    lit for those few seconds instead of its hold.
    """
    pending: _PendingRestore | None = hass.data.get(_RESTORE_TIMER)
    if pending is None:
        return
    if hold == 0:
        # Held until something else changes the rack; the next sync does.
        _cancel_restore(hass)
    elif pending.due - time.monotonic() < hold:
        _schedule_restore(hass, pending.coordinator, hold)


def _overview_grid(hass: HomeAssistant, coordinator: WineCellarData, rack: Rack) -> str | None:
    """The rack's overview in its style, or None before the first sync.

    The drinking-window grid the sensor shows, or Ambient's warm white on
    every real bin.
    """
    data = coordinator.data
    states = {} if data is None else data.get("racks") or {}
    state = states.get(rack.location)
    return None if state is None else styled_overview(hass, rack, state["grid"])


async def async_change_rack_lighting(
    hass: HomeAssistant,
    coordinator: WineCellarData,
    racks: list[Rack],
    *,
    preset: str | None = None,
    brightness: int | None = None,
    locator_brightness: int | None = None,
) -> None:
    """Change the racks' brightness or preset, and keep it for the next start.

    No revision changes: the boards scale what they show when the grid
    sensor's ``levels`` change. A new style changes the picture of a rack
    showing the overview (a locator on top of it included), which is sent as
    a paint that keeps the locator, through the power budget like any other.
    A rack under Manual control keeps it, and gets the new levels when it
    goes back to Automatic. Raises ServiceValidationError for a request that
    is refused, before any rack changes.
    """
    levels = coordinator.lighting_options.levels
    try:
        changes = {
            rack.location: apply_change(
                lighting(hass, rack.location),
                levels,
                preset=preset,
                brightness=brightness,
                locator_brightness=locator_brightness,
            )
            for rack in racks
        }
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="lighting_refused",
            translation_placeholders={"reason": str(err)},
        ) from err
    idle_off = coordinator.racks_idle_off

    def pictures() -> dict[str, str]:
        out = {}
        for rack in _automatic_racks(hass, coordinator):
            grid = _overview_grid(hass, coordinator, rack)
            if grid is not None:
                out[rack.location] = picture(hass, rack.location, grid, rack.cells, idle_off)
        return out

    before = pictures()
    await async_store_lighting(hass, changes)
    for location, grid in pictures().items():
        if before.get(location) not in (None, grid):
            _fire_paint(hass, location, grid, False, keep_locator=True)


def _fire_paint(
    hass: HomeAssistant, location: str, grid: str, highlight: bool, *, keep_locator: bool = False
) -> None:
    """Ask a rack's automation to replace its picture, at its current revision.

    ``keep_locator``: the same request in another style, under a locator that
    keeps running (light_rack rather than replace_rack).

    Through the power budget, which holds it back while the other racks
    still have to dim for it.
    """
    send_event(
        hass,
        location,
        EVENT_RACK_PAINT,
        {
            "location": location,
            "grid": grid,
            "highlight": highlight,
            "revision": revision(hass, location),
            "keep_locator": keep_locator,
        },
    )


def _back_to_automatic(hass: HomeAssistant, rack: Rack, changed_by: str) -> bool:
    """A request made on purpose ends a rack's Manual control first."""
    if not set_manual(hass, rack.location, False, changed_by):
        return False
    _LOGGER.info("%s: Manual control off, for a %s", rack.location, changed_by)
    return True


def _automatic_racks(hass: HomeAssistant, coordinator: WineCellarData) -> list[Rack]:
    """The racks a repaint in the background may touch: none under Manual control."""
    return [rack for rack in coordinator.racks if not manual(hass, rack.location)]


def _paint_overview(
    hass: HomeAssistant,
    coordinator: WineCellarData,
    *,
    asked_by: str | None = None,
    keep_off: bool = False,
) -> None:
    """Ask the racks to show the cellar as the grid sensors do.

    ``asked_by`` names a request made on purpose, which takes every rack back
    from Manual control first; without it, racks under Manual are left alone.
    ``keep_off`` leaves dark a rack turned off on its own: the overview coming
    back by itself (a highlight's time running out, a reload) does not undo
    that request.
    """
    if asked_by is not None:
        for rack in coordinator.racks:
            _back_to_automatic(hass, rack, asked_by)
    kept = (
        [rack.location for rack in coordinator.racks if own_showing(hass, rack.location) == "off"]
        if keep_off
        else []
    )
    painted = [
        (rack, grid)
        for rack in _automatic_racks(hass, coordinator)
        if rack.location not in kept
        and (grid := _overview_grid(hass, coordinator, rack)) is not None
    ]
    # Recorded first: a rack's automation compares each event's revision with
    # the sensor's, which must already be the new one when the event lands.
    set_showing(hass, "overview", painted=[rack.location for rack, _ in painted], keep=kept)
    for rack, grid in painted:
        _fire_paint(hass, rack.location, grid, False)


def _paint_off(
    hass: HomeAssistant,
    coordinator: WineCellarData,
    *,
    asked_by: str | None = None,
    on_request: bool = False,
) -> None:
    """Put every rack out, except those under Manual control.

    As an all-empty grid through the same paint event, so the automations
    need nothing new: replace_rack clears the board, which also ends a
    locator, and lights nothing. ``asked_by`` names a request made on
    purpose, which takes every rack back from Manual control first; it and
    ``on_request`` both keep the racks dark through a reload.
    """
    if asked_by is not None:
        for rack in coordinator.racks:
            _back_to_automatic(hass, rack, asked_by)
    racks = _automatic_racks(hass, coordinator)
    set_showing(
        hass,
        "off",
        painted=[rack.location for rack in racks],
        on_request=on_request or asked_by is not None,
    )
    for rack in racks:
        _fire_paint(hass, rack.location, "." * rack.cells, False)


def _named_rack(coordinator: WineCellarData, asked: str) -> Rack:
    """The rack a request names, however its case or spacing differs."""
    rack = next(
        (r for r in coordinator.racks if location_key(r.location) == location_key(asked)), None
    )
    if rack is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_such_rack",
            translation_placeholders={"location": asked or "-"},
        )
    return rack


def _paint_one_rack(
    hass: HomeAssistant,
    coordinator: WineCellarData,
    rack: Rack,
    value: Showing,
    asked_by: str | None,
) -> None:
    """One rack's overview or lights off.

    ``asked_by`` names a request made on purpose, which takes the rack back
    from Manual control first; without it (a door or motion sensor) a rack
    under Manual control is left alone. Recorded before the event, like every
    paint: the power budget works the rack's levels out for the new picture
    before the automation reads them.
    """
    if asked_by is not None:
        _back_to_automatic(hass, rack, asked_by)
    elif manual(hass, rack.location):
        return
    grid = "." * rack.cells if value == "off" else _overview_grid(hass, coordinator, rack)
    if grid is None:
        return
    set_rack_showing(hass, rack.location, value)
    _fire_paint(hass, rack.location, grid, False)


def async_put_racks_out(hass: HomeAssistant, coordinator: WineCellarData) -> None:
    """Start dark, for racks set to go dark by themselves.

    Home Assistant restarting does not reboot the boards, so without this a
    rack lit when it went down would stay lit with nothing left to put it out.
    Otherwise a reload puts the overview back on racks left dark or
    highlighted: the restore timer died with the old coordinator, and the
    paint automation would keep either for good. Racks someone turned off
    with ``turn_off_racks`` stay dark either way, and racks under Manual
    control are left as they are. A bin located on racks turned off is put
    out with them.
    """
    if off_on_request(hass):
        _cancel_restore(hass)
        # A bin located since: the timer that would have ended it died with
        # the reload, and nothing in the background paints dark racks.
        now = dt_util.utcnow()
        if any(locator(hass, r.location, now) for r in _automatic_racks(hass, coordinator)):
            _paint_off(hass, coordinator, on_request=True)
        return
    if coordinator.racks_idle_off:
        if coordinator.racks:
            _cancel_restore(hass)
            _paint_off(hass, coordinator)
    elif showing(hass, 0) != "overview":
        _cancel_restore(hass)
        _paint_overview(hass, coordinator, keep_off=True)


def async_set_manual_control(
    hass: HomeAssistant, coordinator: WineCellarData, rack: Rack, value: bool
) -> None:
    """The rack's Manual control switch, turned on or off by hand.

    On: the rack's boards are told to leave their strands alone, so a row set
    by hand keeps its colour. Off: the rack is sent the picture it should show
    now, with replace_rack, which also puts every row back on the rack picture
    at full brightness.
    """
    if not set_manual(hass, rack.location, value, BY_HAND):
        return
    if value:
        hass.bus.async_fire(
            EVENT_RACK_MANUAL,
            {"location": rack.location, "manual": True, "revision": revision(hass, rack.location)},
        )
        return
    grid = _overview_grid(hass, coordinator, rack)
    if grid is not None:
        idle_off = coordinator.racks_idle_off
        _fire_paint(
            hass,
            rack.location,
            picture(hass, rack.location, grid, rack.cells, idle_off),
            rack_showing(hass, rack.location, idle_off) == "highlight",
        )


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's actions."""

    async def handle_refresh(call: ServiceCall) -> None:
        # Not a bare fetch, nor even request_refresh: Home Assistant's
        # debouncer allows a poll every ten seconds, and ignores a backoff
        # CellarTracker asked for. A refresh that comes too soon is skipped
        # and logged, not raised, so an automation calling it is not stopped.
        await asyncio.gather(
            *(coordinator.async_request_manual_refresh() for coordinator in _require_loaded(hass))
        )

    async def handle_get_wine_by_bin(call: ServiceCall) -> ServiceResponse:
        coordinator = _require_loaded(hass)[0]
        bin_name: str = call.data[ATTR_BIN]
        # Normalised here too, so the response describes the query that was
        # actually run: a blank location is no filter and is echoed as None.
        location: str | None = (call.data.get(ATTR_LOCATION) or "").strip() or None

        data = coordinator.data
        found = (
            []
            if data is None
            else find_bottles(
                data["bottles"], data["location_index"], bin_name=bin_name, location=location
            )
        )
        year = coordinator.current_year()
        return {
            "bin": bin_name,
            "location": location,
            "count": len(found),
            "bottles": [_service_bottle(bottle, year) for bottle in found],
        }

    async def handle_locate_bottle(call: ServiceCall) -> None:
        coordinator = _require_loaded(hass)[0]
        asked = call.data[ATTR_LOCATION].strip()
        bin_name = call.data[ATTR_BIN].strip()
        # The bottle's own Location may differ from the rack line in case or
        # spacing. The event names the rack as configured, because that is the
        # name each rack's automation compares against.
        location = next(
            (
                rack.location
                for rack in coordinator.racks
                if location_key(rack.location) == location_key(asked)
            ),
            None,
        )
        rack = next((r for r in coordinator.racks if r.location == location), None)
        cell = parse_bin(bin_name)
        if rack is None or cell is None or not rack.has(cell):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_on_a_rack",
                translation_placeholders={"location": asked, "bin": bin_name},
            )
        colour: list[int] = list(call.data[ATTR_COLOUR])
        hold: int = call.data[ATTR_SECONDS]
        if coordinator.racks_idle_off:
            # The board holds the bin until the racks go dark, which puts it
            # out with everything else; a hold of its own would bring the
            # previous picture back first.
            hold = 0
            _keep_lit(hass, coordinator)
        else:
            _keep_restore_off_a_locator(hass, hold)
        _back_to_automatic(hass, rack, BY_LOCATE)
        # The bin as the boards' parser reads it best, however it was written.
        canonical = f"{ROW_LETTERS[cell[0]]}{cell[1] + 1}"
        located = {
            "location": location,
            "bin": canonical,
            "seconds": hold,
            "revision": set_locator(
                hass,
                rack.location,
                canonical,
                hold,
                dt_util.utcnow(),
                (colour[0], colour[1], colour[2]),
            ),
            "colour": colour,
        }
        # The event carries the picture that goes under the locator. A rack
        # leaving Manual control was sent no background repaints, and the new
        # revision makes any paint not yet delivered (a search a moment ago)
        # stale, so a board cannot be trusted to hold it already.
        grid = _overview_grid(hass, coordinator, rack)
        if grid is not None:
            located["picture"] = picture(
                hass, rack.location, grid, rack.cells, coordinator.racks_idle_off
            )
        send_event(hass, rack.location, EVENT_RACK_LOCATE, located)

    async def handle_highlight_bottles(call: ServiceCall) -> None:
        coordinator = _require_loaded(hass)[0]
        data = coordinator.data
        if data is None or not coordinator.racks:
            return
        wanted = set(call.data[ATTR_BOTTLES])
        chosen = [b for b in data["bottles"] if b.get("unique_bottle_id") in wanted]
        year = coordinator.current_year()
        _cancel_restore(hass)
        for rack in coordinator.racks:
            _back_to_automatic(hass, rack, BY_SEARCH)
        # Every rack, including one with nothing chosen on it: "show me what is
        # ready" means the other bins go dark, not that they keep their colour.
        grids = {rack.location: rack_grid(chosen, rack, year) for rack in coordinator.racks}
        # Kept, so a board that reboots during the highlight gets it back.
        # Recorded before the events, whose revisions it sets.
        set_showing(hass, "highlight", grids, painted=list(grids))
        for location, grid in grids.items():
            _fire_paint(hass, location, grid, True)
        seconds: int = call.data[ATTR_SECONDS]
        if coordinator.racks_idle_off:
            _keep_lit(hass, coordinator)
        elif seconds:
            _schedule_restore(hass, coordinator, seconds)

    async def handle_show_overview(call: ServiceCall) -> None:
        coordinator = _require_loaded(hass)[0]
        if ATTR_LOCATION in call.data:
            rack = _named_rack(coordinator, call.data[ATTR_LOCATION].strip())
            now = dt_util.utcnow()
            idle_off = coordinator.racks_idle_off
            if call.data[ATTR_ONLY_IF_DARK] and (
                rack_showing(hass, rack.location, idle_off) != "off"
                or locator(hass, rack.location, now) is not None
            ):
                _keep_lit(hass, coordinator)
                return
            _paint_one_rack(
                hass,
                coordinator,
                rack,
                "overview",
                None if call.data[ATTR_ONLY_IF_DARK] else BY_OVERVIEW,
            )
            _keep_lit(hass, coordinator)
            return
        if call.data[ATTR_ONLY_IF_DARK]:
            now = dt_util.utcnow()
            # A bin located on dark racks counts: someone is looking for it.
            idle_off = coordinator.racks_idle_off
            # Each automatic rack's own state: racks turned off one by one
            # are dark although every rack was last asked for the overview,
            # and the idle timer still counting down for them is no sign of
            # anything lit (it is cancelled below).
            racks = _automatic_racks(hass, coordinator)
            lit = any(rack_showing(hass, r.location, idle_off) != "off" for r in racks) or any(
                locator(hass, rack.location, now) for rack in coordinator.racks
            )
            if lit:
                # Someone is still there: keep what is showing a while longer.
                _keep_lit(hass, coordinator)
                return
        _cancel_restore(hass)
        # Someone walking in is not a request to take a rack back from Manual
        # control; the dashboard's overview button is.
        _paint_overview(
            hass,
            coordinator,
            asked_by=None if call.data[ATTR_ONLY_IF_DARK] else BY_OVERVIEW,
        )
        _keep_lit(hass, coordinator)

    async def handle_turn_off_racks(call: ServiceCall) -> None:
        coordinator = _require_loaded(hass)[0]
        # Dark until something asks for them again: no restore is left to
        # bring the overview back, and with the racks set to go dark by
        # themselves there is nothing left to count down. The state is the
        # same "off" the idle timer leaves, so a door sensor lights them again.
        if ATTR_LOCATION in call.data:
            # One rack: the others keep what they show, a pending restore
            # included.
            rack = _named_rack(coordinator, call.data[ATTR_LOCATION].strip())
            _paint_one_rack(hass, coordinator, rack, "off", BY_LIGHTS_OFF)
            return
        _cancel_restore(hass)
        _paint_off(hass, coordinator, asked_by=BY_LIGHTS_OFF)

    async def handle_set_rack_lighting(call: ServiceCall) -> None:
        coordinator = _require_loaded(hass)[0]
        asked = (call.data.get(ATTR_LOCATION) or "").strip()
        racks = [
            rack
            for rack in coordinator.racks
            if not asked or location_key(rack.location) == location_key(asked)
        ]
        if not racks:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_such_rack",
                translation_placeholders={"location": asked or "-"},
            )
        await async_change_rack_lighting(
            hass,
            coordinator,
            racks,
            preset=call.data.get(ATTR_PRESET),
            brightness=call.data.get(ATTR_BRIGHTNESS),
            locator_brightness=call.data.get(ATTR_LOCATOR_BRIGHTNESS),
        )

    async def handle_forget_board(call: ServiceCall) -> None:
        # Only a board that is gone: one still present would be rediscovered
        # at once, so "forgetting" it would only hide its history.
        board = call.data[ATTR_BOARD].strip()
        if not await async_forget_board(hass, board):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="board_not_missing",
                translation_placeholders={"board": board},
            )

    hass.services.async_register(DOMAIN, SERVICE_REFRESH, handle_refresh, schema=REFRESH_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_FORGET_BOARD, handle_forget_board, schema=FORGET_BOARD_SCHEMA
    )

    async def handle_accept_board_history(call: ServiceCall) -> None:
        await async_accept_board_history(hass)

    hass.services.async_register(
        DOMAIN,
        SERVICE_ACCEPT_BOARD_HISTORY,
        handle_accept_board_history,
        schema=ACCEPT_BOARD_HISTORY_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_RACK_LIGHTING,
        handle_set_rack_lighting,
        schema=SET_RACK_LIGHTING_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_LOCATE_BOTTLE, handle_locate_bottle, schema=LOCATE_BOTTLE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_HIGHLIGHT_BOTTLES,
        handle_highlight_bottles,
        schema=HIGHLIGHT_BOTTLES_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SHOW_OVERVIEW, handle_show_overview, schema=SHOW_OVERVIEW_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_TURN_OFF_RACKS, handle_turn_off_racks, schema=TURN_OFF_RACKS_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_WINE_BY_BIN,
        handle_get_wine_by_bin,
        schema=GET_WINE_BY_BIN_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
