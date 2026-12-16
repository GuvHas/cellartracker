"""A board that comes back gets the picture the rack should show now.

These run the real integration (its actions, its grid sensor's attributes and
the events it fires) into the real paint automation, executed by
tests/blueprint_runner.py, and on to a model of each board that keeps what the
actions leave on it: its cells, its locator and its manual flag. A board that
reboots forgets all three, as the firmware does.

The October fix for a board coming back waited five seconds and then sent the
picture it had worked out before the wait, in an automation in `restart` mode.
A locate in those five seconds cancelled the repaint: the board that had
rebooted got the locator and nothing under it, and went dark when the hold ran
out.
"""

from __future__ import annotations

import asyncio
import pathlib
from dataclasses import dataclass, field
from typing import Any

import pytest

pytest.importorskip("jinja2")

from blueprint_runner import Call, Runner, World, load_blueprint  # noqa: E402

from cellar_tracker import async_setup  # noqa: E402
from cellar_tracker.const import DOMAIN  # noqa: E402
from cellar_tracker.rack_lights import rack_attributes  # noqa: E402
from conftest import FakeCoordinator, ViewHass  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PAINT = load_blueprint(REPO_ROOT / "blueprints/automation/cellar_tracker/wine_rack_paint.yaml")

LOCATION = "Rack 1"
GRID_SENSOR = "sensor.rack_1_grid"
SYNC_SENSOR = "sensor.cellartracker_last_synchronised"
NODES = ("winerack1aled", "winerack1bled")
LIGHTS = ("light.wine_rack_1a_row_a", "light.wine_rack_1b_row_h")
CELLS = 14 * 13

BOTTLES = [
    {
        "unique_bottle_id": "u1",
        "iWine": "1",
        "Wine": "Barolo",
        "Vintage": "2016",
        "Location": LOCATION,
        "Bin": "A1",
        "BeginConsume": "2020",
        "EndConsume": "2040",
    },
    {
        "unique_bottle_id": "u2",
        "iWine": "2",
        "Wine": "Rioja",
        "Vintage": "2010",
        "Location": LOCATION,
        "Bin": "H2",
        "BeginConsume": "2010",
        "EndConsume": "2020",
    },
    {
        "unique_bottle_id": "u3",
        "iWine": "3",
        "Wine": "Port",
        "Vintage": "2015",
        "Location": LOCATION,
        "Bin": "N13",
        "BeginConsume": "2030",
        "EndConsume": "2050",
    },
]


@dataclass
class BoardModel:
    """What the firmware's actions leave on one board."""

    cells: str | None = None
    locator: str | None = None
    # The locator's colour as light_bin was sent it; (0, 0, 0) is the board's own.
    locator_rgb: tuple[int, int, int] | None = None
    manual: bool = False
    # What set_levels and the *_levels picture actions left; None before any.
    levels: tuple[int, ...] | None = None
    log: list[str] = field(default_factory=list)

    def receive(self, action: str, data: dict[str, Any]) -> None:
        keys = ("level", "locate_level", "ambient_r", "ambient_g", "ambient_b")
        if action.endswith("_levels"):
            self.levels = tuple(int(data[k]) for k in keys)
            # The picture actions with levels are logged as the picture
            # action: the levels come with it, in the same call.
            action = action.removesuffix("_levels")
            if action == "set":
                action = "set_levels"
        self.log.append(action)
        if action == "light_rack":
            self.cells = data["grid"]
        elif action == "replace_rack":
            self.cells, self.locator, self.manual = data["grid"], None, False
        elif action == "light_bin":
            self.locator, self.manual = data["bin_id"], False
            self.locator_rgb = (int(data["r"]), int(data["g"]), int(data["b"]))
        elif action == "clear_all":
            self.cells, self.locator, self.manual = "." * CELLS, None, False
        elif action == "set_manual_control":
            self.manual = bool(data["manual"])

    def reboot(self) -> None:
        self.cells, self.locator, self.manual, self.levels = None, None, False, None


