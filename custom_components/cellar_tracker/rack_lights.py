"""What the LED racks should be showing, as far as the integration has asked.

The integration never talks to the boards, so this is what it last asked them
to show, not a reading from them. It answers the questions the paint
automation has to answer without the integration's help:

* May a sync, a grid change or a board coming back repaint the overview, or
  would that light a rack that is meant to be dark or wipe a highlight someone
  is looking at? (``showing``)
* What should a board that has just come back show? (``picture`` and
  ``locator``: the picture under it and the bin lit on top, if any)
* Is a request it is about to send still the newest for that rack?
  (``revision``)
* Is the rack under manual control, so nothing in the background may touch
  it? (``manual``)

``showing`` is shared by every rack, because the dashboard's requests and the
idle timer are: ``overview`` - every rack shows the cellar; ``highlight`` - a
filter or a search; ``off`` - the racks went dark after being left alone. For a
highlight it also keeps the grid each rack was sent.

The rest is per rack, by Location. ``revision`` goes up whenever what that rack
should show changes, and every event the integration fires for a rack carries
the revision it was fired at; the paint automation sends nothing for an event
whose revision is no longer the rack's, because a newer request has replaced
it. ``locator`` is the bin a locate lit and until when, kept so a board that
reboots in the middle of the hold gets it back with the time it has left.

``manual`` is the rack's Manual control switch. While it is on, nothing the
integration does in the background paints that rack - not a sync, not the idle
timer, not a board coming back - and anything the user asks for from the
dashboard first turns it off again. ``manual_changed_by`` says which.

The racks start dark when they are set to turn off by themselves, and on the
overview otherwise, which is how they behaved before there was a choice.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import DOMAIN
from .lighting import LightingOptions, LightingSettings, overview_picture
from .racks import Rack, location_key

Showing = Literal["overview", "highlight", "off"]

# Sent whenever anything here changes, so the grid sensors and the Manual
# control switches can say so.
SIGNAL_RACK_LIGHTS = f"{DOMAIN}_rack_lights"

_SHOWING = f"{DOMAIN}_rack_lights_showing"
_HIGHLIGHT = f"{DOMAIN}_rack_lights_highlight"
_OFF_ON_REQUEST = f"{DOMAIN}_rack_lights_off_on_request"
_RACKS = f"{DOMAIN}_rack_lights_racks"


@dataclass(frozen=True)
class Locator:
    """A bin a locate lit, and until when; ``until`` None holds it."""

    bin: str
    until: datetime | None
    # The colour asked for; (0, 0, 0) is the board's own. Kept so a board
    # that reconnects gets the locator back as it was.
    colour: tuple[int, int, int] = (0, 0, 0)
    # The request that lit it: locating the same bin again is a new locate,
    # which a board must be sent even if bin, colour and hold match.
    revision: int = 0


@dataclass
class _RackLights:
    revision: int = 0
    locator: Locator | None = None
    manual: bool = False
    manual_changed_by: str | None = None
    lighting: LightingSettings = LightingSettings()
    # What this rack alone was asked to show (the controls script's overview
    # or lights off for its own rack), over what every rack was asked for.
    # Any request for every rack ends it.
    showing: Showing | None = None


def _rack(hass: HomeAssistant, location: str) -> _RackLights:
    racks: dict[str, _RackLights] = hass.data.setdefault(_RACKS, {})
    return racks.setdefault(location_key(location), _RackLights())


_CHANGE_HOOK = f"{DOMAIN}_rack_lights_change_hook"


def set_change_hook(hass: HomeAssistant, hook: Callable[[HomeAssistant], None] | None) -> None:
    """Something to run, at once, whenever anything here changes.

    The power budget (rack_power.py): it works the effective levels out again
    before the change is announced, so an event fired right after it - a
    paint, a locate - already finds the new levels on the grid sensor.
    """
    hass.data[_CHANGE_HOOK] = hook


def _changed(hass: HomeAssistant) -> None:
    hook = hass.data.get(_CHANGE_HOOK)
    if hook is not None:
        hook(hass)
    async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)


# --- Shared by every rack ----------------------------------------------------


def showing(hass: HomeAssistant, idle_off: int) -> Showing:
    """What the racks were last asked to show."""
    current: Showing | None = hass.data.get(_SHOWING)
    if current is not None:
        return current
    return "off" if idle_off else "overview"


def off_on_request(hass: HomeAssistant) -> bool:
    """Whether the racks are dark because someone asked for that.

    Rather than because they were left alone: ``turn_off_racks`` keeps them
    dark until something asks for them again, a reload of the integration
    included, while dark by the idle timer is the idle option's to undo.
    """
    return bool(hass.data.get(_OFF_ON_REQUEST)) and hass.data.get(_SHOWING) == "off"


def highlight_grid(hass: HomeAssistant, location: str) -> str | None:
    """The grid a highlight sent this rack, or None when none is showing."""
    if hass.data.get(_SHOWING) != "highlight":
        return None
    grids: Mapping[str, str] = hass.data.get(_HIGHLIGHT) or {}
    return grids.get(location)


def set_showing(
    hass: HomeAssistant,
    value: Showing,
    highlight: Mapping[str, str] | None = None,
    painted: Iterable[str] = (),
    *,
    on_request: bool = False,
    keep: Iterable[str] = (),
) -> None:
    """Record what the racks were asked to show.

    ``on_request`` marks an ``off`` someone asked for; see off_on_request.
    ``keep`` are racks whose own request (``set_rack_showing``) stands: every
    other rack's ends here.

    ``highlight`` is the grid each rack was sent, by Location; it is kept only
    while ``value`` is ``highlight``. ``painted`` are the racks the request is
    about to repaint: each gets a new revision and loses its locator, because
    the picture they are sent replaces both.
    """
    grids = dict(highlight or {}) if value == "highlight" else {}
    changed = hass.data.get(_SHOWING) != value or (hass.data.get(_HIGHLIGHT) or {}) != grids
    hass.data[_SHOWING] = value
    hass.data[_HIGHLIGHT] = grids
    hass.data[_OFF_ON_REQUEST] = value == "off" and on_request
    kept = {location_key(location) for location in keep}
    for key, rack_state in (hass.data.get(_RACKS) or {}).items():
        if rack_state.showing is not None and key not in kept:
            rack_state.showing = None
            changed = True
    for location in painted:
        rack = _rack(hass, location)
        rack.revision += 1
        rack.locator = None
        changed = True
    if changed:
        _changed(hass)


# --- Per rack ----------------------------------------------------------------


def rack_showing(hass: HomeAssistant, location: str, idle_off: int) -> Showing:
    """What this rack was last asked to show: on its own, or with every rack."""
    own = _rack(hass, location).showing
    return own if own is not None else showing(hass, idle_off)


def own_showing(hass: HomeAssistant, location: str) -> Showing | None:
    """What this rack alone was asked to show, if anything."""
    return _rack(hass, location).showing


def set_rack_showing(hass: HomeAssistant, location: str, value: Showing) -> None:
    """Record a request for this rack alone: an overview or lights off.

    Like ``set_showing`` for one rack: the picture it is about to be sent
    replaces its locator, at a new revision.
    """
    rack = _rack(hass, location)
    rack.showing = value
    rack.revision += 1
    rack.locator = None
    _changed(hass)


def revision(hass: HomeAssistant, location: str) -> int:
    """The rack's revision: the newest request for it carries this number."""
    return _rack(hass, location).revision


