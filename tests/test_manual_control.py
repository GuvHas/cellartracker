"""A rack's Manual control switch, in the integration.

What each request does to a rack under manual control, and what the switch
itself looks like to Home Assistant. Runs through the boards and the paint
automation are in tests/test_rack_recovery.py; this file is the integration's
side alone, over two racks so that one rack's switch is seen not to touch the
other.
"""

from __future__ import annotations

import asyncio
import types

import pytest

from cellar_tracker import async_setup
from cellar_tracker.const import DOMAIN, EVENT_RACK_MANUAL, EVENT_RACK_PAINT, PLATFORMS
from cellar_tracker.rack_lights import manual, revision
from cellar_tracker.switch import RackManualControlSwitch
from conftest import FakeCoordinator, ViewHass

BOTTLES = [
    {
        "unique_bottle_id": "u1",
        "Wine": "Barolo",
        "Location": "Cellar",
        "Bin": "A1",
        "BeginConsume": "2020",
        "EndConsume": "2040",
    },
    {
        "unique_bottle_id": "u2",
        "Wine": "Chablis",
        "Location": "Fridge",
        "Bin": "A1",
        "BeginConsume": "",
        "EndConsume": "",
    },
]


def make(idle_off: int = 0):
    coordinator = FakeCoordinator(
        bottles=BOTTLES, year=2026, racks="Cellar: 2x2\nFridge: 1x1", idle_off=idle_off
    )
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    asyncio.run(async_setup(hass, {}))
    cellar, fridge = (switch_for(hass, coordinator, rack) for rack in coordinator.racks)
    return hass, coordinator, cellar, fridge


def switch_for(hass, coordinator, rack):
    switch = RackManualControlSwitch(coordinator, {}, "a", rack)
    switch.hass = hass
    return switch


def call(hass, service, data=None):
    asyncio.run(hass.services.async_call(DOMAIN, service, data or {}))


def fired(hass, event_type):
    return [data for kind, data in hass.bus.events if kind == event_type]


def test_the_switch_platform_is_set_up():
    assert "switch" in PLATFORMS


def test_one_switch_per_rack_named_after_it():
    from cellar_tracker.switch import async_setup_entry
    from conftest import ConfigEntry

    coordinator = FakeCoordinator(racks="Cellar: 2x2\nFridge: 1x1")
    entry = ConfigEntry(entry_id="e1", data={})
    entry.runtime_data = coordinator
    added: list = []
    asyncio.run(async_setup_entry(ViewHass({}), entry, added.extend))
    added = [s for s in added if isinstance(s, RackManualControlSwitch)]
    assert [s.translation_placeholders for s in added] == [{"rack": "Cellar"}, {"rack": "Fridge"}]
    assert all(s.translation_key == "rack_manual_control" for s in added)
    assert len({s.unique_id for s in added}) == 2
    assert all(s.unique_id.startswith("e1_rack_manual_control_") for s in added)


def test_it_starts_off():
    _, _, cellar, fridge = make()
    assert not cellar.is_on and not fridge.is_on


def test_on_fires_the_manual_event_for_that_rack_only():
    hass, _, cellar, fridge = make()
    asyncio.run(cellar.async_turn_on())
    assert cellar.is_on and not fridge.is_on
    assert fired(hass, EVENT_RACK_MANUAL) == [
        {"location": "Cellar", "manual": True, "revision": revision(hass, "Cellar")}
    ]
    assert cellar.extra_state_attributes == {"location": "Cellar", "changed_by": "switched by hand"}


def test_on_twice_fires_once():
    hass, _, cellar, _ = make()
    asyncio.run(cellar.async_turn_on())
    asyncio.run(cellar.async_turn_on())
    assert len(fired(hass, EVENT_RACK_MANUAL)) == 1


def test_off_by_hand_paints_the_racks_picture():
    hass, coordinator, cellar, _ = make()
    asyncio.run(cellar.async_turn_on())
    hass.bus.events.clear()
    asyncio.run(cellar.async_turn_off())
    (painted,) = fired(hass, EVENT_RACK_PAINT)
    assert painted["location"] == "Cellar"
    assert painted["grid"] == coordinator.data["racks"]["Cellar"]["grid"]
    assert painted["revision"] == revision(hass, "Cellar")


