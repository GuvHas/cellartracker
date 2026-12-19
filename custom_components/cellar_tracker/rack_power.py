"""The racks' effective brightness: what they are asked for, within the budget.

Each rack has a requested brightness (its preset or slider) and an effective
one, the level the boards are sent: the requested level times one common
factor that keeps every rack together within the power budget (power.py).
Racks under Manual control keep the level they had and count against the
budget as they were.

The effective levels go to the boards through the grid sensor's ``levels``
attribute, with their own ``revision``: a new level never makes a picture or a
locator out of date, and a picture never makes levels out of date.

Until the boards have had time to take everything sent (two seconds after the
last change), a rack may show any picture sent since it last settled with any
level sent since, in whatever order the calls land: power.Display keeps them
all, and every step is costed against the worst mix of every rack. Levels
then go in steps, first only down; a new picture or locator (an event to the
rack's automation, ``send_event``) waits for the dimming when even 1 % on the
other racks would not make room for it yet. A newer change restarts the two
seconds rather than releasing what the boards may still show. Two seconds is
a schedule, not an acknowledgement: the integration cannot see whether a
board took a step (a board that is offline did not), so this is best effort
until the boards report back (planned for 0.0.48). The boards' own
per-strand current limit and the fuses stay the protection.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .board_power import Want, WantLocator
from .board_protocol import Legacy
from .board_protocol import Levels as BoardLevels
from .const import (
    DOMAIN,
    EVENT_RACK_LOCATE,
    EVENT_RACK_MANUAL,
    EVENT_RACK_PAINT,
    SIGNAL_BOARD_LINK,
)
from .lighting import LightingOptions
from .power import (
    Display,
    Levels,
    RackLoad,
    effective_levels,
    least_budget_a,
    picture_of,
    step_levels,
)
from .rack_installed import installed
from .rack_lights import (
    SIGNAL_RACK_LIGHTS,
    Locator,
    last_locator,
    lighting,
    locator,
    locator_ran_out,
    manual,
    picture,
    rack_showing,
    revision,
    set_change_hook,
    styled_overview,
)
from .racks import location_key, parse_bin

# How long the boards get to take a first, dimming step before the second.
SETTLE_SECONDS = 2.0

_POWER = f"{DOMAIN}_rack_power"


@dataclass
class _Sent:
    level: int = 100
    locate: int = 100
    ambient: tuple[int, int, int] = (255, 140, 40)
    revision: int = 0

    @property
    def levels(self) -> Levels:
        return (self.level, self.locate, self.ambient)


@dataclass
class _Power:
    coordinator: Any = None
    racks: dict[str, _Sent] = field(default_factory=dict)
    # What each rack's boards may show until they settle.
    displays: dict[str, Display] = field(default_factory=dict)
    # What each rack was asked for at the last rebalance.
    loads: dict[str, RackLoad] = field(default_factory=dict)
    # What each rack's boards were last allowed to be sent.
    admitted: dict[str, Picture] = field(default_factory=dict)
    # A rack of older boards the controller sends to through events: what
    # it last sent, picture and levels (docs 8.6).
    shown: dict[str, tuple[Picture, _Sent]] = field(default_factory=dict)
    # Its newest send's number: the paint blueprint makes a send's calls
    # only while it is still this one.
    send: dict[str, int] = field(default_factory=dict)
    # Each rack's locator hold end on the link's clock, turned from the wall
    # clock once per locator: (revision, wall-clock end, link-clock end).
    deadlines: dict[str, tuple[object, Any, float]] = field(default_factory=dict)
    # Something asked for is waiting for room in the budget.
    hold: bool = False
    cancel_step: Callable[[], None] | None = None
    # Rebalances when the next locator's hold runs out.
    cancel_expiry: Callable[[], None] | None = None
    busy: bool = False
    # The estimate the sensors were last told about.
    published: float | None = None
    #: Who sent to each rack when the grid sensors were last told (docs 8.6).
    drivers: dict[str, str] = field(default_factory=dict)
    # Racks back to Automatic whose boards were told so while the picture
    # that would have ended Manual control waits for room.
    released: set[str] = field(default_factory=set)


def _power(hass: HomeAssistant) -> _Power:
    state: _Power | None = hass.data.get(_POWER)
    if state is None:
        state = _Power()
        hass.data[_POWER] = state
    return state


def _sent(hass: HomeAssistant, location: str) -> _Sent:
    return _power(hass).racks.setdefault(location_key(location), _Sent())


def levels(hass: HomeAssistant, location: str) -> int:
    """The rack's effective brightness, as last sent."""
    return _sent(hass, location).level