class Cellar:
    """The integration, its grid sensor, the paint automation and two boards."""

    def __init__(self, *, idle_off: int = 0, power: bool = False):
        self.world = World()
        self.boards = {node: BoardModel() for node in NODES}
        coordinator = FakeCoordinator(
            bottles=BOTTLES, year=2026, racks=f"{LOCATION}: 14x13", idle_off=idle_off
        )
        self.coordinator = coordinator
        self.hass = ViewHass({DOMAIN: {"a": coordinator}})
        asyncio.run(async_setup(self.hass, {}))
        self.world.set(SYNC_SENSOR, "2026-12-15T12:00:00+00:00")
        for node, light in zip(NODES, LIGHTS, strict=True):
            self.world.add_board(node, light)
        self.world.on_call = self._deliver
        self.automation = Runner(
            self.world,
            PAINT,
            {
                "grid_sensor": GRID_SENSOR,
                "sync_sensor": SYNC_SENSOR,
                "nodes": ", ".join(NODES),
                "board_lights": list(LIGHTS),
            },
        )
        self._seen = 0
        if power:
            # The shared power budget, which sends every automatic paint.
            from cellar_tracker.rack_power import async_setup_rack_power

            async_setup_rack_power(self.hass, coordinator)
        self.publish()

    @property
    def overview(self) -> str:
        return self.coordinator.data["racks"][LOCATION]["grid"]

    def _deliver(self, call: Call) -> None:
        service = call.action.removeprefix("esphome.")
        node = next(n for n in NODES if service.startswith(n + "_"))
        self.boards[node].receive(service.removeprefix(node + "_"), call.data)

    def publish(self) -> None:
        """The grid sensor, as Home Assistant would show it now."""
        rack = self.coordinator.racks[0]
        self.world.set(
            GRID_SENSOR,
            self.overview,
            location=rack.location,
            rows=rack.rows,
            columns=rack.cols,
            **rack_attributes(
                self.hass, rack, self.overview, self.coordinator.racks_idle_off, self.world.utcnow()
            ),
        )

    async def act(self, service: str, data: dict[str, Any] | None = None) -> None:
        """Call one of the integration's actions, and deliver what it fired."""
        await self.hass.services.async_call(DOMAIN, service, data or {})
        await self.deliver_events()

    async def deliver_events(self) -> None:
        self.publish()
        fired = self.hass.bus.events[self._seen :]
        self._seen = len(self.hass.bus.events)
        for event_type, data in fired:
            if event_type.startswith("cellartracker_rack_"):
                await self.automation.event(event_type, data)

    async def reboot(
        self, node: str, *, back_after: float, accepts_after: float = 0.0, keeps_state: bool = False
    ) -> None:
        """A board drops off and comes back `back_after` seconds later.

        keeps_state: only its connection dropped; it did not restart, so it
        still has what it was showing (and its manual flag)."""
        board = self.world.boards[node]
        if not keeps_state:
            self.boards[node].reboot()
        self.world.board_available(node, False)
        await self.automation.state_change(board.light, "on", "unavailable")
        await self.world.advance(back_after)
        board.accepts_from = self.world.now + accepts_after
        self.world.board_available(node, True)
        await self.automation.state_change(board.light, "unavailable", "off")

    async def finish(self, seconds: float = 60) -> None:
        await self.world.advance(seconds)
        await self.automation.settle()


def scenario(steps, *, power: bool = False):
    import types

    import cellar_tracker.rack_power as rack_power
    import cellar_tracker.services as services

    cellar = Cellar(power=power)
    real = services.dt_util
    real_power = rack_power.dt_util
    # The integration's clock is the world's, so a locator's "until" and the
    # automation's "now" agree.
    services.dt_util = types.SimpleNamespace(utcnow=cellar.world.utcnow)
    rack_power.dt_util = services.dt_util

    async def go():
        await steps(cellar)
        await cellar.finish()
        return cellar

    try:
        return asyncio.run(go())
    finally:
        services.dt_util = real
        rack_power.dt_util = real_power


# =============================================================================


