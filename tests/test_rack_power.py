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
    # Settled: the first step from the boards' own 100 % has been taken.
    run_later(hass)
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
    first = [t for t in hass.later if not t[2]]
    call(hass, {"location": "Rack 1", "preset": "night"})
    # The old second step is cancelled; one settling step is left, which
    # only ends the reservation of what the boards may still show.
    assert all(t[2] for t in first), "the old second step is still waiting"
    assert len([t for t in hass.later if not t[2]]) == 1
    assert levels(hass, "Rack 1") == 10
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


def test_the_estimate_sensor_shows_a_budget_raised_to_the_least_the_racks_draw():
    """Gustav, ff63de0: README promises budget and budget_configured."""
    from cellar_tracker.sensor import RackCurrentSensor

    hass, coordinator = make(budget=1.0)
    sensor = RackCurrentSensor(coordinator, {}, "a")
    sensor.hass = hass
    attrs = sensor.extra_state_attributes
    assert attrs["budget_configured"] == 1.0
    assert attrs["budget"] == estimate(hass)["budget"] > 1.0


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


# --- Gustav's review of f676e33 ----------------------------------------------


def test_a_second_request_keeps_the_reservation_of_a_picture_still_showing():
    """P1: lights off, then at once a locator brightness: the lit picture may
    still be on the boards, so nothing goes to 100 % before it has settled."""
    hass, _ = make()
    before = {rack: levels(hass, rack) for rack in ("Rack 1", "Rack 2")}
    asyncio.run(hass.services.async_call(DOMAIN, "turn_off_racks", {}))
    call(hass, {"location": "Rack 2", "locator_brightness": 50})
    assert {rack: levels(hass, rack) for rack in before} == before
    assert estimate(hass)["amps"] >= 13.0  # the lit picture is still reserved
    run_later(hass)
    assert levels(hass, "Rack 1") == 100
    assert levels(hass, "Rack 2") == 100


def test_every_picture_sent_during_the_settling_is_reserved():
    """Lit, dark, lit again and dark again inside two seconds: any of them may
    be on a board, so the levels stay where the lit one fits."""
    hass, _ = make()
    before = levels(hass, "Rack 1")
    for service in ("turn_off_racks", "show_overview", "turn_off_racks"):
        asyncio.run(hass.services.async_call(DOMAIN, service, {}))
        assert levels(hass, "Rack 1") == before
    run_later(hass)
    assert levels(hass, "Rack 1") == 100


def _reload(hass, coordinator, undo, racks):
    from conftest import FakeCoordinator

    undo()
    new = FakeCoordinator(racks=racks)
    new.lighting_options = coordinator.lighting_options
    for rack in new.racks:
        new.data["racks"][rack.location]["grid"] = "U" * rack.cells
    return new, async_setup_rack_power(hass, new)


def test_a_rack_made_smaller_reloads():
    """P2: rows estimated for 14 rows must not meet a 13-row rack."""
    hass, coordinator = make()
    undo = async_setup_rack_power(hass, coordinator)
    asyncio.run(hass.services.async_call(DOMAIN, "turn_off_racks", {}))
    new, undo = _reload(hass, coordinator, undo, "Rack 1: 13x13\nRack 2: 7x7")
    asyncio.run(hass.services.async_call(DOMAIN, "show_overview", {}))
    run_later(hass)
    assert estimate(hass)["amps"] <= 14.0
    assert levels(hass, "Rack 1") < 100


def test_a_removed_rack_is_forgotten():
    from cellar_tracker.rack_power import _power

    hass, coordinator = make()
    undo = async_setup_rack_power(hass, coordinator)
    _reload(hass, coordinator, undo, "Rack 2: 7x7")
    assert set(_power(hass).racks) == {"rack 2"}
    assert set(_power(hass).displays) == {"rack 2"}


def test_an_ordinary_reload_keeps_the_reservation():
    hass, coordinator = make()
    undo = async_setup_rack_power(hass, coordinator)
    before = levels(hass, "Rack 1")
    asyncio.run(hass.services.async_call(DOMAIN, "turn_off_racks", {}))
    _reload(hass, coordinator, undo, "Rack 1: 14x13\nRack 2: 7x7")
    # The lit picture may still be on the boards: reserved through the reload.
    assert levels(hass, "Rack 1") == before


