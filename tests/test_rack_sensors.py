"""Rack grids as sensors of the integration.

These used to be Jinja templates in a Home Assistant package, fed by a REST
sensor reading the integration's own inventory endpoint back with a
long-lived access token. test_rack_leds_example.py checks the grid against the
drink-window sensors and the ESPHome nodes; this file covers the parts that
are the integration's own: reading the options, computing during the poll,
and the entities.
"""

from __future__ import annotations

import asyncio

import pytest

from cellar_tracker.cellar_data import WineCellarData
from cellar_tracker.config_flow import CellarTrackerOptionsFlowHandler
from cellar_tracker.const import CONF_RACKS, CONF_RACKS_IDLE_OFF, DOMAIN
from cellar_tracker.lighting import LightingOptions
from cellar_tracker.racks import Rack, format_racks, parse_bin, parse_racks
from cellar_tracker.sensor import RackGridSensor, RackOffRackSensor, async_setup_entry
from conftest import ConfigEntry, FakeHass, FakeSession, ViewHass

RACKS = "Wine Rack 1: 13x13 without A5-H9\nWine Rack 2: 7x7"


# --------------------------------------------------------------------------
# Reading the options field
# --------------------------------------------------------------------------
def test_both_racks_are_read():
    one, two = parse_racks(RACKS)
    assert (one.location, one.rows, one.cols) == ("Wine Rack 1", 13, 13)
    assert (two.location, two.rows, two.cols, two.missing) == ("Wine Rack 2", 7, 7, frozenset())


def test_a_range_removes_a_rectangle():
    rack = parse_racks("R: 13x13 without A5-H9")[0]
    assert len(rack.missing) == 8 * 5
    assert not rack.has((0, 4)) and not rack.has((7, 8))
    assert rack.has((0, 3)) and rack.has((8, 4)) and rack.has((0, 9))


def test_a_range_can_be_written_either_way_round():
    assert (
        parse_racks("R: 9x9 without H9-A5")[0].missing
        == parse_racks("R: 9x9 without A5-H9")[0].missing
    )


def test_single_bins_and_ranges_mix():
    rack = parse_racks("R: 4x4 without A1, d-4, B2-C3")[0]
    assert rack.missing == {(0, 0), (3, 3), (1, 1), (1, 2), (2, 1), (2, 2)}


def test_blank_lines_comments_and_spacing_are_forgiven():
    racks = parse_racks("\n  # the cellar\n  Wine Rack 2 :  7 X 7  \n\n")
    assert racks == [Rack("Wine Rack 2", 7, 7)]


def test_a_location_may_contain_a_colon():
    assert parse_racks("Cellar: north wall: 2x3")[0].location == "Cellar: north wall"


def test_nothing_configured_is_no_racks():
    assert parse_racks(None) == []
    assert parse_racks("") == []


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ("Wine Rack 2", "Line 1"),
        ("Wine Rack 2: 7", "Line 1"),
        ("A: 2x2\nB: 0x7", "Line 2"),
        ("A: 27x2", "26 rows"),
        ("A: 16x16", "256 bins"),
        ("A: 2x2\na: 3x3", "listed twice"),
        ("Wine Rack: 2x2\nwine  rack: 3x3", "listed twice"),
        ("A: 2x2 without Z9", "outside"),
        ("A: 2x2 without banana", "not a bin"),
    ],
)
def test_a_bad_line_is_refused_with_its_line_number(text, complaint):
    with pytest.raises(ValueError, match=complaint):
        parse_racks(text)


def test_format_reads_back_to_the_same_racks():
    racks = parse_racks(RACKS)
    assert parse_racks(format_racks(racks)) == racks


@pytest.mark.parametrize(
    ("written", "cell"),
    [("D2", (3, 1)), ("d-2", (3, 1)), ("D 2", (3, 1)), ("D02", (3, 1)), ("A0", None), ("7", None),
     ("d_2", (3, 1)), ("A1B", None), ("12A", None), ("AA", None), ("A1000", None),
     ("A" + "9" * 30, None), ("A0000013", (0, 12))],
)
def test_bins_are_read_the_way_people_write_them(written, cell):
    assert parse_bin(written) == cell


