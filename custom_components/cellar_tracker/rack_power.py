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

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .lighting import LightingOptions
from .power import Display, Levels, RackLoad, effective_levels, picture_of, step_levels
from .rack_lights import (
    SIGNAL_RACK_LIGHTS,
    lighting,
    locator,
    locator_ran_out,
    manual,
    picture,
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
    # Events held back until the racks have dimmed enough, the newest per
    # rack, with what the rack was asked for when it was sent.
    waiting: dict[str, tuple[str, dict[str, Any], RackLoad | None]] = field(default_factory=dict)
    hold: bool = False
    cancel_step: Callable[[], None] | None = None
    busy: bool = False
    # The estimate the sensors were last told about.
    published: float | None = None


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
    return {
        "overview": sent.level,
        "locate": sent.locate,
        "ambient": list(sent.ambient),
        "revision": sent.revision,
    }


def _options(coordinator: Any) -> LightingOptions:
    options = getattr(coordinator, "lighting_options", None)
    return options if isinstance(options, LightingOptions) else LightingOptions()


def _loads(hass: HomeAssistant, coordinator: Any) -> dict[str, RackLoad]:
    data = getattr(coordinator, "data", None)
    states = {} if data is None else data.get("racks") or {}
    now = dt_util.utcnow()
    loads = {}
    for rack in getattr(coordinator, "racks", ()):
        state = states.get(rack.location)
        grid = None
        if state is not None:
            grid = picture(
                hass,
                rack.location,
                styled_overview(hass, rack, state["grid"]),
                rack.cells,
                coordinator.racks_idle_off,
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
    return loads


def rebalance(hass: HomeAssistant, *, background: bool = False, settled: bool = False) -> None:
    """Work the effective levels out again from everything asked for now.

    ``background``: a change the boards get without an event (a sync's new
    grid, which the rack's automation paints by itself), so it is on its way
    already and only the levels can be adjusted for it.
    """
    state = _power(hass)
    coordinator = state.coordinator
    if coordinator is None or state.busy:
        return
    state.busy = True
    try:
        _rebalance(hass, state, coordinator, background=background, settled=settled)
    finally:
        state.busy = False


def _prune(state: _Power, coordinator: Any) -> None:
    """Forget racks that are gone, and what was kept for another shape of rack.

    Kept across an ordinary reload: the boards did not reload with it.
    """
    racks = {location_key(rack.location): rack for rack in getattr(coordinator, "racks", ())}
    for table in (state.racks, state.displays, state.waiting, state.loads):
        for key in [key for key in table if key not in racks]:
            del table[key]
    for key in [key for key, d in state.displays.items() if d.last.rack != racks[key]]:
        del state.displays[key]


def _ends_by_itself(hass: HomeAssistant, old: RackLoad, new: RackLoad) -> bool:
    """A locator's hold running out: the board brings the picture back itself.

    Not one a request ended: that one stays until the request's paint lands.
    """
    return (
        old.locator is not None
        and new.locator is None
        and old.grid == new.grid
        and locator_ran_out(hass, new.rack.location, dt_util.utcnow())
    )


def _rebalance(
    hass: HomeAssistant, state: _Power, coordinator: Any, *, background: bool, settled: bool
) -> None:
    options = _options(coordinator)
    ambient = options.ambient_rgb
    _prune(state, coordinator)
    loads = _loads(hass, coordinator)
    state.loads = loads
    target_level = effective_levels(loads, ambient, options.budget_a)
    sent = {key: state.racks.setdefault(key, _Sent()) for key in loads}
    target: dict[str, Levels] = {}
    for key, load in loads.items():
        # Under Manual control nothing is sent; the rack keeps what it has.
        target[key] = (
            sent[key].levels
            if load.fixed is not None
            else (target_level[key], load.locator_level, ambient)
        )
    pictures: dict[str, RackLoad] = {}
    for key, load in loads.items():
        display = state.displays.get(key)
        if display is None:
            # First sight of the rack: it shows what it is asked for, at the
            # levels last sent (the boards' own 100 % after a start).
            state.displays[key] = Display(load, sent[key].levels)
        elif picture_of(display.last) != picture_of(load):
            if (
                background
                or load.fixed is not None
                or _ends_by_itself(hass, display.last, load)
                or (settled and key not in state.waiting)
            ):
                display.send_picture(load)
            else:
                pictures[key] = load
    result = step_levels(state.displays, loads, target, pictures, options.budget_a)
    if result is None:
        # Already over, every mix included (a board left at its own 100 %):
        # dim everything that can be, and send no picture until it settles.
        step = {
            key: target[key] if load.fixed is not None else (1, 1, ambient)
            for key, load in loads.items()
        }
        state.hold = True
    else:
        step, with_pictures = result
        state.hold = bool(pictures) and not with_pictures
    changed = False
    for key in loads:
        record = sent[key]
        if step[key] != record.levels:
            record.level, record.locate, record.ambient = step[key]
            record.revision += 1
            state.displays[key].send_levels(step[key])
            changed = True
    if changed:
        async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)
    if not state.hold:
        for key, (event_type, data, queued) in list(state.waiting.items()):
            del state.waiting[key]
            # One a newer request made stale is dropped here, as the rack's
            # automation would drop it; so is one for a picture the rack is
            # no longer asked for (a style changed back, a hold run out).
            current = state.loads.get(key)
            if (
                data.get("revision") == revision(hass, data.get("location", ""))
                and queued is not None
                and current is not None
                and picture_of(queued) == picture_of(current)
            ):
                _fire(hass, state, key, event_type, data)
    _schedule_settle(hass, state, unsettled=step != target)
    _publish(hass, state)


def _fire(
    hass: HomeAssistant, state: _Power, key: str, event_type: str, data: dict[str, Any]
) -> None:
    load = state.loads.get(key)
    display = state.displays.get(key)
    if load is not None and display is not None:
        display.send_picture(load)
    hass.bus.async_fire(event_type, data)


def send_event(hass: HomeAssistant, location: str, event_type: str, data: dict[str, Any]) -> None:
    """Fire an event that paints a rack, once the racks have room for it.

    Held back (the newest per rack) while the other racks still have to dim
    for it; the rack's automation drops one a newer request made stale.
    """
    state = _power(hass)
    key = location_key(location)
    if state.coordinator is None or key not in state.displays:
        hass.bus.async_fire(event_type, data)
        return
    if state.hold:
        state.waiting[key] = (event_type, data, state.loads.get(key))
        _schedule_settle(hass, state, unsettled=True)
        return
    _fire(hass, state, key, event_type, data)
    _schedule_settle(hass, state, unsettled=False)
    _publish(hass, state)


def _schedule_settle(hass: HomeAssistant, state: _Power, *, unsettled: bool) -> None:
    """Two seconds after the last change, the boards show what they got last.

    A newer change starts the two seconds again.
    """
    unsettled = (
        unsettled
        or state.hold
        or bool(state.waiting)
        or any(display.unsettled for display in state.displays.values())
    )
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
    return {
        # Everything the boards may show until they settle, reserved.
        "amps": _amps(state),
        "budget": _options(coordinator).budget_a,
        # Rows set by hand under Manual control are not the integration's
        # to know: their rack is counted as it was before.
        "complete": not manual_racks,
        "manual_racks": manual_racks,
        "limited_racks": limited,
    }


def async_setup_rack_power(hass: HomeAssistant, coordinator: Any) -> Callable[[], None]:
    """Follow every change to the racks for this coordinator; returns the undo."""
    state = _power(hass)
    state.coordinator = coordinator
    _prune(state, coordinator)
    set_change_hook(hass, rebalance)
    remove_listener: Callable[[], None] | None = None
    add_listener = getattr(coordinator, "async_add_listener", None)
    if callable(add_listener):
        remove_listener = add_listener(lambda: rebalance(hass, background=True))
    rebalance(hass)

    def undo() -> None:
        if remove_listener is not None:
            remove_listener()
        if state.cancel_step is not None:
            state.cancel_step()
            state.cancel_step = None
        if state.coordinator is coordinator:
            state.coordinator = None
            set_change_hook(hass, None)

    return undo