def levels_revision(hass: HomeAssistant, location: str) -> int:
    return _sent(hass, location).revision


def levels_attribute(hass: HomeAssistant, location: str) -> dict[str, Any]:
    sent = _sent(hass, location)
    if rack_driver(hass, location) == "events":
        sent = _shown(hass, location)[1]
    return {
        "overview": sent.level,
        "locate": sent.locate,
        "ambient": list(sent.ambient),
        "revision": sent.revision,
    }


def _options(coordinator: Any) -> LightingOptions:
    options = getattr(coordinator, "lighting_options", None)
    return options if isinstance(options, LightingOptions) else LightingOptions()


@dataclass(frozen=True)
class Picture:
    """What a rack is asked to show, or was allowed to be sent."""

    grid: str | None
    locator: Locator | None
    revision: int
    highlight: bool = False


def _locator_key(found: Locator | None) -> tuple[object, ...] | None:
    return None if found is None else (found.bin, found.colour, found.until, found.revision)


def rack_budget_a(coordinator: Any) -> float:
    """The budget the racks are kept in: the one configured, but never below
    what they can draw at 1 % (power.least_budget_a), which the options
    refuse; a rack line made bigger since can still get there."""
    options = _options(coordinator)
    racks = list(getattr(coordinator, "racks", ()))
    if not racks:
        return options.budget_a
    return max(options.budget_a, least_budget_a(racks, options.ambient_rgb))


def _loads(hass: HomeAssistant, coordinator: Any) -> tuple[dict[str, RackLoad], dict[str, Picture]]:
    data = getattr(coordinator, "data", None)
    states = {} if data is None else data.get("racks") or {}
    now = dt_util.utcnow()
    idle_off = getattr(coordinator, "racks_idle_off", 0)
    loads = {}
    requests = {}
    for rack in getattr(coordinator, "racks", ()):
        state = states.get(rack.location)
        grid = None
        if state is not None:
            grid = picture(
                hass,
                rack.location,
                styled_overview(hass, rack, state["grid"]),
                rack.cells,
                idle_off,
            )
        current = locator(hass, rack.location, now)
        cell = None if current is None else parse_bin(current.bin)
        settings = lighting(hass, rack.location)
        key = location_key(rack.location)
        loads[key] = RackLoad(
            rack,
            grid,
            settings.brightness,
            cell,
            settings.locator_brightness,
            fixed=_sent(hass, rack.location).level if manual(hass, rack.location) else None,
        )
        requests[key] = Picture(
            grid,
            current if cell is not None else None,
            revision(hass, rack.location),
            rack_showing(hass, rack.location, idle_off) == "highlight",
        )
    return loads, requests


def admitted(hass: HomeAssistant, location: str) -> Picture | None:
    """What the rack's boards were last allowed to be sent: the picture a
    sync repaints and a board that reconnects gets back. None before the
    budget follows the racks."""
    if rack_driver(hass, location) == "events":
        return _shown(hass, location)[0]
    return _power(hass).admitted.get(location_key(location))