def set_locator(
    hass: HomeAssistant,
    location: str,
    bin_id: str,
    seconds: int,
    now: datetime,
    colour: tuple[int, int, int] = (0, 0, 0),
) -> int:
    """Record a locate on this rack and return its new revision."""
    rack = _rack(hass, location)
    rack.revision += 1
    rack.locator = Locator(
        bin_id,
        None if seconds <= 0 else now + timedelta(seconds=seconds),
        colour,
        rack.revision,
    )
    _changed(hass)
    return rack.revision


def last_locator(hass: HomeAssistant, location: str) -> Locator | None:
    """The rack's last locator, also one whose hold has run out."""
    return _rack(hass, location).locator


def locator_ran_out(hass: HomeAssistant, location: str, now: datetime) -> bool:
    """Whether the rack's last locator ended by its hold running out.

    Rather than by a request replacing it: the board brings the picture
    under it back by itself then.
    """
    current = _rack(hass, location).locator
    return current is not None and current.until is not None and current.until <= now


def locator(hass: HomeAssistant, location: str, now: datetime) -> Locator | None:
    """The bin lit on this rack now, or None, including when its hold is over."""
    current = _rack(hass, location).locator
    if current is None or (current.until is not None and current.until <= now):
        return None
    return current


def manual(hass: HomeAssistant, location: str) -> bool:
    """Whether the rack's Manual control switch is on."""
    return _rack(hass, location).manual


def manual_changed_by(hass: HomeAssistant, location: str) -> str | None:
    """What last turned the rack's Manual control on or off."""
    return _rack(hass, location).manual_changed_by