def test_a_board_that_comes_back_gets_the_overview():
    async def steps(c: Cellar):
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    assert c.boards["winerack1bled"].cells == c.overview


def test_a_locate_during_the_reconnect_wait_leaves_the_board_with_a_picture_under_it():
    """The October race: the locate cancelled the repaint."""

    async def steps(c: Cellar):
        await c.reboot("winerack1bled", back_after=10)
        await c.world.advance(1)
        await c.act("locate_bottle", {"location": LOCATION, "bin": "H2", "seconds": 120})

    c = scenario(steps)
    board = c.boards["winerack1bled"]
    assert board.locator == "H2"
    assert board.cells == c.overview, "nothing to come back to when the hold runs out"


def test_a_board_that_comes_back_gets_the_locator_in_its_colour():
    """Gustav's re-review of 78140eb: H2 located in blue, 1B reboots."""

    async def steps(c: Cellar):
        await c.act(
            "locate_bottle",
            {"location": LOCATION, "bin": "H2", "seconds": 120, "colour": [0, 0, 255]},
        )
        await c.automation.settle()
        assert c.boards["winerack1bled"].locator_rgb == (0, 0, 255)
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    board = c.boards["winerack1bled"]
    assert board.locator == "H2"
    assert board.locator_rgb == (0, 0, 255)


def test_a_highlight_during_the_reconnect_wait_is_what_the_board_shows():
    async def steps(c: Cellar):
        await c.reboot("winerack1bled", back_after=10)
        await c.world.advance(1)
        await c.act("highlight_bottles", {"bottles": ["u2"]})

    c = scenario(steps)
    for node in NODES:
        assert c.boards[node].cells is not None
        assert c.boards[node].cells != c.overview, f"{node} kept the overview"
        assert c.boards[node].cells == c.world.attr(GRID_SENSOR, "picture")


def test_a_newer_request_is_never_overwritten_by_an_older_one():
    """A highlight, then the overview, while the board is still coming back:
    whatever runs last, the board ends on the overview."""

    async def steps(c: Cellar):
        await c.reboot("winerack1bled", back_after=10)
        await c.act("highlight_bottles", {"bottles": ["u2"]})
        await c.world.advance(1)
        await c.act("show_overview")

    c = scenario(steps)
    for node in NODES:
        assert c.boards[node].cells == c.overview, node


def test_both_boards_coming_back_together_both_get_the_picture():
    async def steps(c: Cellar):
        for node in NODES:
            c.boards[node].reboot()
            c.world.board_available(node, False)
        await c.world.advance(5)
        for node, light in zip(NODES, LIGHTS, strict=True):
            c.world.board_available(node, True)
            await c.automation.state_change(light, "unavailable", "off")
        await c.act("locate_bottle", {"location": LOCATION, "bin": "A1", "seconds": 0})

    c = scenario(steps)
    for node in NODES:
        assert c.boards[node].cells == c.overview, node
        assert c.boards[node].locator == "A1", node


def test_a_board_that_cannot_take_actions_yet_still_gets_its_picture():
    """Available in Home Assistant, but its API refuses calls for a while."""

    async def steps(c: Cellar):
        await c.reboot("winerack1bled", back_after=10, accepts_after=6)

    c = scenario(steps)
    assert c.boards["winerack1bled"].cells == c.overview


def test_a_board_still_offline_when_home_assistant_starts_is_painted_when_it_appears():
    async def steps(c: Cellar):
        c.world.board_available("winerack1bled", False)
        await c.automation.homeassistant_start()
        await c.world.advance(30)
        c.world.board_available("winerack1bled", True)
        await c.automation.state_change(LIGHTS[1], "unavailable", "off")

    c = scenario(steps)
    for node in NODES:
        assert c.boards[node].cells == c.overview, node


def test_a_locator_running_when_the_board_rebooted_is_put_back_with_its_time_left():
    async def steps(c: Cellar):
        await c.act("locate_bottle", {"location": LOCATION, "bin": "H2", "seconds": 120})
        await c.world.advance(20)
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    board = c.boards["winerack1bled"]
    assert board.locator == "H2"
    sends = [x for x in c.world.calls if x.action.endswith("1bled_light_bin") and x.delivered]
    assert 60 < sends[-1].data["seconds"] < 100