def _shown(hass: HomeAssistant, location: str) -> tuple[Picture, _Sent]:
    """What the controller last sent a rack of older boards. Before its first
    send: dark at 1 %, so an older paint blueprint repainting the grid
    sensor's attributes can only take the rack down (docs 8.6)."""
    state = _power(hass)
    key = location_key(location)
    found = state.shown.get(key)
    if found is not None:
        return found
    rack = _rack(state, key)
    cells = rack.cells if rack is not None else 0
    return Picture("." * cells, None, 0), _Sent(level=1, locate=1)


def legacy_send_number(hass: HomeAssistant, location: str) -> int | None:
    """The newest send to a rack of older boards (None: none, or not such a
    rack): the grid sensor's ``send``, checked by the paint blueprint before
    each call of a send (docs 8.6)."""
    if rack_driver(hass, location) != "events":
        return None
    return _power(hass).send.get(location_key(location))


def _rack(state: _Power, key: str) -> Any:
    for rack in getattr(state.coordinator, "racks", ()):
        if location_key(rack.location) == key:
            return rack
    return None


def _legacy_shown(hass: HomeAssistant, location: str, op: int, actions: list[Legacy]) -> None:
    """The controller's send to a rack of older boards: the grid sensor shows
    it from now on (an older blueprint may repaint it; never anything else)."""
    state = _power(hass)
    key = location_key(location)
    picture, levels = _shown(hass, location)
    levels = replace(levels)
    for action in actions:
        if action.action == "replace_rack_levels":
            picture = Picture(action.grid, None, picture.revision + 1)
        elif action.action == "light_bin":
            until = None
            if action.seconds > 0:
                until = dt_util.utcnow() + timedelta(seconds=action.seconds)
            found = Locator(action.bin, until, action.colour, op)
            picture = replace(picture, locator=found, revision=picture.revision + 1)
        if action.levels is not None and action.action in ("replace_rack_levels", "set_levels"):
            new = (action.levels.level, action.levels.locate, action.levels.ambient)
            if new != levels.levels:
                levels.level, levels.locate, levels.ambient = new
                levels.revision += 1
    state.shown[key] = (picture, levels)
    state.send[key] = op
    async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)


def rebalance(hass: HomeAssistant, *, settled: bool = False) -> None:
    """Work the effective levels out again from everything asked for now, and
    send each rack what it is asked for as soon as the budget has room.

    ``settled``: the racks just settled (two seconds after the last change).
    """
    state = _power(hass)
    coordinator = state.coordinator
    if coordinator is None or state.busy:
        return
    state.busy = True
    try:
        _rebalance(hass, state, coordinator, settled=settled)
    finally:
        state.busy = False


def _prune(state: _Power, coordinator: Any) -> None:
    """Forget racks that are gone, and what was kept for another shape of rack.

    Kept across an ordinary reload: the boards did not reload with it.
    """
    racks = {location_key(rack.location): rack for rack in getattr(coordinator, "racks", ())}
    tables = (
        state.racks,
        state.displays,
        state.admitted,
        state.loads,
        state.shown,
        state.send,
        state.deadlines,
    )
    for table in tables:
        for key in [key for key in table if key not in racks]:
            del table[key]
    for key in [key for key, d in state.displays.items() if d.last.rack != racks[key]]:
        del state.displays[key]
        state.admitted.pop(key, None)


def _differs(sent: Picture, asked: Picture) -> bool:
    return (
        sent.grid != asked.grid
        or _locator_key(sent.locator) != _locator_key(asked.locator)
        or asked.revision > sent.revision
    )


def _driving_link(hass: HomeAssistant) -> Any:
    """The board link, when it drives the racks (docs 8.6); else None.

    It drives when it names a driver for any configured rack - not only the
    first one listed, so the LED racks option's order never decides who
    sends (Gustav's review of PR 60). A rack whose boards are not installed
    is left out by _rebalance either way."""
    from .board_link import board_link

    link = board_link(hass)
    coordinator = _power(hass).coordinator
    racks = list(getattr(coordinator, "racks", ()))
    if link is None or all(link.driver(rack.location) is None for rack in racks):
        return None
    return link