# --------------------------------------------------------------------------
# The options flow
# --------------------------------------------------------------------------
def options_flow(options=None) -> CellarTrackerOptionsFlowHandler:
    flow = CellarTrackerOptionsFlowHandler()
    flow.config_entry = ConfigEntry(data={"username": "a", "password": "b"}, options=options or {})
    return flow


def submit(flow, racks):
    user_input = {"scan_interval": 21600, "currency": "USD"}
    if racks is not None:
        user_input[CONF_RACKS] = racks
    return asyncio.run(flow.async_step_init(user_input))


def test_valid_racks_are_saved_as_typed():
    result = submit(options_flow(), RACKS)
    assert result["type"] == "create_entry"
    assert result["data"][CONF_RACKS] == RACKS


def test_leaving_the_field_empty_is_fine():
    assert submit(options_flow(), None)["type"] == "create_entry"


def test_invalid_racks_are_refused_with_the_reason():
    result = submit(options_flow(), "Wine Rack 1: 13x13\nWine Rack 2: 7")
    assert result["type"] == "form"
    assert result["errors"] == {CONF_RACKS: "invalid_racks"}
    assert "Line 2" in result["description_placeholders"]["racks_problem"]


def test_a_refused_submit_keeps_what_was_typed():
    typed = "Wine Rack 1: 13x13\nWine Rack 2: 7"
    result = submit(options_flow({CONF_RACKS: "old"}), typed)
    (key,) = [k for k in result["data_schema"].schema if k == CONF_RACKS]
    assert key.description == {"suggested_value": typed}


def test_the_form_shows_the_saved_racks():
    result = asyncio.run(options_flow({CONF_RACKS: RACKS}).async_step_init(None))
    (key,) = [k for k in result["data_schema"].schema if k == CONF_RACKS]
    assert key.description == {"suggested_value": RACKS}


# --------------------------------------------------------------------------
# Computed with the poll
# --------------------------------------------------------------------------
EXPORT = (
    "iWine\tWine\tValuation\tLocation\tBin\tBeginConsume\tEndConsume\n"
    "1\tBarolo\t40\tWine Rack 2\tA1\t2020\t2040\n"
    "2\tRioja\t20\tWine Rack 2\tA1\t2000\t2010\n"
    "3\tChablis\t30\tWine Rack 1\tA7\t2020\t2040\n"
    "4\tMosel\t10\tWine Rack 1\tM13\t2030\t2040\n"
    "5\tCava\t10\tFridge\tA1\t\t\n"
)


def poll(options):
    hass = FakeHass()
    hass.session = FakeSession(text=EXPORT)
    coordinator = WineCellarData(
        hass, ConfigEntry(data={"username": "a", "password": "b"}, options=options)
    )
    coordinator._current_year = lambda: 2026
    return coordinator, asyncio.run(coordinator._async_update_data())


def test_each_rack_gets_its_grid_and_off_rack_count():
    _, data = poll({CONF_RACKS: RACKS})
    one, two = data["racks"]["Wine Rack 1"], data["racks"]["Wine Rack 2"]

    # Past beats ready in a shared bin; the fridge bottle lights nothing.
    assert two["grid"] == "P" + "." * 48
    assert two["off_rack"] == 0

    # A7 is in the U's opening: dark, and counted.
    assert one["grid"] == "." * 168 + "A"
    assert one["off_rack"] == 1
    assert one["off_rack_bottles"] == [{"wine": "Chablis", "vintage": None, "bin": "A7"}]
    assert two["off_rack_bottles"] == []


def test_a_rack_line_finds_its_bottles_whatever_the_case_and_spacing():
    """The rack line is typed by hand; CellarTracker's Location is not.
    Reported 2026-10-27: a rack named one way, its bottles filed another, and
    the grid stayed dark with nothing counted off the rack either."""
    _, exact = poll({CONF_RACKS: RACKS})
    _, loose = poll({CONF_RACKS: RACKS.replace("Wine Rack 2", "wine  RACK 2")})
    assert loose["racks"]["wine  RACK 2"] == exact["racks"]["Wine Rack 2"]


def test_a_differently_worded_rack_still_finds_nothing():
    _, data = poll({CONF_RACKS: RACKS.replace("Wine Rack 2", "Wine Rack Two")})
    assert data["racks"]["Wine Rack Two"] == {
        "grid": "." * 49,
        "off_rack": 0,
        "off_rack_bottles": [],
    }


def test_no_racks_means_an_empty_mapping():
    _, data = poll({})
    assert data["racks"] == {}