def test_a_background_overview_skips_a_rack_under_manual_control():
    hass, _, cellar, _ = make(idle_off=120)
    asyncio.run(cellar.async_turn_on())
    hass.bus.events.clear()
    call(hass, "show_overview", {"only_if_dark": True})
    assert [e["location"] for e in fired(hass, EVENT_RACK_PAINT)] == ["Fridge"]
    assert manual(hass, "Cellar")


def test_the_idle_timer_puts_out_only_the_automatic_racks():
    hass, _, cellar, _ = make(idle_off=120)
    call(hass, "show_overview")
    asyncio.run(cellar.async_turn_on())
    hass.bus.events.clear()
    for timer in [t for t in hass.later if not t[2]]:
        timer[1](None)
    assert [e["location"] for e in fired(hass, EVENT_RACK_PAINT)] == ["Fridge"]


def test_home_assistant_starting_leaves_a_manual_rack_alone():
    from cellar_tracker.services import async_put_racks_out

    hass, coordinator, cellar, _ = make(idle_off=120)
    asyncio.run(cellar.async_turn_on())
    hass.bus.events.clear()
    async_put_racks_out(hass, coordinator)
    assert [e["location"] for e in fired(hass, EVENT_RACK_PAINT)] == ["Fridge"]


@pytest.mark.parametrize(
    ("service", "data", "reason"),
    [
        ("highlight_bottles", {"bottles": ["u1"]}, "dashboard search"),
        ("show_overview", {}, "dashboard overview"),
        ("locate_bottle", {"location": "Cellar", "bin": "A1"}, "dashboard locate"),
    ],
)
def test_a_dashboard_request_returns_the_rack_to_automatic_and_says_why(service, data, reason):
    hass, _, cellar, _ = make()
    asyncio.run(cellar.async_turn_on())
    call(hass, service, data)
    assert not cellar.is_on
    assert cellar.extra_state_attributes["changed_by"] == reason


def test_a_locate_on_the_other_rack_leaves_this_one_under_manual_control():
    hass, _, cellar, _ = make()
    asyncio.run(cellar.async_turn_on())
    call(hass, "locate_bottle", {"location": "Fridge", "bin": "A1"})
    assert cellar.is_on


def test_a_locate_that_ends_manual_control_carries_the_picture_to_put_under_it():
    hass, coordinator, cellar, _ = make()
    asyncio.run(cellar.async_turn_on())
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1"})
    (located,) = [d for k, d in hass.bus.events if k == "cellartracker_rack_locate"]
    assert located["picture"] == coordinator.data["racks"]["Cellar"]["grid"]


def test_a_locate_on_an_automatic_rack_carries_the_picture_under_it_too():
    """Its revision makes a paint not yet delivered stale, so the picture that
    paint carried has to come with the locate."""
    hass, coordinator, _, _ = make()
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1"})
    (located,) = [d for k, d in hass.bus.events if k == "cellartracker_rack_locate"]
    assert located["picture"] == coordinator.data["racks"]["Cellar"]["grid"]


def test_it_comes_back_on_after_a_restart_without_telling_the_boards():
    hass, coordinator, _, _ = make()
    switch = switch_for(hass, coordinator, coordinator.racks[0])
    switch.last_state = types.SimpleNamespace(state="on")
    asyncio.run(switch.async_added_to_hass())
    assert switch.is_on
    assert fired(hass, EVENT_RACK_MANUAL) == []


def test_it_stays_off_after_a_restart_when_it_was_off():
    hass, coordinator, _, _ = make()
    switch = switch_for(hass, coordinator, coordinator.racks[0])
    switch.last_state = types.SimpleNamespace(state="off")
    asyncio.run(switch.async_added_to_hass())
    assert not switch.is_on


def test_the_switch_follows_changes_made_elsewhere():
    hass, coordinator, _, _ = make()
    switch = switch_for(hass, coordinator, coordinator.racks[0])
    asyncio.run(switch.async_added_to_hass())
    asyncio.run(switch.async_turn_on())
    writes = switch.state_writes
    call(hass, "highlight_bottles", {"bottles": ["u1"]})
    assert switch.state_writes > writes