def test_an_expired_locator_is_not_put_back():
    async def steps(c: Cellar):
        await c.act("locate_bottle", {"location": LOCATION, "bin": "H2", "seconds": 30})
        await c.world.advance(60)
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    assert c.boards["winerack1bled"].locator is None
    assert c.boards["winerack1bled"].cells == c.overview


def test_a_board_back_during_a_highlight_gets_the_highlight():
    async def steps(c: Cellar):
        await c.act("highlight_bottles", {"bottles": ["u2"]})
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    assert c.boards["winerack1bled"].cells == c.boards["winerack1aled"].cells
    assert c.boards["winerack1bled"].cells != c.overview


def test_a_board_back_while_the_racks_are_dark_stays_dark():
    async def steps(c: Cellar):
        c.coordinator.racks_idle_off = 120
        await c.act("show_overview")
        await c.world.advance(1)
        # The idle timer runs out.
        go_dark = [t for t in c.hass.later if not t[2]][-1][1]
        go_dark(None)
        await c.deliver_events()
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    assert c.boards["winerack1bled"].cells in (None, "." * CELLS)
    assert c.boards["winerack1aled"].cells == "." * CELLS


def test_a_healthy_board_is_not_disturbed_by_its_neighbours_recovery():
    """Recovery goes to every board on the rack (Home Assistant does not say
    which node a light belongs to), so what it sends must leave a board that
    never rebooted exactly as it was: while a locator runs, light_rack keeps
    it, and nothing that clears or replaces is sent."""

    async def steps(c: Cellar):
        await c.act("locate_bottle", {"location": LOCATION, "bin": "A1", "seconds": 0})
        c.before = len(c.boards["winerack1aled"].log)
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    extra = c.boards["winerack1aled"].log[c.before :]
    assert c.boards["winerack1aled"].locator == "A1"
    assert not {"replace_rack", "clear_all"} & set(extra)


def test_a_reconnect_repaints_only_the_board_that_came_back():
    """Checked after both recovery passes (2 s and 10 s) have run."""

    async def steps(c: Cellar):
        await c.act("show_overview")
        c.before = len(c.boards["winerack1aled"].log)
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    assert c.boards["winerack1aled"].log[c.before :] == []
    assert c.boards["winerack1bled"].cells == c.overview


def test_home_assistant_starting_repaints_every_board():
    async def steps(c: Cellar):
        await c.automation.homeassistant_start()

    c = scenario(steps)
    for node in NODES:
        assert c.boards[node].cells == c.overview, node


# =============================================================================
# Manual control
# =============================================================================


def manual_switch(c: Cellar):
    from cellar_tracker.switch import RackManualControlSwitch

    switch = RackManualControlSwitch(c.coordinator, {}, "a", c.coordinator.racks[0])
    switch.hass = c.hass
    return switch


def manual_scenario(steps, *, power: bool = False):
    def wrapped(c: Cellar):
        async def go():
            c.switch = manual_switch(c)
            await c.act("show_overview")
            await c.switch.async_turn_on()
            await c.deliver_events()
            await steps(c)

        return go()

    return scenario(wrapped, power=power)


def test_turning_manual_control_on_tells_every_board_and_sends_no_picture():
    async def steps(c: Cellar):
        pass

    c = manual_scenario(steps)
    assert c.switch.is_on
    for node in NODES:
        assert c.boards[node].manual, node
        assert c.boards[node].log[-1] == "set_manual_control"


def test_under_manual_control_a_sync_and_a_grid_change_send_nothing():
    async def steps(c: Cellar):
        c.sent_before = len(c.world.calls)
        await c.automation.state_change(SYNC_SENSOR, "before", "after")
        await c.automation.state_change(GRID_SENSOR, "before", "after")

    c = manual_scenario(steps)
    assert c.world.calls[c.sent_before :] == []
    assert all(c.boards[node].manual for node in NODES)


