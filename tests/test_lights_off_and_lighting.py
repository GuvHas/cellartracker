"""Turning the racks off on purpose, and saying what each rack is showing.

``turn_off_racks`` is the dashboard's "Lights off": the racks go dark and stay
dark, which an empty highlight only looked like - that left the integration in
its highlight state, so a door sensor's ``show_overview(only_if_dark)`` thought
something was still on and did nothing.

The "<rack> lighting" sensor is one state per rack a dashboard can show as it
is: off, overview, highlight, locate or manual, with the located bin, until
when it is held and what is in it.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from cellar_tracker import async_setup
from cellar_tracker.const import DOMAIN, EVENT_RACK_PAINT
from cellar_tracker.rack_lights import locator, manual, revision, showing
from cellar_tracker.sensor import RackLightingSensor, async_setup_entry
from cellar_tracker.switch import RackManualControlSwitch
from conftest import ConfigEntry, FakeCoordinator, ViewHass

BOTTLES = [
    {
        "unique_bottle_id": "u1",
        "Wine": "Barolo",
        "Vintage": "2016",
        "Location": "Cellar",
        "Bin": "A1",
        "BeginConsume": "2020",
        "EndConsume": "2040",
    },
    {
        "unique_bottle_id": "u2",
        "Wine": "Rioja Gran Reserva",
        "Vintage": "2012",
        "Location": "Cellar",
        "Bin": "B2",
        "BeginConsume": "2018",
        "EndConsume": "2026",
    },
    {
        "unique_bottle_id": "u3",
        "Wine": "Chablis",
        "Vintage": "0",
        "Location": "Fridge",
        "Bin": "A1",
        "BeginConsume": "",
        "EndConsume": "",
    },
]

NOW = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)


# The rack's requested lighting, at its defaults (tests/test_rack_brightness.py).
FULL = {
    "preset": "full",
    "style": "colours",
    "brightness": 100,
    "effective_brightness": 100,
    "power_limited": False,
    "locator_brightness": 100,
    "ambient_rgb": [255, 140, 40],
}


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """A clock the tests move by hand, read by the services and the sensor."""
    from cellar_tracker import sensor, services

    now = {"t": NOW}
    monkeypatch.setattr(services.dt_util, "utcnow", lambda: now["t"])
    monkeypatch.setattr(sensor.dt_util, "utcnow", lambda: now["t"])
    return now


def make(idle_off: int = 0):
    coordinator = FakeCoordinator(
        bottles=BOTTLES, year=2026, racks="Cellar: 2x2\nFridge: 1x1", idle_off=idle_off
    )
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    asyncio.run(async_setup(hass, {}))
    return hass, coordinator


def lighting(hass, coordinator, index=0):
    sensor = RackLightingSensor(coordinator, {}, "a", coordinator.racks[index])
    sensor.hass = hass
    asyncio.run(sensor.async_added_to_hass())
    return sensor


def switch(hass, coordinator, index=0):
    entity = RackManualControlSwitch(coordinator, {}, "a", coordinator.racks[index])
    entity.hass = hass
    return entity


def call(hass, service, data=None):
    asyncio.run(hass.services.async_call(DOMAIN, service, data or {}))


def paints(hass):
    return [data for kind, data in hass.bus.events if kind == EVENT_RACK_PAINT]


def pending(hass):
    return [timer for timer in hass.later if not timer[2]]


# --------------------------------------------------------------------------
# turn_off_racks
# --------------------------------------------------------------------------
def test_lights_off_darkens_every_rack_at_a_new_revision():
    hass, _ = make()
    call(hass, "show_overview")
    before = {rack: revision(hass, rack) for rack in ("Cellar", "Fridge")}
    hass.bus.events.clear()

    call(hass, "turn_off_racks")

    assert showing(hass, 0) == "off"
    assert [(p["location"], p["grid"], p["highlight"], p["revision"]) for p in paints(hass)] == [
        ("Cellar", "....", False, before["Cellar"] + 1),
        ("Fridge", ".", False, before["Fridge"] + 1),
    ]


def test_lights_off_ends_a_locator():
    hass, _ = make()
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1", "seconds": 120})
    call(hass, "turn_off_racks")
    assert locator(hass, "Cellar", NOW) is None


def test_lights_off_cancels_a_highlight_waiting_to_put_the_overview_back():
    hass, _ = make()
    call(hass, "highlight_bottles", {"bottles": ["u1"], "seconds": 600})
    assert pending(hass), "the highlight should have scheduled its restore"
    call(hass, "turn_off_racks")
    assert pending(hass) == [], "the overview would come back over the dark racks"


def test_sleepy_racks_switched_off_start_no_countdown():
    hass, _ = make(idle_off=120)
    call(hass, "show_overview")
    call(hass, "turn_off_racks")
    assert pending(hass) == []
    assert showing(hass, 120) == "off"


def test_a_door_sensor_lights_racks_that_were_switched_off():
    """What an empty highlight got wrong: the racks looked lit to the wake."""
    hass, _ = make(idle_off=120)
    call(hass, "show_overview")
    call(hass, "turn_off_racks")
    hass.bus.events.clear()
    call(hass, "show_overview", {"only_if_dark": True})
    assert [p["location"] for p in paints(hass)] == ["Cellar", "Fridge"]
    assert showing(hass, 120) == "overview"


def test_racks_switched_off_stay_off_without_the_idle_option():
    hass, _ = make()
    call(hass, "turn_off_racks")
    assert pending(hass) == []
    assert showing(hass, 0) == "off"


def test_lights_off_from_the_dashboard_takes_a_rack_back_from_manual_control():
    """Like every request made on purpose; the switch says why."""
    hass, coordinator = make()
    cellar = switch(hass, coordinator)
    asyncio.run(cellar.async_turn_on())
    hass.bus.events.clear()

    call(hass, "turn_off_racks")

    assert not manual(hass, "Cellar")
    assert cellar.extra_state_attributes["changed_by"] == "dashboard lights off"
    assert [p["location"] for p in paints(hass)] == ["Cellar", "Fridge"]


def test_lights_off_is_declared_and_described():
    import json
    import pathlib

    import yaml

    component = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / DOMAIN
    declared = yaml.safe_load((component / "services.yaml").read_text())
    assert "turn_off_racks" in declared
    for document in ("strings.json", "translations/en.json"):
        described = json.loads((component / document).read_text())["services"]
        assert described["turn_off_racks"]["name"]
        assert described["turn_off_racks"]["description"]


# --------------------------------------------------------------------------
# The "<rack> lighting" sensor
# --------------------------------------------------------------------------
def test_one_lighting_sensor_per_rack():
    coordinator = FakeCoordinator(racks="Cellar: 2x2\nFridge: 1x1")
    entry = ConfigEntry(entry_id="e1", data={})
    entry.runtime_data = coordinator
    added: list = []
    asyncio.run(async_setup_entry(ViewHass({}), entry, added.extend))
    sensors = [s for s in added if isinstance(s, RackLightingSensor)]
    assert [s.translation_placeholders for s in sensors] == [{"rack": "Cellar"}, {"rack": "Fridge"}]
    assert all(s.translation_key == "rack_lighting" for s in sensors)
    assert all(s.unique_id.startswith("e1_rack_lighting_") for s in sensors)
    assert len({s.unique_id for s in sensors}) == 2


def test_it_is_an_enum_of_the_five_states():
    hass, coordinator = make()
    sensor = lighting(hass, coordinator)
    assert sensor.device_class == "enum"
    assert sensor.options == ["off", "overview", "highlight", "locate", "manual"]


def test_the_overview_counts_the_bins_it_lights():
    hass, coordinator = make()
    sensor = lighting(hass, coordinator)
    assert sensor.native_value == "overview"
    assert sensor.extra_state_attributes == {
        **FULL,
        "location": "Cellar",
        "lit_bins": 2,
        "bin": None,
        "until": None,
        "bottles": [],
    }


def test_sleepy_racks_start_off_with_nothing_lit():
    hass, coordinator = make(idle_off=120)
    sensor = lighting(hass, coordinator)
    assert sensor.native_value == "off"
    assert sensor.extra_state_attributes["lit_bins"] == 0


def test_a_highlight_counts_only_the_bins_it_lights_on_this_rack():
    hass, coordinator = make()
    cellar, fridge = lighting(hass, coordinator, 0), lighting(hass, coordinator, 1)
    call(hass, "highlight_bottles", {"bottles": ["u2"]})
    assert cellar.native_value == "highlight"
    assert cellar.extra_state_attributes["lit_bins"] == 1
    assert fridge.native_value == "highlight"
    assert fridge.extra_state_attributes["lit_bins"] == 0


def test_a_locate_names_the_bin_until_when_and_what_is_in_it():
    hass, coordinator = make()
    cellar, fridge = lighting(hass, coordinator, 0), lighting(hass, coordinator, 1)
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "b2", "seconds": 300})
    assert cellar.native_value == "locate"
    assert cellar.extra_state_attributes == {
        **FULL,
        "location": "Cellar",
        "lit_bins": 1,
        "bin": "B2",
        "until": (NOW + timedelta(seconds=300)).isoformat(),
        "bottles": [{"wine": "Rioja Gran Reserva", "vintage": 2012}],
    }
    assert fridge.native_value == "overview", "a locate is one rack's"


def test_a_non_vintage_bottle_has_no_vintage():
    hass, coordinator = make()
    fridge = lighting(hass, coordinator, 1)
    call(hass, "locate_bottle", {"location": "Fridge", "bin": "A1"})
    assert fridge.extra_state_attributes["bottles"] == [{"wine": "Chablis", "vintage": None}]


def test_a_locate_held_until_something_else_has_no_end():
    hass, coordinator = make(idle_off=120)
    sensor = lighting(hass, coordinator)
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1", "seconds": 300})
    assert sensor.native_value == "locate"
    assert sensor.extra_state_attributes["until"] is None


def test_it_says_so_when_a_locate_runs_out(clock):
    hass, coordinator = make()
    sensor = lighting(hass, coordinator)
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1", "seconds": 300})
    writes = sensor.state_writes
    (expiry,) = [t for t in pending(hass) if t[1] == sensor._locator_ran_out]
    assert expiry[0] == pytest.approx(300)

    clock["t"] = NOW + timedelta(seconds=300)
    expiry[1](None)

    assert sensor.state_writes == writes + 1
    assert sensor.native_value == "overview"
    assert sensor.extra_state_attributes["bin"] is None


def test_a_new_locate_replaces_the_wait_for_the_old_one():
    hass, coordinator = make()
    sensor = lighting(hass, coordinator)
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1", "seconds": 300})
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "B2", "seconds": 60})
    waits = [t for t in pending(hass) if t[1] == sensor._locator_ran_out]
    assert [t[0] for t in waits] == [pytest.approx(60)]


def test_manual_control_wins():
    hass, coordinator = make()
    sensor = lighting(hass, coordinator)
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1"})
    asyncio.run(switch(hass, coordinator).async_turn_on())
    assert sensor.native_value == "manual"
    # Rows set by hand are not the integration's to count.
    assert sensor.extra_state_attributes["lit_bins"] is None
    assert sensor.extra_state_attributes["bin"] is None


def test_lights_off_shows_off():
    hass, coordinator = make()
    sensor = lighting(hass, coordinator)
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1"})
    call(hass, "turn_off_racks")
    assert sensor.native_value == "off"
    assert sensor.extra_state_attributes["lit_bins"] == 0


def test_unknown_before_the_first_sync():
    coordinator = FakeCoordinator(racks="Cellar: 2x2", data=False)
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    sensor = lighting(hass, coordinator)
    assert sensor.native_value == "overview"
    assert sensor.extra_state_attributes["lit_bins"] is None


def test_it_stops_listening_and_waiting_when_removed():
    hass, coordinator = make()
    sensor = lighting(hass, coordinator)
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1", "seconds": 300})
    for remove in sensor.removers:
        remove()
    assert [t for t in pending(hass) if t[1] == sensor._locator_ran_out] == []
    writes = sensor.state_writes
    call(hass, "turn_off_racks")
    assert sensor.state_writes == writes


def test_the_lighting_sensor_is_translated_with_its_states():
    import json
    import pathlib

    component = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / DOMAIN
    for document in ("strings.json", "translations/en.json"):
        entry = json.loads((component / document).read_text())["entity"]["sensor"]["rack_lighting"]
        assert entry["name"] == "{rack} lighting"
        assert set(entry["state"]) == {"off", "overview", "highlight", "locate", "manual"}


# --------------------------------------------------------------------------
# Review round 1: a door sensor never ends a locator, and an explicit
# lights off survives a reload of the integration
# --------------------------------------------------------------------------
@pytest.mark.parametrize("rack", ["Cellar", "Fridge"])
@pytest.mark.parametrize("seconds", [120, 0])
def test_a_door_sensor_leaves_a_locator_lit_on_racks_switched_off(rack, seconds):
    """Off, then a bottle located: someone is looking for it right now."""
    hass, coordinator = make()
    sensor = lighting(hass, coordinator, 0 if rack == "Cellar" else 1)
    call(hass, "turn_off_racks")
    call(hass, "locate_bottle", {"location": rack, "bin": "A1", "seconds": seconds})
    hass.bus.events.clear()

    call(hass, "show_overview", {"only_if_dark": True})

    assert paints(hass) == []
    assert sensor.native_value == "locate"
    assert locator(hass, rack, NOW) is not None


def test_a_door_sensor_lights_racks_once_their_locator_has_run_out(clock):
    hass, _ = make()
    call(hass, "turn_off_racks")
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1", "seconds": 120})
    clock["t"] = NOW + timedelta(seconds=120)
    hass.bus.events.clear()

    call(hass, "show_overview", {"only_if_dark": True})

    assert [p["location"] for p in paints(hass)] == ["Cellar", "Fridge"]


@pytest.mark.parametrize("idle_off", [0, 120])
def test_racks_switched_off_stay_dark_through_a_reload(idle_off):
    from cellar_tracker.services import async_put_racks_out

    hass, coordinator = make(idle_off)
    call(hass, "show_overview")
    call(hass, "turn_off_racks")
    hass.bus.events.clear()

    async_put_racks_out(hass, coordinator)

    assert showing(hass, idle_off) == "off"
    assert all(set(p["grid"]) == {"."} for p in paints(hass))


def test_switched_off_then_the_idle_option_cleared_still_stays_dark():
    from cellar_tracker.services import async_put_racks_out

    hass, coordinator = make(120)
    call(hass, "show_overview")
    call(hass, "turn_off_racks")
    coordinator.racks_idle_off = 0
    hass.bus.events.clear()

    async_put_racks_out(hass, coordinator)

    assert showing(hass, 0) == "off"
    assert paints(hass) == []


def test_once_relit_a_reload_treats_dark_racks_as_before():
    """Only the latest off counts: dark by the idle timer after a relight is
    the idle timer's, which clearing the option lights again."""
    from cellar_tracker.services import async_put_racks_out

    hass, coordinator = make(120)
    call(hass, "turn_off_racks")
    call(hass, "show_overview")
    for timer in pending(hass):
        timer[1](None)
    assert showing(hass, 120) == "off"
    coordinator.racks_idle_off = 0
    hass.bus.events.clear()

    async_put_racks_out(hass, coordinator)

    assert showing(hass, 0) == "overview"