# --- Gustav's re-review of 78140eb -------------------------------------------


def _worst_mix(hass, coordinator, seen):
    """The most the racks could draw with any level each was sent since the
    racks last settled on any board, row by row, on today's pictures."""
    from cellar_tracker.power import RackLoad, load_rows, reserve

    ambient = coordinator.lighting_options.ambient_rgb
    total = 0.0
    for rack in coordinator.racks:
        load = RackLoad(rack, "U" * rack.cells, 100, None, 100)
        rows = [load_rows(load, level, ambient) for level in seen[rack.location]]
        total += sum(reserve(*rows))
    return total


def _follow(hass, coordinator, steps):
    """Run requests one after the other without letting the racks settle,
    and check after each that no mix of sent levels passes the budget."""
    seen = {rack.location: {levels(hass, rack.location)} for rack in coordinator.racks}
    for data in steps:
        call(hass, data)
        for rack in coordinator.racks:
            seen[rack.location].add(levels(hass, rack.location))
        assert _worst_mix(hass, coordinator, seen) <= 14000, (data, seen)
    return seen


def test_a_brightness_change_during_the_settling_keeps_the_old_levels_reserved():
    """P1: Night on rack 1 and Full on rack 2, settled; Full on rack 1, then
    at once a locator brightness on rack 2: rack 2's 100 % may still be on
    its boards, so rack 1 must not reach 59 % yet."""
    hass, coordinator = make()
    call(hass, {"location": "Rack 1", "preset": "night"})
    call(hass, {"location": "Rack 2", "preset": "full"})
    run_later(hass)
    run_later(hass)
    assert (levels(hass, "Rack 1"), levels(hass, "Rack 2")) == (10, 100)
    _follow(
        hass,
        coordinator,
        [
            {"location": "Rack 1", "preset": "full"},
            {"location": "Rack 2", "locator_brightness": 80},
        ],
    )
    assert levels(hass, "Rack 1") == 10
    run_later(hass)
    run_later(hass)
    assert levels(hass, "Rack 1") == levels(hass, "Rack 2") == 59


def test_rapid_slider_changes_stay_within_the_budget():
    hass, coordinator = make()
    call(hass, {"preset": "night"})
    run_later(hass)
    steps = [{"location": "Rack 1", "brightness": b} for b in (20, 45, 70, 95, 100)]
    steps += [{"location": "Rack 2", "brightness": b} for b in (30, 60, 100)]
    _follow(hass, coordinator, steps)
    for _ in range(4):
        run_later(hass)
    assert levels(hass, "Rack 1") == levels(hass, "Rack 2") == 59


def test_consecutive_presets_stay_within_the_budget():
    hass, coordinator = make()
    steps = [
        {"preset": "night"},
        {"location": "Rack 2", "preset": "full"},
        {"location": "Rack 1", "preset": "presentation"},
        {"location": "Rack 2", "preset": "night"},
        {"location": "Rack 1", "preset": "full"},
        {"preset": "full"},
    ]
    _follow(hass, coordinator, steps)


def test_the_racks_settle_to_the_target_after_the_last_change():
    hass, _ = make()
    call(hass, {"preset": "night"})
    call(hass, {"preset": "full"})
    for _ in range(4):
        run_later(hass)
    assert levels(hass, "Rack 1") == levels(hass, "Rack 2") == 59
    assert not [t for t in hass.later if not t[2]]


def test_the_estimate_is_published_when_the_reservation_ends():
    """P3 (Gustav's re-review of 7350454): Full to Night keeps the old draw
    reserved for two seconds; when it ends, the sensor must hear of it even
    though no level changes then."""
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    from cellar_tracker.rack_lights import SIGNAL_RACK_LIGHTS

    hass, _ = make()
    heard = []
    async_dispatcher_connect(hass, SIGNAL_RACK_LIGHTS, lambda: heard.append(estimate(hass)["amps"]))
    call(hass, {"preset": "night"})
    assert heard and heard[-1] > 13.0  # reserved while the boards dim
    revisions = (levels_revision(hass, "Rack 1"), levels_revision(hass, "Rack 2"))
    heard.clear()
    run_later(hass)
    assert heard and heard[-1] < 4.0
    # Nothing was sent to the boards for it.
    assert (levels_revision(hass, "Rack 1"), levels_revision(hass, "Rack 2")) == revisions