def _not_installed(hass: HomeAssistant, location: str) -> bool:
    return rack_driver(hass, location) == "not_installed"


def rack_driver(hass: HomeAssistant, location: str) -> str:
    """Who sends to the rack: ``boards`` (the integration calls its 0.0.48
    boards), ``events`` (the power controller sends a legacy rack's actions as
    events to the paint blueprint) or ``blueprint`` (as in 0.0.47)."""
    from .board_link import board_link

    link = board_link(hass)
    found = None if link is None else link.driver(location)
    if found is None and not installed(hass, location):
        # No rack board known at all (the 0.0.47 path): the switch still
        # leaves the rack out (0.0.49).
        return "not_installed"
    return found or "blueprint"


def _drive(
    hass: HomeAssistant,
    state: _Power,
    coordinator: Any,
    link: Any,
    loads: dict[str, RackLoad],
    requests: dict[str, Picture],
    now: datetime,
) -> None:
    """Hand every rack to the power controller: what it is asked for, at
    the effective levels. The controller admits and sends; nothing here
    fires a rack event."""
    ambient = _options(coordinator).ambient_rgb
    budget_a = rack_budget_a(coordinator)
    manual_keys = {key for key, load in loads.items() if load.fixed is not None}
    held_a = link.reserved_for([loads[key].rack.location for key in sorted(manual_keys)])
    room = budget_a - link.ctrl.external_a - held_a
    automatic = {key: load for key, load in loads.items() if key not in manual_keys}
    target_level = effective_levels(automatic, ambient, room) if automatic else {}
    clock = link.clock()
    changed = False
    for key, load in loads.items():
        asked = requests[key]
        sent = state.racks.setdefault(key, _Sent())
        if key not in manual_keys:
            wanted = (target_level[key], load.locator_level, ambient)
            if wanted != sent.levels:
                sent.level, sent.locate, sent.ambient = wanted
                sent.revision += 1
                changed = True
        if asked.grid is None:
            continue
        found = asked.locator
        wanted_locator = None
        if found is not None:
            until = None
            if found.until is not None:
                # Converted once per locator: the two clocks are read a
                # moment apart on every rebalance, and a deadline that moved
                # by that moment would be a new request to the controller.
                kept = state.deadlines.get(key)
                if kept is not None and kept[:2] == (found.revision, found.until):
                    until = kept[2]
                else:
                    until = clock + (found.until - now).total_seconds()
                    state.deadlines[key] = (found.revision, found.until, until)
            wanted_locator = WantLocator(found.bin, found.colour, until, found.revision)
        if state.admitted.get(key) != asked:
            state.admitted[key] = asked
            changed = True
        link.legacy_sink = lambda *sent: _legacy_shown(hass, *sent)
        link.want(
            load.rack.location,
            Want(asked.grid, wanted_locator, BoardLevels(*sent.levels), manual=key in manual_keys),
        )
    if changed:
        async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)
    link.send_due()
    _schedule_expiry(hass, state, requests, now)