def test_racks_that_no_longer_parse_do_not_break_the_poll(caplog):
    coordinator, data = poll({CONF_RACKS: "nonsense"})
    assert coordinator.racks == []
    assert data["racks"] == {}
    assert data["total_bottles"] == 5
    assert "rack configuration" in caplog.text


# --------------------------------------------------------------------------
# The entities
# --------------------------------------------------------------------------
class _Coordinator:
    currency = "USD"
    last_success = None
    racks_idle_off = 0
    lighting_options = LightingOptions()

    def __init__(self, racks, data):
        self.racks = racks
        self.data = data


def build(racks, data):
    entry = ConfigEntry(entry_id="e1", data={"username": "alice", "password": "x"})
    entry.runtime_data = _Coordinator(racks, data)
    added: list = []
    asyncio.run(
        async_setup_entry(ViewHass({DOMAIN: {"e1": entry.runtime_data}}), entry, added.extend)
    )
    return [s for s in added if isinstance(s, RackGridSensor | RackOffRackSensor)]


DATA = {
    "total_bottles": 1,
    "total_value": 0.0,
    "bottles": [],
    "ready_to_drink": 0,
    "past_drink_window": 1,
    "racks": {"Wine Rack 2": {"grid": "P" + "." * 48, "off_rack": 2}},
}


def test_no_racks_no_rack_entities():
    assert build([], DATA) == []


def test_two_entities_per_rack():
    grid, off = build([Rack("Wine Rack 2", 7, 7)], DATA)
    assert isinstance(grid, RackGridSensor) and isinstance(off, RackOffRackSensor)
    assert grid.native_value == "P" + "." * 48
    assert off.native_value == 2


def test_the_rack_name_reaches_the_translated_entity_name():
    for sensor in build([Rack("Wine Rack 2", 7, 7)], DATA):
        assert sensor.translation_placeholders == {"rack": "Wine Rack 2"}


def test_the_grid_says_which_rack_it_describes():
    grid, _ = build([Rack("Wine Rack 2", 7, 7)], DATA)
    assert grid.extra_state_attributes == {"location": "Wine Rack 2", "rows": 7, "columns": 7}


def test_off_the_rack_says_which_bottles():
    """Asked for 2026-10-27: a count alone leaves the cellar to be searched."""
    off_bottles = [
        {"wine": "Chablis", "vintage": 2021, "bin": "A7"},
        {"wine": "Mosel", "vintage": None, "bin": ""},
    ]
    data = {
        **DATA,
        "racks": {"Wine Rack 2": {**DATA["racks"]["Wine Rack 2"], "off_rack_bottles": off_bottles}},
    }
    _, off = build([Rack("Wine Rack 2", 7, 7)], data)
    assert off.extra_state_attributes == {"bottles": off_bottles}


def test_a_long_off_the_rack_list_is_cut_and_says_by_how_much():
    many = [{"wine": f"W{i:03}", "vintage": None, "bin": "Z9"} for i in range(30)]
    data = {
        **DATA,
        "racks": {"Wine Rack 2": {**DATA["racks"]["Wine Rack 2"], "off_rack_bottles": many}},
    }
    _, off = build([Rack("Wine Rack 2", 7, 7)], data)
    assert off.extra_state_attributes == {"bottles": many[:25], "not_listed": 5}


def test_the_off_the_rack_list_stays_out_of_the_recorder():
    _, off = build([Rack("Wine Rack 2", 7, 7)], DATA)
    assert "bottles" in off._unrecorded_attributes
    assert off.extra_state_attributes == {"bottles": []}


def test_off_the_rack_bottles_are_sorted_by_bin():
    """In rack order, A7 before A14, then the bins that are not bins."""
    export = EXPORT + (
        "6\tAlbarino\t10\tWine Rack 1\tA14\t\t\n"
        "7\tBadly\t10\tWine Rack 1\tshelf\t\t\n"
        "8\tCorvina\t10\tWine Rack 1\tA6\t\t\n"
    )
    hass = FakeHass()
    hass.session = FakeSession(text=export)
    coordinator = WineCellarData(
        hass, ConfigEntry(data={"username": "a", "password": "b"}, options={CONF_RACKS: RACKS})
    )
    coordinator._current_year = lambda: 2026
    data = asyncio.run(coordinator._async_update_data())
    assert [b["bin"] for b in data["racks"]["Wine Rack 1"]["off_rack_bottles"]] == [
        "A6",
        "A7",
        "A14",
        "shelf",
    ]


