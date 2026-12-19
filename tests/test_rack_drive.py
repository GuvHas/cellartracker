"""Stage 4B: rack_power hands the racks to the power controller (docs 8.6).

With a board link that drives the racks, rack_power still works out what
each rack is asked for and the shared brightness, gives the link one Want per
rack, and fires no rack event of its own: the controller sends. Without one
(or with no rack board known) nothing changes from 0.0.47.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from cellar_tracker import async_setup
from cellar_tracker.board_power import Want
from cellar_tracker.const import DOMAIN
from cellar_tracker.lighting import LightingOptions
from cellar_tracker.rack_lights import rack_attributes
from cellar_tracker.rack_power import async_setup_rack_power
from cellar_tracker.rack_settings import async_load_lighting
from conftest import FakeCoordinator, ViewHass

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)


class FakeLink:
    """What rack_power reads of board_link.BoardLink."""

    def __init__(self, drivers, reserved=0.0):
        self.drivers = drivers
        self.wants: dict[str, Want] = {}
        self.sends = 0
        self.reserved = reserved
        self.asked_reserved: list[list[str]] = []
        self.ctrl = type("Ctrl", (), {"external_a": 0.0})()
        self.clock = lambda: 5000.0

    def driver(self, location):
        return self.drivers.get(location)

    def want(self, location, want):
        self.wants[location] = want

    def send_due(self, now=None):
        self.sends += 1

    def reserved_for(self, locations):
        self.asked_reserved.append(sorted(locations))
        return self.reserved if locations else 0.0


RACK_LINES = "Rack 1: 14x13\nRack 2: 7x7"
#: Either rack first in the LED racks option (Gustav's review of PR 60).
ORDERS = pytest.mark.parametrize(
    "racks", [RACK_LINES, "Rack 2: 7x7\nRack 1: 14x13"], ids=["rack1-first", "rack2-first"]
)


def make(drivers, *, budget=14.0, reserved=0.0, racks=RACK_LINES):
    coordinator = FakeCoordinator(racks=racks)
    coordinator.lighting_options = LightingOptions(budget_a=budget)
    for rack in coordinator.racks:
        coordinator.data["racks"][rack.location]["grid"] = "U" * rack.cells
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    link = FakeLink(drivers, reserved)
    hass.data["cellar_tracker_board_link"] = link
    asyncio.run(async_setup(hass, {}))
    asyncio.run(async_load_lighting(hass))
    async_setup_rack_power(hass, coordinator)
    return hass, coordinator, link


def call(hass, service, data):
    asyncio.run(hass.services.async_call(DOMAIN, service, data))


def rack_events(hass):
    return [e for e, _ in hass.bus.events if e.startswith("cellartracker_rack_")]


BOARDS = {"Rack 1": "boards", "Rack 2": "boards"}


def test_driven_racks_get_wants_and_no_events():
    hass, _, link = make(BOARDS)
    call(hass, "show_overview", {})
    call(hass, "locate_bottle", {"location": "Rack 2", "bin": "B3", "seconds": 60})
    assert rack_events(hass) == [], "the controller sends, not the blueprint"
    assert set(link.wants) == {"Rack 1", "Rack 2"}
    assert link.sends >= 1
    rack2 = link.wants["Rack 2"]
    assert rack2.locator is not None and rack2.locator.bin == "B3"
    assert 59 <= rack2.locator.until - link.clock() <= 60


def test_the_wants_carry_the_shared_brightness_within_the_budget():
    hass, _, link = make(BOARDS, budget=14.0)
    call(hass, "show_overview", {})
    levels = {loc: w.levels.level for loc, w in link.wants.items()}
    assert levels["Rack 1"] == levels["Rack 2"] < 100, "all amber does not fit 14 A at 100 %"


def test_a_manual_rack_keeps_its_levels_and_its_reservation_is_left_out():
    hass, coordinator, link = make(BOARDS, reserved=3.0)
    call(hass, "show_overview", {})
    before = link.wants["Rack 1"].levels
    from cellar_tracker.rack_lights import set_manual

    set_manual(hass, "Rack 1", True, "test")
    assert link.wants["Rack 1"].manual
    assert link.wants["Rack 1"].levels == before
    assert ["Rack 1"] in link.asked_reserved


def test_the_grid_sensor_says_who_drives_the_rack():
    hass, coordinator, link = make({"Rack 1": "boards", "Rack 2": "events"})
    rack1, rack2 = coordinator.racks
    assert rack_attributes(hass, rack1, "U" * rack1.cells, 0, NOW)["driver"] == "boards"
    assert rack_attributes(hass, rack2, "U" * rack2.cells, 0, NOW)["driver"] == "events"


def test_without_a_driving_link_the_racks_stay_with_the_blueprint():
    hass, coordinator, link = make({})
    call(hass, "show_overview", {})
    assert rack_events(hass), "0.0.47: the paint blueprint is sent events"
    assert link.wants == {}
    rack1 = coordinator.racks[0]
    assert rack_attributes(hass, rack1, "U" * rack1.cells, 0, NOW)["driver"] == "blueprint"


# --- a rack of older boards: the grid sensor shows only what was sent ----------
#
# An older paint blueprint (0.0.47) still paints the grid sensor's picture and
# levels attributes on its own triggers. On a rack the controller sends to
# through events, those attributes are what the controller sent - never what
# was asked - so such a blueprint can only repeat an admitted send.


def legacy_send(hass, link, location, op, actions):
    link.legacy_sink(location, op, actions)


def test_an_older_racks_attributes_wait_for_the_controllers_send():
    from cellar_tracker.board_protocol import Legacy, Levels

    hass, coordinator, link = make({"Rack 1": "boards", "Rack 2": "events"})
    call(hass, "show_overview", {})
    rack2 = coordinator.racks[1]
    attrs = rack_attributes(hass, rack2, "U" * rack2.cells, 0, NOW)
    assert attrs["picture"] == "." * rack2.cells, "nothing sent yet: dark"
    assert (attrs["levels"]["overview"], attrs["levels"]["locate"]) == (1, 1)
    assert link.legacy_sink is not None
    row = "U" * 7 + "." * 42
    sent = Levels(40, 90, (255, 140, 40))
    legacy_send(
        hass, link, "Rack 2", 5, [Legacy("replace_rack_levels", grid=row, levels=sent, op=5)]
    )
    attrs = rack_attributes(hass, rack2, "U" * rack2.cells, 0, NOW)
    assert attrs["picture"] == row
    assert (attrs["levels"]["overview"], attrs["levels"]["locate"]) == (40, 90)
    assert attrs["locator"] is None


def test_an_older_racks_locator_and_levels_follow_the_sends():
    from cellar_tracker.board_protocol import Legacy, Levels

    hass, coordinator, link = make({"Rack 2": "events", "Rack 1": "boards"})
    call(hass, "show_overview", {})
    rack2 = coordinator.racks[1]
    row = "U" * 7 + "." * 42
    first = Levels(40, 90, (255, 140, 40))
    legacy_send(
        hass,
        link,
        "Rack 2",
        5,
        [
            Legacy("replace_rack_levels", grid=row, levels=first, op=5),
            Legacy("light_bin", bin="B3", colour=(0, 0, 0), seconds=60, op=5),
        ],
    )
    before = rack_attributes(hass, rack2, "U" * 49, 0, NOW)
    assert before["locator"]["bin"] == "B3"
    dimmer = Levels(20, 90, (255, 140, 40))
    legacy_send(hass, link, "Rack 2", 6, [Legacy("set_levels", levels=dimmer, op=6)])
    after = rack_attributes(hass, rack2, "U" * 49, 0, NOW)
    assert after["picture"] == row and after["locator"]["bin"] == "B3"
    assert after["levels"]["overview"] == 20
    assert after["levels"]["revision"] != before["levels"]["revision"]


def test_a_board_driven_racks_attributes_are_unchanged():
    hass, coordinator, link = make(BOARDS)
    call(hass, "show_overview", {})
    rack1 = coordinator.racks[0]
    attrs = rack_attributes(hass, rack1, "U" * rack1.cells, 0, NOW)
    assert attrs["picture"] != "." * rack1.cells


def test_an_older_racks_grid_sensor_names_its_newest_send():
    from cellar_tracker.board_protocol import Legacy, Levels

    hass, coordinator, link = make({"Rack 1": "boards", "Rack 2": "events"})
    call(hass, "show_overview", {})
    rack1, rack2 = coordinator.racks
    assert rack_attributes(hass, rack2, "U" * 49, 0, NOW)["send"] is None
    sent = Levels(40, 90, (255, 140, 40))
    link.legacy_sink("Rack 2", 41, [Legacy("replace_rack_levels", grid="." * 49, levels=sent)])
    assert rack_attributes(hass, rack2, "U" * 49, 0, NOW)["send"] == 41
    assert rack_attributes(hass, rack1, "U" * rack1.cells, 0, NOW)["send"] is None


def test_an_unchanged_locator_keeps_its_deadline_across_rebalances(monkeypatch):
    """The wall-clock hold end is turned into the link's clock once per
    locator: the two clocks are sampled a moment apart on every rebalance,
    and a deadline that moved by that moment would read as a new request -
    another numbered Paint on every step until the hold ends."""
    from cellar_tracker import rack_power

    hass, coordinator, link = make(BOARDS)
    call(hass, "show_overview", {})
    call(hass, "locate_bottle", {"location": "Rack 2", "bin": "B3", "seconds": 60})
    first = link.wants["Rack 2"].locator
    assert first is not None and first.until is not None
    base = rack_power.dt_util.utcnow()
    state = hass.data[rack_power._POWER]
    for step, jitter in enumerate((0.0004, 0.0013, 0.0007), start=1):
        link.clock = lambda s=step: 5000.0 + s
        monkeypatch.setattr(
            rack_power.dt_util,
            "utcnow",
            lambda s=step, j=jitter: base + timedelta(seconds=s + j),
        )
        rack_power._rebalance(hass, state, coordinator, settled=False)
        assert link.wants["Rack 2"].locator == first, "same locator, same deadline"
    call(hass, "locate_bottle", {"location": "Rack 2", "bin": "B3", "seconds": 30})
    again = link.wants["Rack 2"].locator
    assert again is not None and again.ident != first.ident
    assert 28 <= again.until - link.clock() <= 30, "a new locator gets its own deadline"


def test_a_rack_without_boards_installed_gets_no_want_and_no_share_of_the_budget():
    """0.0.49: a rack marked "boards not installed" is not handed to the
    controller, and its picture does not dim the others."""
    hass, _, link = make({"Rack 1": "not_installed", "Rack 2": "boards"}, budget=3.0)
    call(hass, "show_overview", {})
    assert set(link.wants) == {"Rack 2"}
    alone = link.wants["Rack 2"].levels.level
    hass2, _, link2 = make(BOARDS, budget=3.0)
    call(hass2, "show_overview", {})
    assert alone > link2.wants["Rack 2"].levels.level, "rack 1 no longer shares the budget"


def test_without_rack_boards_known_a_rack_not_installed_is_left_out_too():
    """Codex review of PR 60: with no rack board ever seen (the 0.0.47 path,
    the paint blueprint sends), the switch still leaves the rack out: no
    rack event for it, no share of the budget, and its grid sensor's driver
    stops the blueprint."""
    from cellar_tracker.rack_installed import set_installed
    from cellar_tracker.rack_power import rack_driver

    hass, coordinator, link = make({}, budget=5.0)
    set_installed(hass, "Rack 1", False)
    hass.bus.events.clear()
    call(hass, "show_overview", {})
    sent = [d for e, d in hass.bus.events if e.startswith("cellartracker_rack_")]
    assert sent and all(d.get("location") != "Rack 1" for d in sent), sent
    assert rack_driver(hass, "Rack 1") == "not_installed"
    assert rack_driver(hass, "Rack 2") == "blueprint"
    rack1, rack2 = coordinator.racks
    assert rack_attributes(hass, rack1, "U" * rack1.cells, 0, NOW)["driver"] == "not_installed"
    alone = rack_attributes(hass, rack2, "U" * rack2.cells, 0, NOW)["levels"]["overview"]
    hass2, coordinator2, _ = make({}, budget=5.0)
    call(hass2, "show_overview", {})
    r2 = coordinator2.racks[1]
    shared = rack_attributes(hass2, r2, "U" * r2.cells, 0, NOW)["levels"]["overview"]
    assert alone > shared, "rack 1 no longer shares the budget"


@ORDERS
@pytest.mark.parametrize("missing", ["Rack 1", "Rack 2"])
def test_with_no_board_known_the_switch_holds_whichever_rack_comes_first(racks, missing):
    """Gustav's review of PR 60: the switch must hold before any board is
    discovered, whichever rack the LED racks option lists first."""
    from cellar_tracker.rack_installed import set_installed
    from cellar_tracker.rack_power import rack_driver

    other = "Rack 2" if missing == "Rack 1" else "Rack 1"
    # A budget the two racks must share, that the other one alone does not.
    budget = 5.0 if missing == "Rack 1" else 20.0
    hass, coordinator, link = make({}, budget=budget, racks=racks)
    set_installed(hass, missing, False)
    hass.bus.events.clear()
    call(hass, "show_overview", {})
    sent = [d for e, d in hass.bus.events if e.startswith("cellartracker_rack_")]
    assert {d.get("location") for d in sent} == {other}, sent
    assert link.wants == {}, "no board known: the blueprint sends, as in 0.0.47"
    assert rack_driver(hass, missing) == "not_installed"
    assert rack_driver(hass, other) == "blueprint"
    by_name = {r.location: r for r in coordinator.racks}
    attrs = rack_attributes(hass, by_name[missing], "U" * by_name[missing].cells, 0, NOW)
    assert attrs["driver"] == "not_installed"
    alone = rack_attributes(hass, by_name[other], "U" * by_name[other].cells, 0, NOW)
    hass2, coordinator2, _ = make({}, budget=budget, racks=racks)
    call(hass2, "show_overview", {})
    r = {x.location: x for x in coordinator2.racks}[other]
    shared = rack_attributes(hass2, r, "U" * r.cells, 0, NOW)
    assert alone["levels"]["overview"] > shared["levels"]["overview"]


@ORDERS
@pytest.mark.parametrize("missing", ["Rack 1", "Rack 2"])
def test_with_boards_known_the_controller_drives_whichever_rack_comes_first(racks, missing):
    other = "Rack 2" if missing == "Rack 1" else "Rack 1"
    hass, _, link = make({missing: "not_installed", other: "boards"}, racks=racks)
    call(hass, "show_overview", {})
    assert rack_events(hass) == [], "the controller sends, not the blueprint"
    assert set(link.wants) == {other}


@ORDERS
def test_who_drives_does_not_hang_on_the_first_rack(racks):
    """_driving_link asked only the first configured rack. The real link
    answers None for every rack or for none, but ownership must not depend
    on the option's order: any rack the link drives means it drives."""
    hass, _, link = make({"Rack 2": "boards"}, racks=racks)
    call(hass, "show_overview", {})
    assert "Rack 2" in link.wants
    assert all(d.get("location") != "Rack 2" for e, d in hass.bus.events
               if e.startswith("cellartracker_rack_"))  # fmt: skip
