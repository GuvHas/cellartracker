"""One rack's overview, lights off and locator, through the integration.

Gustav's review of PR #58 (f676e33): the controls script sent the overview
straight to the boards, at the levels worked out for whatever the integration
thought the rack showed - dark, after Lights off - so rack 1 got amber at
100 % (17.69 A estimated against a 14 A budget) while the integration
estimated 1.32 A. The script now asks the integration, for its own rack
only, and the integration paints through the rack's automation like any
other request: the budget always knows the picture.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from cellar_tracker import async_setup
from cellar_tracker.const import DOMAIN, EVENT_RACK_LOCATE, EVENT_RACK_PAINT
from cellar_tracker.lighting import LightingOptions
from cellar_tracker.rack_lights import locator, manual, rack_showing, set_manual
from cellar_tracker.rack_power import async_setup_rack_power, estimate, levels
from cellar_tracker.rack_settings import async_load_lighting
from cellar_tracker.rack_status import lighting_state
from conftest import FakeCoordinator, ViewHass

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)


def make():
    coordinator = FakeCoordinator(racks="Rack 1: 14x13\nRack 2: 7x7")
    coordinator.lighting_options = LightingOptions(budget_a=14.0)
    for rack in coordinator.racks:
        coordinator.data["racks"][rack.location]["grid"] = "U" * rack.cells
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    asyncio.run(async_setup(hass, {}))
    asyncio.run(async_load_lighting(hass))
    async_setup_rack_power(hass, coordinator)
    settle(hass)
    return hass, coordinator


def settle(hass):
    while pending := [t for t in hass.later if not t[2]]:
        hass.later[:] = []
        for _delay, action, _cancelled in pending:
            action(NOW)


def call(hass, service, data=None):
    asyncio.run(hass.services.async_call(DOMAIN, service, data or {}))


def paints(hass):
    return [data for kind, data in hass.bus.events if kind == EVENT_RACK_PAINT]


def test_one_racks_overview_after_lights_off_stays_within_the_budget():
    """Gustav's reproduction: lights off, settle, overview for rack 1 only."""
    hass, coordinator = make()
    call(hass, "turn_off_racks")
    settle(hass)
    assert levels(hass, "Rack 1") == 100
    hass.bus.events.clear()

    call(hass, "show_overview", {"location": "rack 1"})

    # Only rack 1 is painted, and its levels already fit when the paint fires.
    assert [(p["location"], set(p["grid"])) for p in paints(hass)] == [("Rack 1", {"U"})]
    assert levels(hass, "Rack 1") < 100
    assert estimate(hass)["amps"] <= 14.0
    assert estimate(hass)["amps"] > 10.0  # the integration knows rack 1 is lit
    assert rack_showing(hass, "Rack 1", 0) == "overview"
    assert rack_showing(hass, "Rack 2", 0) == "off"
    rack_2 = coordinator.racks[1]
    assert lighting_state(hass, rack_2, 0, NOW) == "off"


def test_one_racks_lights_off_leaves_the_other_lit():
    hass, coordinator = make()
    call(hass, "show_overview")
    shared = levels(hass, "Rack 1")
    hass.bus.events.clear()

    call(hass, "turn_off_racks", {"location": "Rack 2"})

    assert [(p["location"], p["grid"]) for p in paints(hass)] == [("Rack 2", "." * 49)]
    assert rack_showing(hass, "Rack 1", 0) == "overview"
    assert rack_showing(hass, "Rack 2", 0) == "off"
    settle(hass)
    # Rack 1 gets what rack 2 gave up.
    assert shared < levels(hass, "Rack 1") < 100
    assert estimate(hass)["amps"] <= 14.0


def test_a_request_for_every_rack_ends_one_racks_own_state():
    hass, _ = make()
    call(hass, "turn_off_racks", {"location": "Rack 2"})
    call(hass, "show_overview")
    assert rack_showing(hass, "Rack 2", 0) == "overview"
    call(hass, "show_overview", {"location": "Rack 1"})
    call(hass, "turn_off_racks")
    assert rack_showing(hass, "Rack 1", 0) == "off"


def test_an_unknown_rack_is_refused():
    from homeassistant.exceptions import ServiceValidationError

    hass, _ = make()
    for service in ("show_overview", "turn_off_racks"):
        with pytest.raises(ServiceValidationError):
            call(hass, service, {"location": "Rack 9"})


def test_one_racks_overview_takes_only_that_rack_back_from_manual():
    hass, _ = make()
    set_manual(hass, "Rack 1", True, "by hand")
    set_manual(hass, "Rack 2", True, "by hand")
    call(hass, "show_overview", {"location": "Rack 1"})
    assert not manual(hass, "Rack 1")
    assert manual(hass, "Rack 2")


def test_a_locator_can_have_its_own_colour():
    hass, _ = make()
    hass.bus.events.clear()
    call(
        hass,
        "locate_bottle",
        {"location": "Rack 2", "bin": "B3", "seconds": 30, "colour": [0, 0, 255]},
    )
    (event,) = [data for kind, data in hass.bus.events if kind == EVENT_RACK_LOCATE]
    assert event["colour"] == [0, 0, 255]
    assert locator(hass, "Rack 2", NOW) is not None


def test_a_locator_without_a_colour_uses_the_boards_own():
    hass, _ = make()
    hass.bus.events.clear()
    call(hass, "locate_bottle", {"location": "Rack 2", "bin": "B3"})
    (event,) = [data for kind, data in hass.bus.events if kind == EVENT_RACK_LOCATE]
    assert event["colour"] == [0, 0, 0]


def test_a_locator_colour_out_of_range_is_refused():
    import voluptuous as vol

    hass, _ = make()
    with pytest.raises(vol.Invalid):
        call(hass, "locate_bottle", {"location": "Rack 2", "bin": "B3", "colour": [0, 0, 256]})
