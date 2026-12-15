"""What the LED racks are showing, as far as the integration has asked.

The integration never talks to the boards, so this is what it last asked them
to show, not a reading from them. It is enough for the one question the rack
automations need answered: may a sync, a grid change or a board coming back
repaint the overview, or would that light a rack that is meant to be dark or
wipe a highlight someone is looking at?

``overview``  - every rack shows the cellar; background repaints are welcome.
``highlight`` - the dashboard asked for a filter or a search; leave it alone.
``off``       - the racks went dark after being left alone; keep them dark.

For a highlight it also keeps the grid each rack was sent. A board that
reboots in the middle of one comes back dark, and the paint automation needs
the picture to put back on it: not the overview, which would replace the
highlight on one half of a rack, and not nothing, which would leave that half
dark while the other half still shows it.

The racks start dark when they are set to turn off by themselves, and on the
overview otherwise, which is how they behaved before there was a choice.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import DOMAIN

Showing = Literal["overview", "highlight", "off"]

# Sent whenever `showing` changes, so the grid sensors can say so.
SIGNAL_RACK_LIGHTS = f"{DOMAIN}_rack_lights"

_SHOWING = f"{DOMAIN}_rack_lights_showing"
_HIGHLIGHT = f"{DOMAIN}_rack_lights_highlight"


def showing(hass: HomeAssistant, idle_off: int) -> Showing:
    """What the racks were last asked to show."""
    current: Showing | None = hass.data.get(_SHOWING)
    if current is not None:
        return current
    return "off" if idle_off else "overview"


def highlight_grid(hass: HomeAssistant, location: str) -> str | None:
    """The grid a highlight sent this rack, or None when none is showing."""
    if hass.data.get(_SHOWING) != "highlight":
        return None
    grids: Mapping[str, str] = hass.data.get(_HIGHLIGHT) or {}
    return grids.get(location)


def set_showing(
    hass: HomeAssistant, value: Showing, highlight: Mapping[str, str] | None = None
) -> None:
    """Record what the racks were asked to show.

    ``highlight`` is the grid each rack was sent, by Location; it is kept only
    while ``value`` is ``highlight``.
    """
    grids = dict(highlight or {}) if value == "highlight" else {}
    if hass.data.get(_SHOWING) != value or (hass.data.get(_HIGHLIGHT) or {}) != grids:
        hass.data[_SHOWING] = value
        hass.data[_HIGHLIGHT] = grids
        async_dispatcher_send(hass, SIGNAL_RACK_LIGHTS)
