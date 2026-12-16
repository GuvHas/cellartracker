"""Every operation, checked against everything a board could be showing.

Gustav's reviews of PR #58 found the budget passed one combination at a time.
This models the boards instead: a picture or a locator can land on a board
in any order with any level sent since the racks last settled, so after each
operation every rack's possible pictures are combined with every level it
was sent, row by row, and the worst mix of both racks must stay within the
budget. Only when the racks settle (the integration's timers run, two
seconds having passed) does each rack show what it was sent last.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from cellar_tracker import async_setup
from cellar_tracker.const import DOMAIN, EVENT_RACK_LOCATE, EVENT_RACK_PAINT
from cellar_tracker.lighting import LightingOptions
from cellar_tracker.power import locator_rows, picture_rows, reserve
from cellar_tracker.rack_lights import rack_attributes, revision
from cellar_tracker.rack_power import async_setup_rack_power, levels_attribute
from cellar_tracker.rack_settings import async_load_lighting
from cellar_tracker.racks import parse_bin
from conftest import FakeCoordinator, ViewHass

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
BUDGET_MA = 14000
WHITE = [255, 255, 255]


@dataclass
class Board:
    """What one rack's boards may show.

    A picture lands with the levels current when it is sent (one call, the
    *_levels actions), but a set_levels sent since the racks last settled may
    still be on its way and land after it. New levels may land on any picture
    the board may show.
    """

    shown: set[tuple[str, tuple[int, int] | None, int, int]] = field(default_factory=set)
    in_flight: set[tuple[int, int]] = field(default_factory=set)
    last: tuple[str, tuple[int, int] | None, int, int] | None = None

    def levels(self, pair: tuple[int, int]) -> None:
        self.shown |= {(grid, cell, *pair) for grid, cell, _l, _k in self.shown}
        self.in_flight.add(pair)
        if self.last is not None:
            self.last = (self.last[0], self.last[1], *pair)

    def picture(self, grid: str, cell: tuple[int, int] | None, pair: tuple[int, int]) -> None:
        self.shown |= {(grid, cell, *levels) for levels in self.in_flight | {pair}}
        self.last = (grid, cell, *pair)

    def settle(self) -> None:
        self.shown = {self.last}
        self.in_flight = set()

    def worst(self, rack, ambient) -> tuple[float, ...]:
        rows = []
        for grid, cell, level, locate in self.shown:
            picture = picture_rows(rack, grid, level, ambient)
            # A locator lights its bin alone, and the picture comes back by
            # itself when the hold runs out: either may be on the strand.
            if cell is not None:
                picture = reserve(picture, locator_rows(rack, cell, locate))
            rows.append(picture)
        return reserve(*rows)


class Cellar:
    def __init__(self, idle_off: int = 0):
        self.coordinator = FakeCoordinator(racks="Rack 1: 14x13\nRack 2: 7x7", idle_off=idle_off)
        self.coordinator.lighting_options = LightingOptions(budget_a=BUDGET_MA / 1000)
        for rack in self.coordinator.racks:
            self.coordinator.data["racks"][rack.location]["grid"] = "U" * rack.cells
        self.hass = ViewHass({DOMAIN: {"a": self.coordinator}})
        asyncio.run(async_setup(self.hass, {}))
        asyncio.run(async_load_lighting(self.hass))
        # When Home Assistant starts, the boards show the picture the
        # integration starts from, at their own 100 %.
        self.boards = {}
        for rack in self.coordinator.racks:
            grid = self.coordinator.data["racks"][rack.location]["grid"]
            start = rack_attributes(self.hass, rack, grid, idle_off, NOW)["picture"]
            board = self.boards[rack.location] = Board()
            board.picture(start, None, (100, 100))
            board.settle()
        async_setup_rack_power(self.hass, self.coordinator)
        self.take()
        self.settle()

    @property
    def racks(self):
        return self.coordinator.racks

    def pair(self, location: str) -> tuple[int, int]:
        levels = levels_attribute(self.hass, location)
        return (levels["overview"], levels["locate"])

    def take(self) -> None:
        """What the integration sent since the last look: levels, then events.

        The integration works levels out before it fires an event, so an
        event goes with the levels as they are after it.
        """
        for rack in self.racks:
            board = self.boards[rack.location]
            if board.last is not None and board.last[2:] != self.pair(rack.location):
                board.levels(self.pair(rack.location))
        for kind, data in self.hass.bus.events:
            board = self.boards.get(data.get("location"))
            if board is None:
                continue
            pair = self.pair(data["location"])
            # The rack's automation drops an event a newer request made stale.
            if data.get("revision") != revision(self.hass, data["location"]):
                continue
            if kind == EVENT_RACK_PAINT:
                # A new style under a running locator keeps the locator.
                cell = board.last[1] if data.get("keep_locator") else None
                board.picture(data["grid"], cell, pair)
            elif kind == EVENT_RACK_LOCATE:
                under = data.get("picture")
                if not isinstance(under, str):
                    under = board.last[0]
                board.picture(under, parse_bin(data["bin"]), pair)
        self.hass.bus.events.clear()

    def check(self, what) -> None:
        ambient = self.coordinator.lighting_options.ambient_rgb
        total = sum(sum(self.boards[r.location].worst(r, ambient)) for r in self.racks)
        assert total <= BUDGET_MA + 1e-6, (what, round(total), self.boards)

    def settle(self) -> None:
        """Time passes: the integration's timers run one at a time, soonest
        first, each at least two seconds after the last change, so before
        each every board shows what it got last."""
        while pending := sorted(
            (t for t in self.hass.later if not t[2]), key=lambda timer: timer[0]
        ):
            timer = pending[0]
            self.hass.later.remove(timer)
            for board in self.boards.values():
                board.settle()
            timer[1](NOW)
            self.take()
            self.check(("timer", timer[0]))
        for board in self.boards.values():
            board.settle()

    def do(self, service: str, data: dict | None = None) -> None:
        asyncio.run(self.hass.services.async_call(DOMAIN, service, data or {}))
        self.take()
        self.check((service, data))


def test_a_white_locator_on_a_dark_rack_waits_for_the_other_to_dim():
    """Gustav: rack 1 amber at 76 %, rack 2 off, then A1 located in white
    on rack 2. The locator must not land before rack 1 has dimmed."""
    c = Cellar()
    c.do("turn_off_racks", {"location": "Rack 2"})
    c.settle()
    c.do("locate_bottle", {"location": "Rack 2", "bin": "A1", "seconds": 0, "colour": WHITE})
    c.settle()
    assert c.boards["Rack 2"].last[1] == (0, 0), "the locator never came"


def _operation(rng: random.Random, c: Cellar) -> tuple[str, dict]:
    rack = rng.choice(["Rack 1", "Rack 2"])
    cells = {"Rack 1": (14, 13), "Rack 2": (7, 7)}[rack]
    kind = rng.randrange(9)
    if kind == 0:
        return "set_rack_lighting", {
            "location": rack,
            "preset": rng.choice(["night", "ambient", "normal", "presentation", "full"]),
        }
    if kind == 1:
        data = {"brightness": rng.randint(1, 100)}
        if rng.random() < 0.7:
            data["location"] = rack
        return "set_rack_lighting", data
    if kind == 2:
        return "set_rack_lighting", {"location": rack, "locator_brightness": rng.randint(1, 100)}
    if kind == 3:
        bin_id = f"{'ABCDEFGHIJKLMN'[rng.randrange(cells[0])]}{rng.randint(1, cells[1])}"
        colour = rng.choice([[0, 0, 0], WHITE, [0, 0, 255]])
        return "locate_bottle", {"location": rack, "bin": bin_id, "seconds": 0, "colour": colour}
    if kind == 4:
        return "highlight_bottles", {"bottles": [], "seconds": rng.choice([0, 60])}
    if kind == 5:
        return "show_overview", rng.choice([{}, {"location": rack}, {"only_if_dark": True}])
    if kind == 6:
        return "turn_off_racks", rng.choice([{}, {"location": rack}])
    return "settle", {}


@pytest.mark.parametrize("seed", range(16))
@pytest.mark.parametrize("idle_off", [0, 120])
def test_random_operations_never_pass_the_budget(seed, idle_off):
    rng = random.Random(seed)
    c = Cellar(idle_off=idle_off)
    for _ in range(80):
        service, data = _operation(rng, c)
        if service == "settle":
            c.settle()
        else:
            c.do(service, data)
    c.settle()
