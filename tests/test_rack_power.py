"""The shared power budget in the integration: effective levels, their
revision, the two-step transition and what is shown about it."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from cellar_tracker import async_setup
from cellar_tracker.const import DOMAIN
from cellar_tracker.lighting import LightingOptions
from cellar_tracker.rack_lights import rack_attributes
from cellar_tracker.rack_power import (
    async_setup_rack_power,
    estimate,
    levels,
    levels_revision,
)
from cellar_tracker.rack_settings import async_load_lighting
from conftest import FakeCoordinator, ViewHass

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)


def make(budget=14.0, bottles_everywhere=True):
    coordinator = FakeCoordinator(racks="Rack 1: 14x13\nRack 2: 7x7")
    coordinator.lighting_options = LightingOptions(budget_a=budget)
    # Every bin drinking this year: amber, the boards' brightest colour.
    for rack in coordinator.racks:
        coordinator.data["racks"][rack.location]["grid"] = "U" * rack.cells
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    asyncio.run(async_setup(hass, {}))
    asyncio.run(async_load_lighting(hass))
    async_setup_rack_power(hass, coordinator)
    return hass, coordinator


def call(hass, data):
    asyncio.run(hass.services.async_call(DOMAIN, "set_rack_lighting", data))


def run_later(hass):
    """Run the timers the integration set, as Home Assistant would."""
    pending, hass.later[:] = list(hass.later), []
    for _delay, action, cancelled in pending:
        if not cancelled:
            action(NOW)


def test_within_budget_the_racks_get_what_was_asked():
    hass, _ = make(budget=16.0)
    call(hass, {"preset": "night"})
    assert levels(hass, "Rack 1") == 10
    assert levels(hass, "Rack 2") == 10


def test_full_on_both_racks_is_scaled_by_one_factor():
    hass, _ = make()
    # Full is asked for by default: 17.69 A + 7.3 A of amber is over 14 A.
    r1, r2 = levels(hass, "Rack 1"), levels(hass, "Rack 2")
    assert r1 == r2 < 100
    assert estimate(hass)["amps"] <= 14.0


def test_the_lighting_status_shows_requested_and_effective():
    from cellar_tracker.rack_status import lighting_status

    hass, coordinator = make()
    rack = coordinator.racks[0]
    status = lighting_status(
        hass, rack, coordinator.data["racks"][rack.location]["grid"], [], 0,
        options=coordinator.lighting_options,
    )
    assert status["brightness"] == 100
    assert status["effective_brightness"] == levels(hass, "Rack 1")
    assert status["power_limited"] is True
    assert status["levels_revision"] == levels_revision(hass, "Rack 1")


def test_the_grid_sensor_carries_the_effective_levels_and_their_revision():
    hass, coordinator = make()
    rack = coordinator.racks[0]
    attrs = rack_attributes(
        hass, rack, coordinator.data["racks"][rack.location]["grid"], 0, NOW,
        coordinator.lighting_options,
    )
    assert attrs["levels"] == {
        "overview": levels(hass, "Rack 1"),
        "locate": 100,
        "ambient": [255, 140, 40],
        "revision": levels_revision(hass, "Rack 1"),
    }


def test_a_brightness_change_bumps_the_levels_revision_not_the_picture_revision():
    from cellar_tracker.rack_lights import revision

    hass, _ = make(budget=16.0)
    picture, before = revision(hass, "Rack 1"), levels_revision(hass, "Rack 1")
    call(hass, {"location": "Rack 1", "brightness": 40})
    assert levels_revision(hass, "Rack 1") > before
    assert revision(hass, "Rack 1") == picture


def test_one_rack_brightening_while_the_other_dims_waits_for_the_dimming():
    hass, _ = make()
    call(hass, {"location": "Rack 1", "preset": "night"})
    run_later(hass)
    assert levels(hass, "Rack 1") == 10
    rack_2 = levels(hass, "Rack 2")
    call(hass, {"location": "Rack 1", "preset": "full"})
    call(hass, {"location": "Rack 2", "preset": "full"})
    # Not brighter than either was or will be, until the boards had time.
    assert levels(hass, "Rack 1") <= 10
    assert hass.later, "no second step was scheduled"
    run_later(hass)
    assert levels(hass, "Rack 1") == levels(hass, "Rack 2") < 100
    assert levels(hass, "Rack 1") > 10
    assert rack_2 >= levels(hass, "Rack 2")


def test_a_newer_request_replaces_a_waiting_second_step():
    hass, _ = make()
    call(hass, {"location": "Rack 1", "preset": "night"})
    run_later(hass)
    call(hass, {"location": "Rack 1", "preset": "full"})
    assert [t for t in hass.later if not t[2]], "no second step was scheduled"
    call(hass, {"location": "Rack 1", "preset": "night"})
    assert not [t for t in hass.later if not t[2]], "the old second step is still waiting"
    run_later(hass)
    assert levels(hass, "Rack 1") == 10


def test_a_rack_under_manual_control_keeps_its_level_and_marks_the_estimate():
    from cellar_tracker.services import async_set_manual_control

    hass, coordinator = make(budget=16.0)
    call(hass, {"preset": "night"})
    async_set_manual_control(hass, coordinator, coordinator.racks[1], True)
    call(hass, {"location": "Rack 2", "brightness": 90})
    assert levels(hass, "Rack 2") == 10
    shown = estimate(hass)
    assert shown["complete"] is False
    assert shown["manual_racks"] == ["Rack 2"]
    async_set_manual_control(hass, coordinator, coordinator.racks[1], False)
    run_later(hass)
    assert levels(hass, "Rack 2") == 90


def test_the_estimate_sensor():
    from cellar_tracker.sensor import RackCurrentSensor

    hass, coordinator = make()
    sensor = RackCurrentSensor(coordinator, {}, "a")
    sensor.hass = hass
    assert sensor.native_value == pytest.approx(estimate(hass)["amps"])
    assert sensor.native_unit_of_measurement == "A"
    assert sensor.extra_state_attributes["budget"] == 14.0
    assert sensor.extra_state_attributes["estimate_complete"] is True
    assert sensor.extra_state_attributes["manual_racks"] == []


def test_lights_off_does_not_raise_the_levels_before_the_dark_picture_lands():
    """Codex, PR #58: set_levels can reach a board before the dark picture."""
    hass, _ = make()
    before = levels(hass, "Rack 1")
    assert before < 100
    asyncio.run(hass.services.async_call(DOMAIN, "turn_off_racks", {}))
    assert levels(hass, "Rack 1") == before
    run_later(hass)
    assert levels(hass, "Rack 1") == 100


def test_the_second_step_runs_on_the_event_loop():
    """Codex, PR #58: async_call_later runs a plain function in the executor."""
    hass, _ = make()
    call(hass, {"location": "Rack 1", "preset": "night"})
    run_later(hass)
    call(hass, {"location": "Rack 1", "preset": "full"})
    call(hass, {"location": "Rack 2", "preset": "full"})
    waiting = [action for _delay, action, cancelled in hass.later if not cancelled]
    assert waiting and all(getattr(a, "_hass_callback", False) for a in waiting)
