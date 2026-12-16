"""What a rack's lights are doing, in one place for the sensor and the page.

The "<rack> lighting" sensor and the dashboard's lighting endpoint both answer
from here, so the two cannot disagree. It is what the integration asked the
rack to show, not a reading from the boards.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .analytics import consume_year
from .lighting import LightingOptions, preset_of
from .rack_lights import lighting, locator, manual, picture, rack_showing, styled_overview
from .racks import EMPTY, STATES, Rack, bottles_in_bin, parse_bin

# What the sensor's state can be, in the order a dashboard lists them.
LIGHTING_STATES = ["off", "overview", "highlight", "locate", "manual"]

# A bin holds a few bottles; this only guards against a bad export.
MAX_LOCATED_LISTED = 10


def lighting_state(hass: HomeAssistant, rack: Rack, idle_off: int, now: datetime) -> str:
    """Manual control, then a lit locator, then what every rack was asked for."""
    if manual(hass, rack.location):
        return "manual"
    if locator(hass, rack.location, now) is not None:
        return "locate"
    return rack_showing(hass, rack.location, idle_off)


def lighting_status(
    hass: HomeAssistant,
    rack: Rack,
    overview: str | None,
    bottles: Sequence[Mapping[str, Any]] | None,
    idle_off: int,
    now: datetime | None = None,
    *,
    options: LightingOptions | None = None,
) -> dict[str, Any]:
    """The rack's state with what explains it.

    ``lit_bins`` counts the bins the rack is asked to light: the located one
    alone during a locate, None under Manual control (rows set by hand are not
    the integration's to count) and before the first sync. ``bin``, ``until``
    and ``bottles`` describe a locate; ``until`` is None for a locate held
    until something else changes the rack. ``seconds_left`` is ``until`` as
    seconds from ``now``, rounded up.

    ``preset``, ``style``, ``brightness``, ``locator_brightness`` and
    ``ambient_rgb`` are the rack's requested lighting, kept under Manual
    control too and applied when it goes back to Automatic.
    ``effective_brightness`` is what the boards are sent within the power
    budget, ``power_limited`` whether that is less than asked.
    """
    now = dt_util.utcnow() if now is None else now
    options = LightingOptions() if options is None else options
    state = lighting_state(hass, rack, idle_off, now)
    settings = lighting(hass, rack.location)
    # Imported here: the budget reads the rack state this module reads.
    from .rack_power import levels as effective
    from .rack_power import levels_revision

    status: dict[str, Any] = {
        "location": rack.location,
        "state": state,
        "preset": preset_of(settings, options.levels),
        "style": settings.style,
        "brightness": settings.brightness,
        "effective_brightness": effective(hass, rack.location),
        "power_limited": state != "manual"
        and effective(hass, rack.location) < settings.brightness,
        "levels_revision": levels_revision(hass, rack.location),
        "locator_brightness": settings.locator_brightness,
        "ambient_rgb": list(options.ambient_rgb),
        "lit_bins": None,
        "bin": None,
        "until": None,
        "seconds_left": None,
        "bottles": [],
    }
    if state == "manual":
        return status
    current = locator(hass, rack.location, now)
    if current is not None:
        cell = parse_bin(current.bin)
        found = [] if bottles is None or cell is None else bottles_in_bin(list(bottles), rack, cell)
        status.update(
            lit_bins=1,
            bin=current.bin,
            bottles=[
                {"wine": bottle.get("Wine"), "vintage": consume_year(bottle.get("Vintage"))}
                for bottle in found[:MAX_LOCATED_LISTED]
            ],
        )
        if current.until is not None:
            status["until"] = current.until.isoformat()
            status["seconds_left"] = max(0, math.ceil((current.until - now).total_seconds()))
        return status
    if overview is not None:
        grid = picture(
            hass, rack.location, styled_overview(hass, rack, overview), rack.cells, idle_off
        )
        status["lit_bins"] = sum(1 for cell in grid if cell != STATES[EMPTY])
    return status