def test_under_manual_control_a_board_that_comes_back_is_only_told_it_is_manual():
    async def steps(c: Cellar):
        c.sent_before = len(c.world.calls)
        await c.reboot("winerack1bled", back_after=10)

    c = manual_scenario(steps)
    sent = {x.action.split("_", 1)[1] for x in c.world.calls[c.sent_before :] if x.delivered}
    assert sent == {"set_manual_control"}
    assert c.boards["winerack1bled"].manual
    assert c.boards["winerack1bled"].cells is None, "a picture would overwrite rows set by hand"


def test_under_manual_control_the_idle_timer_and_a_door_leave_the_rack_alone():
    async def steps(c: Cellar):
        c.coordinator.racks_idle_off = 120
        c.sent_before = len(c.world.calls)
        await c.act("show_overview", {"only_if_dark": True})
        for timer in [t for t in c.hass.later if not t[2]]:
            timer[1](None)
        await c.deliver_events()

    c = manual_scenario(steps)
    assert [x for x in c.world.calls[c.sent_before :] if x.delivered] == []
    assert c.switch.is_on


def test_a_dashboard_search_returns_the_rack_to_automatic_and_shows_the_search():
    async def steps(c: Cellar):
        await c.act("highlight_bottles", {"bottles": ["u2"]})

    c = manual_scenario(steps)
    assert not c.switch.is_on
    assert c.switch.extra_state_attributes["changed_by"] == "dashboard search"
    for node in NODES:
        board = c.boards[node]
        assert not board.manual, node
        assert board.cells == c.world.attr(GRID_SENSOR, "picture") != c.overview
        assert board.log[-1] == "replace_rack"


def test_a_dashboard_locate_returns_the_rack_to_automatic_over_the_latest_picture():
    """Background repaints were held back under manual control, so the locate
    stores the current picture first, for when its hold runs out."""

    async def steps(c: Cellar):
        c.coordinator.data["racks"][LOCATION]["grid"] = "A" * CELLS  # a sync moved bottles
        await c.automation.state_change(GRID_SENSOR, "before", "after")
        await c.act("locate_bottle", {"location": LOCATION, "bin": "H2", "seconds": 120})

    c = manual_scenario(steps)
    assert not c.switch.is_on
    assert c.switch.extra_state_attributes["changed_by"] == "dashboard locate"
    for node in NODES:
        board = c.boards[node]
        assert not board.manual
        assert board.locator == "H2"
        assert board.cells == "A" * CELLS
        assert board.log[-2:] == ["light_rack", "light_bin"]


def test_the_dashboards_overview_button_returns_the_rack_to_automatic():
    async def steps(c: Cellar):
        await c.act("show_overview")

    c = manual_scenario(steps)
    assert not c.switch.is_on
    assert c.switch.extra_state_attributes["changed_by"] == "dashboard overview"
    assert all(c.boards[n].cells == c.overview and not c.boards[n].manual for n in NODES)


def test_switching_manual_control_off_by_hand_repaints_the_latest_picture():
    async def steps(c: Cellar):
        c.coordinator.data["racks"][LOCATION]["grid"] = "U" * CELLS
        await c.switch.async_turn_off()
        await c.deliver_events()

    c = manual_scenario(steps)
    assert c.switch.extra_state_attributes["changed_by"] == "switched by hand"
    for node in NODES:
        assert c.boards[node].cells == "U" * CELLS
        assert not c.boards[node].manual
        assert c.boards[node].log[-1] == "replace_rack"


def test_a_request_from_before_manual_control_is_not_sent_after_it():
    """A highlight fired just before the switch went on must not paint over
    the rows set by hand once it lands."""

    async def steps(c: Cellar):
        pass

    def wrapped(c: Cellar):
        async def go():
            c.switch = manual_switch(c)
            await c.hass.services.async_call(DOMAIN, "highlight_bottles", {"bottles": ["u2"]})
            await c.switch.async_turn_on()
            await c.deliver_events()

        return go()

    c = scenario(wrapped)
    sent = [x.action.split("_", 1)[1] for x in c.world.calls if x.delivered]
    assert "replace_rack" not in sent
    assert all(c.boards[n].manual for n in NODES)