def _rebalance(hass: HomeAssistant, state: _Power, coordinator: Any, *, settled: bool) -> None:
    options = _options(coordinator)
    ambient = options.ambient_rgb
    _prune(state, coordinator)
    loads, requests = _loads(hass, coordinator)
    # A rack whose boards are not installed (0.0.49) is sent nothing and
    # takes no share of the budget, whoever sends to the others.
    for key in [k for k, load in loads.items() if _not_installed(hass, load.rack.location)]:
        del loads[key]
        del requests[key]
        state.displays.pop(key, None)
        state.admitted.pop(key, None)
    state.loads = loads
    now = dt_util.utcnow()
    link = _driving_link(hass)
    if link is not None:
        _drive(hass, state, coordinator, link, loads, requests, now)
        return
    budget_a = rack_budget_a(coordinator)
    # A rack under Manual control keeps everything its boards may show
    # reserved, at the levels they have; the others share what is left.
    held = {key for key, load in loads.items() if load.fixed is not None and key in state.displays}
    reserved_a = sum(sum(state.displays[key].rows()) for key in held) / 1000
    target_level = effective_levels(
        {key: load for key, load in loads.items() if key not in held},
        ambient,
        budget_a - reserved_a,
    )
    sent = {key: state.racks.setdefault(key, _Sent()) for key in loads}
    target: dict[str, Levels] = {}
    for key, load in loads.items():
        # Under Manual control nothing is sent; the rack keeps what it has.
        target[key] = (
            sent[key].levels
            if load.fixed is not None
            else (target_level[key], load.locator_level, ambient)
        )
    needs: list[str] = []
    # A hold ran out: the board changed by itself, so the racks settle again.
    ran_out = False
    pictures: dict[str, RackLoad] = {}
    for key, load in loads.items():
        asked = requests[key]
        display = state.displays.get(key)
        if display is None or key not in state.admitted:
            # First sight of the rack: it shows what it is asked for, at the
            # levels last sent (the boards' own 100 % after a start).
            state.displays[key] = Display(load, sent[key].levels)
            state.admitted[key] = asked
            continue
        given = state.admitted[key]
        if (
            given.locator is not None
            and asked.locator is None
            and locator_ran_out(hass, load.rack.location, now)
            and given.locator == _last_locator(hass, load.rack.location)
        ):
            # The hold ran out: the board brought the picture back itself.
            given = replace(given, locator=None)
            state.admitted[key] = given
            display.send_picture(replace(display.last, locator=None))
            ran_out = True
        if load.fixed is not None:
            if asked.revision > given.revision:
                # Manual control went on: the boards are told at once (its
                # event carries this revision), which also drops anything
                # sent or waiting from before. What they may show stays
                # reserved: hand-set rows are not the integration's to know.
                state.admitted[key] = replace(given, locator=None, revision=asked.revision)
                display.held = True
                state.released.discard(key)
            continue
        if asked.grid is None or not _differs(given, asked):
            continue
        needs.append(key)
        if picture_of(display.last) != picture_of(load):
            pictures[key] = load
    step, allowed = step_levels(state.displays, loads, target, pictures, budget_a)
    if settled and set(pictures) - allowed and all(step[key] == sent[key].levels for key in loads):
        step, allowed = step_levels(state.displays, loads, target, pictures, budget_a, lowest=True)
    progress = ran_out
    for key in loads:
        record = sent[key]
        if step[key] != record.levels:
            record.level, record.locate, record.ambient = step[key]
            record.revision += 1
            state.displays[key].send_levels(step[key])
            progress = True
    waiting = False
    events: list[tuple[str, dict[str, Any]]] = []
    for key in needs:
        if key in pictures and key not in allowed:
            waiting = True
            continue
        events.append(_event(loads[key].rack.location, state.admitted[key], requests[key], now))
        state.displays[key].send_picture(loads[key])
        state.admitted[key] = requests[key]
        progress = True
    if waiting and settled and not progress:
        # Settled, and still no room even at the lowest levels: what the
        # boards may show now (several pictures, after Manual control
        # dropped one on its way) and the new picture cannot share the
        # budget during the change. Go through dark, which only lowers the
        # draw and always goes; from dark the new picture only adds. Also for
        # a rack already sent dark whose boards may still show several
        # things since Manual control: a dark picture, with its levels,
        # leaves them one thing to show.
        for key in needs:
            load = loads[key]
            dark = "." * load.rack.cells
            if key not in pictures or key in allowed:
                continue
            if state.admitted[key].grid == dark and not state.displays[key].held:
                continue
            blank = Picture(dark, None, requests[key].revision)
            events.append(_event(load.rack.location, state.admitted[key], blank, now))
            state.displays[key].send_picture(replace(load, grid=dark, locator=None))
            state.admitted[key] = blank
            progress = True
    for key in needs:
        if state.displays[key].held and key not in state.released:
            # Back to Automatic, but the picture that ends Manual control on
            # the boards waits for room: end it now. The boards show again
            # what they hold, which is what stays reserved.
            state.released.add(key)
            events.append(
                (
                    EVENT_RACK_MANUAL,
                    {
                        "location": loads[key].rack.location,
                        "manual": False,
                        "revision": state.admitted[key].revision,
                    },
                )
            )
            progress = True
    if progress:
        # The grid sensors first: an event's run checks their revision.
        async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)
    for event_type, data in events:
        hass.bus.async_fire(event_type, data)
    state.hold = waiting
    unsettled = (
        step != target or waiting or any(display.unsettled for display in state.displays.values())
    )
    # Just settled and nothing could move: the budget has no room for what
    # is asked (it is below what the racks draw). Wait for the next change
    # rather than retrying every two seconds.
    _schedule_settle(hass, state, unsettled=unsettled and (progress or not settled))
    _schedule_expiry(hass, state, requests, now)
    _publish(hass, state)