def test_the_grid_says_what_the_racks_are_showing():
    """The paint automation reads it before a background repaint."""
    from cellar_tracker.rack_lights import set_showing

    grid, _ = build([Rack("Wine Rack 2", 7, 7)], DATA)
    grid.hass = ViewHass({})
    asyncio.run(grid.async_added_to_hass())
    assert grid.extra_state_attributes["showing"] == "overview"

    set_showing(grid.hass, "off")
    assert grid.state_writes == 1, "the change was not written"
    assert grid.extra_state_attributes["showing"] == "off"

    set_showing(grid.hass, "off")
    assert grid.state_writes == 1, "an unchanged state was written again"

    for remove in grid.removers:
        remove()
    set_showing(grid.hass, "highlight")
    assert grid.state_writes == 1, "still listening after removal"


def test_the_grid_carries_the_highlight_it_sent_and_keeps_it_out_of_history():
    from cellar_tracker.rack_lights import set_showing

    grid, _ = build([Rack("Wine Rack 2", 7, 7)], DATA)
    grid.hass = ViewHass({})
    asyncio.run(grid.async_added_to_hass())
    assert grid.extra_state_attributes["highlight_grid"] is None
    assert "highlight_grid" in grid._unrecorded_attributes

    picture = "R" + "." * 48
    set_showing(grid.hass, "highlight", {"Wine Rack 2": picture})
    assert grid.extra_state_attributes["highlight_grid"] == picture
    writes = grid.state_writes

    # A second search while one is showing is still news to the automation.
    set_showing(grid.hass, "highlight", {"Wine Rack 2": "." * 49})
    assert grid.state_writes == writes + 1

    set_showing(grid.hass, "off")
    assert grid.extra_state_attributes["highlight_grid"] is None


def test_sleepy_racks_say_they_start_dark():
    grid, _ = build([Rack("Wine Rack 2", 7, 7)], DATA)
    grid.coordinator.racks_idle_off = 120
    grid.hass = ViewHass({})
    assert grid.extra_state_attributes["showing"] == "off"


def test_the_idle_time_is_an_option_and_defaults_to_never():
    import voluptuous as vol

    schema = asyncio.run(options_flow().async_step_init(None))["data_schema"]
    (key,) = [k for k in schema.schema if k == CONF_RACKS_IDLE_OFF]
    assert key.default() == 0
    assert schema({CONF_RACKS_IDLE_OFF: "120"})[CONF_RACKS_IDLE_OFF] == 120
    for wrong in (-1, 3601):
        with pytest.raises(vol.Invalid):
            schema({CONF_RACKS_IDLE_OFF: wrong})


def test_the_saved_idle_time_is_offered_again():
    schema = asyncio.run(options_flow({CONF_RACKS_IDLE_OFF: 120}).async_step_init(None))[
        "data_schema"
    ]
    (key,) = [k for k in schema.schema if k == CONF_RACKS_IDLE_OFF]
    assert key.default() == 120


def test_unknown_until_a_poll_has_seen_the_rack():
    """A rack added in the options has no state until the reload's poll."""
    for data in (None, {**DATA, "racks": {}}, {k: v for k, v in DATA.items() if k != "racks"}):
        grid, off = build([Rack("Wine Rack 2", 7, 7)], data)
        assert grid.native_value is None
        assert off.native_value is None


def test_unique_ids_follow_the_location_not_the_order():
    first = {s.unique_id for s in build([Rack("A", 1, 1), Rack("B", 1, 1)], None)}
    second = {s.unique_id for s in build([Rack("B", 1, 1), Rack("A", 1, 1)], None)}
    assert first == second


@pytest.mark.parametrize(
    "locations",
    [("Wine Rack 1", "Wine-Rack-1"), ("Wine Rack 1", "wine rack 1 "), ("酒架", "葡萄酒")],
)
def test_locations_that_slug_alike_still_get_distinct_ids(locations):
    """Home Assistant drops an entity whose unique id is already taken."""
    racks = [Rack(location, 1, 1) for location in locations]
    ids = [s.unique_id for s in build(racks, None)]
    assert len(set(ids)) == len(ids)