# =============================================================================
# Codex review on PR 52
# =============================================================================


def test_a_board_that_missed_the_return_to_automatic_is_put_back_in_automatic():
    """The board lost Home Assistant without restarting, and manual control was
    switched off while it was away: it never heard. Coming back, it must leave
    manual control too, or it ignores every picture from then on."""

    async def steps(c: Cellar):
        node = "winerack1bled"
        board = c.world.boards[node]
        c.world.board_available(node, False)
        await c.automation.state_change(board.light, "on", "unavailable")
        c.coordinator.data["racks"][LOCATION]["grid"] = "U" * CELLS
        await c.switch.async_turn_off()
        await c.deliver_events()
        assert c.boards[node].manual, "the board was away and should have missed it"
        await c.world.advance(10)
        c.world.board_available(node, True)
        await c.automation.state_change(board.light, "unavailable", "off")

    c = manual_scenario(steps)
    for node in NODES:
        assert not c.boards[node].manual, node
        assert c.boards[node].cells == "U" * CELLS, node


def test_a_locate_right_after_a_search_keeps_the_search_under_the_locator():
    """The locate makes the search's request stale before a board got it, so
    the locate itself has to carry the picture that goes under the bin."""

    async def steps(c: Cellar):
        await c.act("show_overview")
        await c.hass.services.async_call(DOMAIN, "highlight_bottles", {"bottles": ["u2"]})
        await c.hass.services.async_call(
            DOMAIN, "locate_bottle", {"location": LOCATION, "bin": "H2", "seconds": 30}
        )
        await c.deliver_events()

    c = scenario(steps)
    wanted = c.world.attr(GRID_SENSOR, "picture")
    assert wanted != c.overview
    for node in NODES:
        assert c.boards[node].locator == "H2", node
        assert c.boards[node].cells == wanted, f"{node} would fall back to the overview"


# =============================================================================
# Gustav's review of 0.0.41: calls that take time, so parallel runs interleave
# =============================================================================


def test_a_locate_overtaken_by_a_search_does_not_light_its_bin_afterwards():
    async def steps(c: Cellar):
        await c.act("show_overview")
        c.world.call_latency = 0.5
        await c.act("locate_bottle", {"location": LOCATION, "bin": "A1", "seconds": 0})
        # The locate's run is waiting on its first call when the search lands.
        await c.act("highlight_bottles", {"bottles": ["u2"]})

    c = scenario(steps)
    wanted = c.world.attr(GRID_SENSOR, "picture")
    for node in NODES:
        assert c.boards[node].locator is None, f"{node} lit a stale locator"
        assert c.boards[node].cells == wanted, node


def test_a_background_repaint_overtaken_by_a_search_does_not_finish_with_the_overview():
    async def steps(c: Cellar):
        await c.act("show_overview")
        # 1A is slow to answer the repaint; the search's calls are quick.
        c.world.call_latency = lambda call: 2.0 if call.action.endswith("1aled_light_rack") else 0
        await c.automation.state_change(SYNC_SENSOR, "before", "after")
        # The repaint has sent 1A the overview and is waiting on that call.
        await c.act("highlight_bottles", {"bottles": ["u2"]})

    c = scenario(steps)
    wanted = c.world.attr(GRID_SENSOR, "picture")
    assert wanted != c.overview
    for node in NODES:
        assert c.boards[node].cells == wanted, f"{node} was given the old overview"


def test_lights_that_do_not_line_up_with_the_nodes_repaint_every_board():
    """With one light for two boards there is no telling which board came
    back, so every board is sent the picture, as before 0.0.41."""

    async def steps(c: Cellar):
        c.automation = Runner(
            c.world,
            PAINT,
            {
                "grid_sensor": GRID_SENSOR,
                "sync_sensor": SYNC_SENSOR,
                "nodes": ", ".join(NODES),
                "board_lights": [LIGHTS[1]],
            },
        )
        await c.act("show_overview")
        c.before = len(c.boards["winerack1aled"].log)
        await c.reboot("winerack1bled", back_after=10)

    c = scenario(steps)
    assert "replace_rack" in c.boards["winerack1aled"].log[c.before :]
    assert c.boards["winerack1bled"].cells == c.overview