def _schedule_expiry(
    hass: HomeAssistant, state: _Power, requests: dict[str, Picture], now: datetime
) -> None:
    """Work the levels out again when the next locator's hold runs out.

    Nothing else may happen then, and a locator can hold the other racks
    down: they get their brightness back without waiting for another change.
    Replaced on every rebalance, so a new or ended locator moves it.
    """
    if state.cancel_expiry is not None:
        state.cancel_expiry()
        state.cancel_expiry = None
    ends = [
        asked.locator.until
        for asked in requests.values()
        if asked.locator is not None
        and asked.locator.until is not None
        and asked.locator.until > now
    ]
    if not ends:
        return

    @callback
    def ran_out(_now: object) -> None:
        state.cancel_expiry = None
        rebalance(hass)

    state.cancel_expiry = async_call_later(hass, (min(ends) - now).total_seconds(), ran_out)


def _last_locator(hass: HomeAssistant, location: str) -> Locator | None:
    """The rack's last locator, whether or not its hold has run out."""
    return last_locator(hass, location)


def _event(
    location: str, given: Picture, asked: Picture, now: datetime
) -> tuple[str, dict[str, Any]]:
    """The event that takes a rack from what it was sent to what it is asked.

    A locator it was not sent goes as a locate, with the picture under it
    and the time its hold has left; anything else as a paint, which keeps a
    locator it was sent and is still asked for (a new style under it).
    """
    found = asked.locator
    if found is not None and _locator_key(given.locator) != _locator_key(found):
        seconds = 0
        if found.until is not None:
            seconds = max(1, math.ceil((found.until - now).total_seconds()))
        data: dict[str, Any] = {
            "location": location,
            "bin": found.bin,
            "seconds": seconds,
            "revision": asked.revision,
            "colour": list(found.colour),
        }
        if asked.grid is not None:
            data["picture"] = asked.grid
        return EVENT_RACK_LOCATE, data
    return EVENT_RACK_PAINT, {
        "location": location,
        "grid": asked.grid,
        "highlight": asked.highlight,
        "revision": asked.revision,
        "keep_locator": found is not None,
    }


def send_event(hass: HomeAssistant, location: str, event_type: str, data: dict[str, Any]) -> None:
    """Paint a rack: fired here only when the budget does not follow the racks.

    When it does, the request is already on its way, or waiting for room: the
    budget sends every rack what it is asked for itself (rebalance).
    """
    state = _power(hass)
    if rack_driver(hass, location) != "blueprint":
        return  # the power controller sends it (rebalance hands it over)
    if state.coordinator is None or location_key(location) not in state.displays:
        hass.bus.async_fire(event_type, data)


