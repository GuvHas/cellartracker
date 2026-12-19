"""The dashboard reads what each rack is showing from one endpoint.

``/api/cellartracker/lighting`` answers with the same state and attributes as
each rack's lighting sensor, plus the seconds a locate has left (so a phone
whose clock is off still counts down right) and the entity ids of the rack's
Manual control switch and lighting sensor, looked up in the entity registry by
unique id, so a renamed entity is still found.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from cellar_tracker import async_setup
from cellar_tracker.const import DOMAIN
from cellar_tracker.sensor import RackLightingSensor, rack_slug
from cellar_tracker.views import PRIVATE_HEADERS, CellarTrackerLightingView
from conftest import FakeCoordinator, FakeRequest, ViewHass

BOTTLES = [
    {
        "unique_bottle_id": "u1",
        "Wine": "Barolo",
        "Vintage": "2016",
        "Location": "Rack 1",
        "Bin": "H7",
        "BeginConsume": "2020",
        "EndConsume": "2040",
    },
    {
        "unique_bottle_id": "u2",
        "Wine": "Rioja",
        "Vintage": "2012",
        "Location": "Rack 2",
        "Bin": "B4",
        "BeginConsume": "2018",
        "EndConsume": "2026",
    },
]
NOW = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    from cellar_tracker import rack_status, services

    now = {"t": NOW}
    monkeypatch.setattr(services.dt_util, "utcnow", lambda: now["t"])
    monkeypatch.setattr(rack_status.dt_util, "utcnow", lambda: now["t"])
    return now


def make(**kwargs):
    coordinator = FakeCoordinator(
        bottles=BOTTLES, year=2026, racks="Rack 1: 14x13\nRack 2: 7x7", **kwargs
    )
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    asyncio.run(async_setup(hass, {}))
    return hass, coordinator, CellarTrackerLightingView(hass)


def get(view):
    response = asyncio.run(view.get(FakeRequest()))
    return response, json.loads(response.body)


def call(hass, service, data=None):
    asyncio.run(hass.services.async_call(DOMAIN, service, data or {}))


def test_it_is_registered_and_needs_a_login():
    hass, _, view = make()
    assert "CellarTrackerLightingView" in hass.http.registered
    assert view.requires_auth is True
    assert view.url == "/api/cellartracker/lighting"


FULL = {
    "preset": "full",
    "style": "colours",
    "brightness": 100,
    "effective_brightness": 100,
    "power_limited": False,
    "levels_revision": 0,
    "locator_brightness": 100,
    "ambient_rgb": [255, 140, 40],
}


def test_each_rack_says_what_it_is_showing():
    _, _, view = make()
    response, payload = get(view)
    assert response.headers["Cache-Control"] == PRIVATE_HEADERS["Cache-Control"]
    assert [rack["location"] for rack in payload["racks"]] == ["Rack 1", "Rack 2"]
    assert payload["racks"][0] == {
        "location": "Rack 1",
        "state": "overview",
        **FULL,
        "lit_bins": 1,
        "bin": None,
        "until": None,
        "seconds_left": None,
        "bottles": [],
        "manual_switch": None,
        "lighting_sensor": None,
        "boards": [],
        "uncovered_rows": "",
        "uncovered_a": 0.0,
        "not_installed": False,
    }


def test_the_answer_carries_the_estimate_and_the_effective_budget():
    _, _, view = make()
    _, payload = get(view)
    power = payload["power"]
    assert power["budget"] == 14.0
    assert {"amps", "budget_configured", "complete", "uncertain_racks", "unseen_a"} <= set(power)
    assert payload["unplaced_boards"] == []


def test_a_locate_says_where_what_and_how_long_is_left(clock):
    hass, _, view = make()
    call(hass, "locate_bottle", {"location": "Rack 1", "bin": "H7", "seconds": 120})
    clock["t"] = NOW + timedelta(seconds=30)
    _, payload = get(view)
    rack = payload["racks"][0]
    assert rack["state"] == "locate"
    assert rack["bin"] == "H7"
    assert rack["bottles"] == [{"wine": "Barolo", "vintage": 2016}]
    assert rack["until"] == (NOW + timedelta(seconds=120)).isoformat()
    assert rack["seconds_left"] == 90
    assert payload["racks"][1]["state"] == "overview"


def test_a_held_locate_has_no_end():
    hass, _, view = make()
    call(hass, "locate_bottle", {"location": "Rack 2", "bin": "B4", "seconds": 0})
    _, payload = get(view)
    assert payload["racks"][1]["state"] == "locate"
    assert payload["racks"][1]["seconds_left"] is None


def test_it_agrees_with_the_lighting_sensor():
    hass, coordinator, view = make()
    call(hass, "highlight_bottles", {"bottles": ["u2"]})
    _, payload = get(view)
    for rack, served in zip(coordinator.racks, payload["racks"], strict=True):
        sensor = RackLightingSensor(coordinator, {}, "a", rack)
        sensor.hass = hass
        assert served["state"] == sensor.native_value
        for key, value in sensor.extra_state_attributes.items():
            assert served[key] == value


def test_lights_off_and_manual_are_reported():
    hass, _, view = make()
    call(hass, "turn_off_racks")
    _, payload = get(view)
    assert {rack["state"] for rack in payload["racks"]} == {"off"}


def test_renamed_entities_are_found_by_their_unique_id():
    hass, _, view = make()
    slug = rack_slug("Rack 1")
    hass.entity_registry.add("switch", DOMAIN, f"a_rack_manual_control_{slug}", "switch.cellar_r1")
    hass.entity_registry.add("sensor", DOMAIN, f"a_rack_lighting_{slug}", "sensor.r1_lights")
    _, payload = get(view)
    assert payload["racks"][0]["manual_switch"] == "switch.cellar_r1"
    assert payload["racks"][0]["lighting_sensor"] == "sensor.r1_lights"
    assert payload["racks"][1]["manual_switch"] is None


def test_nothing_configured_is_no_racks():
    hass = ViewHass({})
    asyncio.run(async_setup(hass, {}))
    _, payload = get(CellarTrackerLightingView(hass))
    assert payload == {"racks": []}


def test_before_the_first_sync_nothing_is_counted():
    _, _, view = make(data=False)
    _, payload = get(view)
    assert payload["racks"][0]["lit_bins"] is None


def test_a_rack_without_boards_installed_is_named_even_with_no_board_known():
    """Codex review of PR 60: the card says so on the 0.0.47 path too."""
    from cellar_tracker.rack_installed import set_installed

    hass, _, view = make()
    set_installed(hass, "Rack 1", False)
    _, payload = get(view)
    assert [r["not_installed"] for r in payload["racks"]] == [True, False]