# --- Gustav's review of ef5c112: Manual control with the power budget ------
#
# The grid sensor's revision became the last request sent to the boards. The
# budget sends nothing for a rack under Manual control, so the switch's event
# carried a revision the sensor never showed, and the automation dropped it.


def _delivered(c: Cellar, node: str) -> list[str]:
    return c.boards[node].log


def test_manual_on_from_a_settled_overview_reaches_both_boards_with_the_budget():
    async def steps(c: Cellar):
        pass

    c = manual_scenario(steps, power=True)
    assert c.switch.is_on
    for node in NODES:
        assert c.boards[node].manual, node
        assert _delivered(c, node)[-1] == "set_manual_control", node


def test_manual_on_during_a_locator_reaches_the_boards_with_the_budget():
    def wrapped(c: Cellar):
        async def go():
            c.switch = manual_switch(c)
            await c.act("show_overview")
            await c.act("locate_bottle", {"location": LOCATION, "bin": "B2", "seconds": 0})
            assert any(c.boards[n].locator for n in NODES)
            await c.switch.async_turn_on()
            await c.deliver_events()

        return go()

    c = scenario(wrapped, power=True)
    for node in NODES:
        assert c.boards[node].manual, node
        assert _delivered(c, node)[-1] == "set_manual_control", node


def test_a_locate_queued_before_manual_is_dropped_with_the_budget():
    def wrapped(c: Cellar):
        async def go():
            c.switch = manual_switch(c)
            await c.act("show_overview")
            for node in NODES:
                c.boards[node].log.clear()
            await c.hass.services.async_call(
                DOMAIN, "locate_bottle", {"location": LOCATION, "bin": "B2", "seconds": 0}
            )
            await c.switch.async_turn_on()
            await c.deliver_events()

        return go()

    c = scenario(wrapped, power=True)
    for node in NODES:
        assert "light_bin" not in _delivered(c, node), node
        assert c.boards[node].manual, node


def test_manual_queued_before_automatic_is_dropped_with_the_budget():
    def wrapped(c: Cellar):
        async def go():
            c.switch = manual_switch(c)
            await c.act("show_overview")
            for node in NODES:
                c.boards[node].log.clear()
            await c.switch.async_turn_on()
            await c.switch.async_turn_off()
            await c.deliver_events()

        return go()

    c = scenario(wrapped, power=True)
    assert not c.switch.is_on
    for node in NODES:
        assert "set_manual_control" not in _delivered(c, node), node
        assert not c.boards[node].manual, node
        assert c.boards[node].cells == c.overview, node


def test_a_delayed_manual_event_cannot_undo_a_return_to_automatic(monkeypatch):
    """Even while the repaint that ends Manual control waits for room in the
    budget (so the sensor's revision has not moved on yet): the boards are
    told Automatic at once, and the earlier Manual event sends nothing."""
    import cellar_tracker.rack_power as rack_power

    def wrapped(c: Cellar):
        async def go():
            c.switch = manual_switch(c)
            await c.act("show_overview")
            for node in NODES:
                c.boards[node].log.clear()
            step = rack_power.step_levels
            monkeypatch.setattr(
                rack_power, "step_levels", lambda *a, **k: (step(*a, **k)[0], set())
            )
            await c.switch.async_turn_on()
            # A new picture, so the repaint has to wait for room.
            c.coordinator.data["racks"][LOCATION]["grid"] = "U" * CELLS
            await c.switch.async_turn_off()
            await c.deliver_events()
            assert rack_power._power(c.hass).hold, "the repaint did not wait"
            for node in NODES:
                # Told straight away, without waiting for the repaint.
                assert not c.boards[node].manual, node

        return go()

    c = scenario(wrapped, power=True)
    for node in NODES:
        assert not c.boards[node].manual, node