def _schedule_settle(hass: HomeAssistant, state: _Power, *, unsettled: bool) -> None:
    """Two seconds after the last change, the boards show what they got last.

    A newer change starts the two seconds again.
    """
    if state.cancel_step is not None:
        state.cancel_step()
        state.cancel_step = None
    if not unsettled:
        return

    @callback
    def second_step(_now: object) -> None:
        state.cancel_step = None
        for display in state.displays.values():
            display.settled()
        rebalance(hass, settled=True)

    state.cancel_step = async_call_later(hass, SETTLE_SECONDS, second_step)


def _amps(state: _Power) -> float:
    return round(sum(sum(d.rows()) for d in state.displays.values()) / 1000, 2)


def _publish(hass: HomeAssistant, state: _Power) -> None:
    """Tell the sensors when the estimate moved, a reservation ending included."""
    amps = _amps(state)
    if amps != state.published:
        state.published = amps
        async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)


def estimate(hass: HomeAssistant) -> dict[str, Any]:
    """The racks' estimated draw now, and how far it can be trusted."""
    state = _power(hass)
    coordinator = state.coordinator
    racks = [] if coordinator is None else list(coordinator.racks)
    manual_racks = [rack.location for rack in racks if manual(hass, rack.location)]
    limited = [
        rack.location
        for rack in racks
        if not manual(hass, rack.location)
        and levels(hass, rack.location) < lighting(hass, rack.location).brightness
    ]
    amps, uncertain, unseen = _amps(state), [], 0.0
    link = _driving_link(hass)
    if link is not None:
        # The controller decides what is admitted: its reservation is the
        # estimate (Gustav's re-review of 62c7916, P2), boards and rows it
        # cannot see included.
        reserved, uncertain, unseen = link.estimate()
        amps = round(reserved, 2)
    return {
        # Everything the boards may show until they settle, reserved.
        "amps": amps,
        "budget": rack_budget_a(coordinator),
        "budget_configured": _options(coordinator).budget_a,
        # Rows set by hand under Manual control are not the integration's
        # to know: their rack is counted as it was before. Nor is what a
        # board shows that has not confirmed it (or cannot).
        "complete": not manual_racks and not uncertain,
        "manual_racks": manual_racks,
        "limited_racks": limited,
        "uncertain_racks": uncertain,
        "unseen_a": round(unseen, 2),
    }


def _drivers(hass: HomeAssistant, coordinator: Any) -> dict[str, str]:
    return {r.location: rack_driver(hass, r.location) for r in getattr(coordinator, "racks", ())}


def _ownership(hass: HomeAssistant) -> None:
    """The board link reconfigured (ownership, topology, external
    reservation): work the racks out again at once, and have the grid sensors
    republish when who sends to a rack changed."""
    state = _power(hass)
    if state.coordinator is None:
        return
    rebalance(hass)
    drivers = _drivers(hass, state.coordinator)
    if drivers != state.drivers:
        state.drivers = drivers
        async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)


def async_setup_rack_power(hass: HomeAssistant, coordinator: Any) -> Callable[[], None]:
    """Follow every change to the racks for this coordinator; returns the undo."""
    state = _power(hass)
    state.coordinator = coordinator
    _prune(state, coordinator)
    set_change_hook(hass, rebalance)
    remove_listener: Callable[[], None] | None = None
    add_listener = getattr(coordinator, "async_add_listener", None)
    if callable(add_listener):
        remove_listener = add_listener(lambda: rebalance(hass))

    @callback
    def _on_board_link() -> None:
        # On the event loop (a plain function would be an executor job:
        # Gustav's re-review of 7d0895e, P1).
        _ownership(hass)

    remove_link = async_dispatcher_connect(hass, SIGNAL_BOARD_LINK, _on_board_link)
    state.drivers = _drivers(hass, coordinator)
    rebalance(hass)

    def undo() -> None:
        remove_link()
        if remove_listener is not None:
            remove_listener()
        for cancel in (state.cancel_step, state.cancel_expiry):
            if cancel is not None:
                cancel()
        state.cancel_step = state.cancel_expiry = None
        if state.coordinator is coordinator:
            state.coordinator = None
            set_change_hook(hass, None)

    return undo