def set_manual(hass: HomeAssistant, location: str, value: bool, changed_by: str) -> bool:
    """Turn the rack's Manual control on or off; True when that changed it.

    Either way the rack gets a new revision, so nothing sent before the change
    is sent after it, and a running locator is forgotten: the integration no
    longer asks for it.
    """
    rack = _rack(hass, location)
    if rack.manual == value:
        return False
    rack.manual = value
    rack.manual_changed_by = changed_by
    rack.locator = None
    rack.revision += 1
    _changed(hass)
    return True


def lighting(hass: HomeAssistant, location: str) -> LightingSettings:
    """The rack's requested brightness, locator brightness and style."""
    return _rack(hass, location).lighting


def set_lighting(hass: HomeAssistant, changes: Mapping[str, LightingSettings]) -> bool:
    """Record new lighting settings by Location; True when any changed.

    No new revision: the boards scale what they already show, so nothing sent
    before is out of date, and a locator stays lit. A new style changes the
    overview, which the grid sensor's ``overview`` attribute says.
    """
    changed = False
    for location, settings in changes.items():
        rack = _rack(hass, location)
        if rack.lighting != settings:
            rack.lighting = settings
            changed = True
    if changed:
        _changed(hass)
    return changed


def all_lighting(hass: HomeAssistant) -> dict[str, LightingSettings]:
    """Every rack's lighting settings, by location key, for the store."""
    racks: dict[str, _RackLights] = hass.data.setdefault(_RACKS, {})
    return {key: rack.lighting for key, rack in racks.items()}


def styled_overview(hass: HomeAssistant, rack: Rack, grid: str) -> str:
    """The rack's overview in its style: the drinking-window grid, or Ambient."""
    return overview_picture(rack, grid, lighting(hass, rack.location).style)


def picture(hass: HomeAssistant, location: str, overview: str, cells: int, idle_off: int) -> str:
    """The grid a board of this rack should hold now, under any locator."""
    now_showing = rack_showing(hass, location, idle_off)
    if now_showing == "off":
        return "." * cells
    if now_showing == "highlight":
        kept = highlight_grid(hass, location)
        if kept is not None and len(kept) == cells:
            return kept
    return overview


def rack_attributes(
    hass: HomeAssistant,
    rack: Rack,
    grid: str | None,
    idle_off: int,
    now: datetime,
    options: LightingOptions | None = None,
) -> dict[str, Any]:
    """What a rack's grid sensor says about its lights, for the paint automation.

    ``grid`` is the drinking-window grid, the sensor's state; ``overview`` is
    what the rack shows when nothing else is asked for, in its style.
    ``levels`` is what the boards scale the picture and the locator by, the
    colour of an Ambient bin, and their own revision: the effective levels,
    within the power budget (rack_power.py). ``picture`` and ``locator`` are
    what the boards were last allowed to be sent, which may still be waiting
    for room in the budget behind what was asked: a sync repaints that
    picture and a board that reconnects gets both back, so nothing reaches a
    board around the budget. ``revision`` goes with them: the last request
    the boards were sent, so a run for it is not dropped because a newer
    request is still waiting for room.
    """
    # Imported here: the budget reads this module's state.
    from .rack_power import admitted, legacy_send_number, levels_attribute, rack_driver

    current = locator(hass, rack.location, now)
    overview = None if grid is None else styled_overview(hass, rack, grid)
    requested = (
        None if overview is None else picture(hass, rack.location, overview, rack.cells, idle_off)
    )
    given = admitted(hass, rack.location)
    sent_revision = revision(hass, rack.location)
    if given is not None:
        sent_revision = given.revision
        requested = given.grid
        current = given.locator
        if current is not None and current.until is not None and current.until <= now:
            current = None
    return {
        "overview": overview,
        # Who sends to the rack (docs 8.6): the paint blueprint sends nothing
        # to a rack whose boards the integration drives.
        "driver": rack_driver(hass, rack.location),
        # A rack of older boards: the newest send. The paint blueprint makes
        # a send's calls only while this is still its number.
        "send": legacy_send_number(hass, rack.location),
        "levels": levels_attribute(hass, rack.location),
        "showing": rack_showing(hass, rack.location, idle_off),
        "highlight_grid": highlight_grid(hass, rack.location),
        "picture": requested,
        "locator": None
        if current is None
        else {
            "bin": current.bin,
            "until": None if current.until is None else current.until.isoformat(),
            "colour": list(current.colour),
        },
        "manual": manual(hass, rack.location),
        "revision": sent_revision,
    }
