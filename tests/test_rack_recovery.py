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
    {"unique_bottle_id": "u1", "iWine": "1", "Wine": "Barolo", "Vintage": "2016",
     "Location": LOCATION, "Bin": "A1", "BeginConsume": "2020", "EndConsume": "2040"},
    {"unique_bottle_id": "u2", "iWine": "2", "Wine": "Rioja", "Vintage": "2010",
     "Location": LOCATION, "Bin": "H2", "BeginConsume": "2010", "EndConsume": "2020"},
    {"unique_bottle_id": "u3", "iWine": "3", "Wine": "Port", "Vintage": "2015",
     "Location": LOCATION, "Bin": "N13", "BeginConsume": "2030", "EndConsume": "2050"},
]


@dataclass
class BoardModel:
    """What the firmware's actions leave on one board."""

    cells: str | None = None
    locator: str | None = None
    manual: bool = False
    log: list[str] = field(default_factory=list)

    def receive(self, action: str, data: dict[str, Any]) -> None:
        self.log.append(action)
        if action == "light_rack":
            self.cells = data["grid"]
        elif action == "replace_rack":
            self.cells, self.locator, self.manual = data["grid"], None, False
        elif action == "light_bin":
            self.locator, self.manual = data["bin_id"], False
        elif action == "clear_all":
            self.cells, self.locator, self.manual = "." * CELLS, None, False
        elif action == "set_manual_control":
            self.manual = bool(data["manual"])

    def reboot(self) -> None:
        self.cells, self.locator, self.manual = None, None, False


class Cellar:
    """The integration, its grid sensor, the paint automation and two boards."""

    def __init__(self, *, idle_off: int = 0):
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

    async def reboot(self, node: str, *, back_after: float, accepts_after: float = 0.0) -> None:
        """A board drops off and comes back `back_after` seconds later."""
        board = self.world.boards[node]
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


def scenario(steps):
    import types

    import cellar_tracker.services as services

    cellar = Cellar()
    real = services.dt_util
    # The integration's clock is the world's, so a locator's "until" and the
    # automation's "now" agree.
    services.dt_util = types.SimpleNamespace(utcnow=cellar.world.utcnow)

    async def go():
        await steps(cellar)
        await cellar.finish()
        return cellar

    try:
        return asyncio.run(go())
    finally:
        services.dt_util = real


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
    never rebooted exactly as it was: light_rack keeps a locator, and nothing
    that clears or replaces is sent."""

    async def steps(c: Cellar):
        await c.act("locate_bottle", {"location": LOCATION, "bin": "A1", "seconds": 0})
        before = list(c.boards["winerack1aled"].log)
        await c.reboot("winerack1bled", back_after=10)
        c.extra = c.boards["winerack1aled"].log[len(before) :]

    c = scenario(steps)
    assert c.boards["winerack1aled"].locator == "A1"
    assert not {"replace_rack", "clear_all"} & set(c.extra)
