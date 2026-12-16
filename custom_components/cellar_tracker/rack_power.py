"""The racks' effective brightness: what they are asked for, within the budget.

Each rack has a requested brightness (its preset or slider) and an effective
one, the level the boards are sent: the requested level times one common
factor that keeps every rack together within the power budget (power.py).
Racks under Manual control keep the level they had and count against the
budget as they were.

The effective levels go to the boards through the grid sensor's ``levels``
attribute, with their own ``revision``: a new level never makes a picture or a
locator out of date, and a picture never makes levels out of date.

When the way from what the racks show now to the new levels could pass the
budget, row by row, the levels go in two steps: first only down, and two
seconds later the rest, worked out again from whatever is asked for then.
New levels can reach a board before its new picture does, so a step is
costed on the new picture and every one sent since the racks last settled:
turning a bright rack off keeps its levels until the dark picture has had its
two seconds, and a request in between starts those two seconds again rather
than releasing the bright picture early. A
newer change replaces a second step still waiting. Two seconds is a
schedule, not an acknowledgement: the integration cannot see whether a
board took the first step (a board that is offline did not), so this is
best effort until the boards report back (planned for 0.0.48). The
boards' own per-strand current limit and the fuses stay the protection.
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
from .power import (
    RackLoad,
    Rows,
    effective_levels,
    held_rows,
    load_rows,
    reserve,
    shown_alike,
    transition_levels,
)
from .rack_lights import (
    SIGNAL_RACK_LIGHTS,
    lighting,
    locator,
    manual,
    picture,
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
    rows: Rows | None = None


@dataclass
class _Power:
    coordinator: Any = None
    racks: dict[str, _Sent] = field(default_factory=dict)
    # By rack, every picture and locator sent since the racks last settled:
    # any of them may still be on a board when new levels reach it first.
    retained: dict[str, list[RackLoad]] = field(default_factory=dict)
    cancel_step: Callable[[], None] | None = None
    busy: bool = False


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


def rebalance(hass: HomeAssistant) -> None:
    """Work the effective levels out again from everything asked for now."""
    state = _power(hass)
    coordinator = state.coordinator
    if coordinator is None or state.busy:
        return
    state.busy = True
    try:
        _rebalance(hass, state, coordinator)
    finally:
        state.busy = False


def _prune(state: _Power, coordinator: Any) -> None:
    """Forget racks that are gone, and estimates made for another shape of rack.

    Kept across an ordinary reload: the boards did not reload with it.
    """
    racks = {location_key(rack.location): rack for rack in getattr(coordinator, "racks", ())}
    for key in [key for key in state.racks if key not in racks]:
        del state.racks[key]
    for key in [key for key in state.retained if key not in racks]:
        del state.retained[key]
    for key, sent in state.racks.items():
        if sent.rows is not None and len(sent.rows) != racks[key].rows:
            sent.rows = None
    for key, kept in state.retained.items():
        kept[:] = [load for load in kept if load.rack == racks[key]]


def _retain(state: _Power, loads: dict[str, RackLoad]) -> bool:
    """Add what is asked for now to what the boards may show; True while unsettled."""
    unsettled = False
    for key, load in loads.items():
        kept = state.retained.setdefault(key, [])
        kept[:] = [old for old in kept if shown_alike(old) != shown_alike(load)] + [load]
        unsettled = unsettled or len(kept) > 1
    return unsettled


def _settled(state: _Power) -> None:
    """The settling time passed: the boards show what was asked for last.

    Each rack's reserved rows are worked out again from that alone.
    """
    for kept in state.retained.values():
        del kept[:-1]
    for sent in state.racks.values():
        sent.rows = None


def _rebalance(hass: HomeAssistant, state: _Power, coordinator: Any) -> None:
    options = _options(coordinator)
    ambient = options.ambient_rgb
    _prune(state, coordinator)
    loads = _loads(hass, coordinator)
    target = effective_levels(loads, ambient, options.budget_a)
    sent = {key: state.racks.setdefault(key, _Sent()) for key in loads}
    shown = {
        key: s.rows if s.rows is not None else load_rows(loads[key], s.level, s.ambient)
        for key, s in sent.items()
    }
    step = transition_levels(
        loads,
        target,
        {key: s.level for key, s in sent.items()},
        shown,
        ambient,
        options.budget_a,
        retained=state.retained,
    )
    held = held_rows(loads, state.retained, step, ambient)
    unsettled = _retain(state, loads)
    changed = False
    for key, load in loads.items():
        record = sent[key]
        payload = (step[key], load.locator_level, ambient)
        if load.fixed is not None:
            # Under Manual control nothing is sent; the rack keeps what it has.
            payload = (record.level, record.locate, record.ambient)
        if payload != (record.level, record.locate, record.ambient):
            record.level, record.locate, record.ambient = payload
            record.revision += 1
            changed = True
        now_rows = held[key] if load.fixed is None else load_rows(load, record.level, ambient)
        # Until the racks settle, a board may still show any level and
        # picture it was sent since they last did: row by row, the most of
        # them all stays reserved, so a level step taken in between is
        # costed against all of them (Gustav's re-review of 78140eb).
        record.rows = now_rows if record.rows is None else reserve(record.rows, now_rows)
        unsettled = unsettled or record.rows != now_rows
    if state.cancel_step is not None:
        state.cancel_step()
        state.cancel_step = None
    # A newer request does not end the settling: it starts it again, with
    # every picture sent meanwhile still reserved.
    if step != target or unsettled:

        @callback
        def second_step(_now: object) -> None:
            state.cancel_step = None
            _settled(state)
            rebalance(hass)

        state.cancel_step = async_call_later(hass, SETTLE_SECONDS, second_step)
    if changed:
        async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)


def estimate(hass: HomeAssistant) -> dict[str, Any]:
    """The racks' estimated draw now, and how far it can be trusted."""
    state = _power(hass)
    coordinator = state.coordinator
    racks = [] if coordinator is None else list(coordinator.racks)
    rows = [_sent(hass, rack.location).rows for rack in racks]
    manual_racks = [rack.location for rack in racks if manual(hass, rack.location)]
    limited = [
        rack.location
        for rack in racks
        if not manual(hass, rack.location)
        and levels(hass, rack.location) < lighting(hass, rack.location).brightness
    ]
    return {
        "amps": round(sum(sum(r) for r in rows if r is not None) / 1000, 2),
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
        remove_listener = add_listener(lambda: rebalance(hass))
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