@pytest.mark.parametrize(("idle_off", "seconds"), [(120, 120), (0, 0), (0, 120)])
def test_a_reload_puts_out_a_bin_located_on_racks_switched_off(idle_off, seconds):
    """Codex: the idle timer that would have ended it died with the reload, and
    the paint automation skips background paints while the racks are off, so
    nothing else would ever put it out."""
    from cellar_tracker.services import async_put_racks_out

    hass, coordinator = make(idle_off)
    sensor = lighting(hass, coordinator)
    call(hass, "turn_off_racks")
    call(hass, "locate_bottle", {"location": "Cellar", "bin": "A1", "seconds": seconds})
    hass.bus.events.clear()

    async_put_racks_out(hass, coordinator)

    assert locator(hass, "Cellar", NOW) is None
    assert sensor.native_value == "off"
    assert [(p["location"], p["grid"]) for p in paints(hass)] == [
        ("Cellar", "...."),
        ("Fridge", "."),
    ]
    # Still dark because someone asked: clearing the idle option keeps it so.
    coordinator.racks_idle_off = 0
    hass.bus.events.clear()
    async_put_racks_out(hass, coordinator)
    assert paints(hass) == []


def test_a_reload_leaves_a_located_bin_on_a_manual_rack_alone():
    from cellar_tracker.services import async_put_racks_out

    hass, coordinator = make()
    call(hass, "turn_off_racks")
    call(hass, "locate_bottle", {"location": "Fridge", "bin": "A1", "seconds": 0})
    asyncio.run(switch(hass, coordinator, 0).async_turn_on())
    hass.bus.events.clear()

    async_put_racks_out(hass, coordinator)

    assert [p["location"] for p in paints(hass)] == ["Fridge"]
