"""Every operation, checked against everything a board could be showing.

Gustav's reviews of PR #58 found the budget passed one combination at a time.
This models the boards instead: a picture or a locator can land on a board
in any order with any level sent since the racks last settled, so after each
operation every rack's possible pictures are combined with every level it
was sent, row by row, and the worst mix of both racks must stay within the
budget. Only when the racks settle (the integration's timers run, two
seconds having passed) does each rack show what it was sent last.

The paint automation is modelled too: a sync repaints the picture the grid
sensor says the boards were allowed (``picture``), and a board that
reconnects gets that picture and locator back. And once everything has
settled, each rack must show what it was asked for, unless the budget cannot
hold that even at 1 %: an accepted request is never silently dropped.
"""

from __future__ import annotations

import asyncio
import random
import types
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

import cellar_tracker.rack_power as rack_power
import cellar_tracker.services as services
from cellar_tracker import async_setup
from cellar_tracker.const import DOMAIN, EVENT_RACK_LOCATE, EVENT_RACK_MANUAL, EVENT_RACK_PAINT
from cellar_tracker.lighting import LightingOptions
from cellar_tracker.power import effective_levels, locator_rows, picture_rows, reserve, shown_rows
from cellar_tracker.rack_lights import manual, rack_attributes, revision
from cellar_tracker.rack_power import async_setup_rack_power, levels_attribute, rebalance
from cellar_tracker.rack_settings import async_load_lighting
from cellar_tracker.racks import location_key, parse_bin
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
    # When the locator the board holds runs out by itself.
    until: datetime | None = None
    # Under Manual control: set_manual_control(true) arrived, and no
    # replace_rack or light_bin has ended it since.
    manual: bool = False
    # Went under Manual control with levels perhaps on their way: the
    # automation sends no set_levels to a rack under it, and rack 1's two
    # boards may each have got them or not. Every picture and level it may
    # show stays possible until a picture (with its levels) arrives.
    held: bool = False

    def levels(self, pair: tuple[int, int]) -> None:
        self.shown |= {(grid, cell, *pair) for grid, cell, _l, _k in self.shown}
        self.in_flight.add(pair)
        if self.last is not None:
            self.last = (self.last[0], self.last[1], *pair)

    def picture(self, grid: str, cell: tuple[int, int] | None, pair: tuple[int, int]) -> None:
        self.shown |= {(grid, cell, *levels) for levels in self.in_flight | {pair}}
        self.last = (grid, cell, *pair)
        self.held = False

    def settle(self) -> None:
        if not self.held:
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
    def __init__(self, idle_off: int = 0, budget_a: float = BUDGET_MA / 1000, monkeypatch=None):
        self.now = NOW
        if monkeypatch is not None:
            clock = types.SimpleNamespace(utcnow=lambda: self.now)
            monkeypatch.setattr(services, "dt_util", clock)
            monkeypatch.setattr(rack_power, "dt_util", clock)
            monkeypatch.setattr(rack_power, "async_call_later", self._call_later)
        self.budget = budget_a * 1000
        self.idle_off = idle_off
        self.coordinator = FakeCoordinator(racks="Rack 1: 14x13\nRack 2: 7x7", idle_off=idle_off)
        self.coordinator.lighting_options = LightingOptions(budget_a=budget_a)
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
        # What the racks are kept in: never below what they draw at 1 %.
        self.budget = rack_power.estimate(self.hass)["budget"] * 1000
        self.take()
        self.settle()

    def _call_later(self, hass, delay, action):
        """async_call_later, remembering when the timer is due."""
        timer = [delay, action, False, self.now + timedelta(seconds=delay)]
        hass.later.append(timer)

        def cancel():
            timer[2] = True

        return cancel

    def _due(self, timer) -> datetime:
        return timer[3] if len(timer) > 3 else self.now + timedelta(seconds=timer[0])

    def _run_out(self) -> None:
        """Holds that ran out by now end on the boards by themselves."""
        for board in self.boards.values():
            if board.last[1] is not None and board.until is not None and board.until <= self.now:
                board.picture(board.last[0], None, board.last[2:])
                board.until = None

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
            # The automation sends no set_levels to a rack under Manual control.
            if (
                board.last is not None
                and board.last[2:] != self.pair(rack.location)
                and not board.manual
            ):
                board.levels(self.pair(rack.location))
        for kind, data in self.hass.bus.events:
            board = self.boards.get(data.get("location"))
            if board is None:
                continue
            pair = self.pair(data["location"])
            # The rack's automation drops an event the grid sensor's revision
            # has moved past (a newer request the boards were sent).
            rack = next(r for r in self.racks if r.location == data["location"])
            if data.get("revision") != self.attrs(rack)["revision"]:
                continue
            if kind == EVENT_RACK_MANUAL:
                # Sent only while the switch still says so.
                if self.attrs(rack)["manual"] == data["manual"]:
                    board.manual = data["manual"]
                    board.held = board.held or board.manual
                continue
            if kind == EVENT_RACK_PAINT:
                # A new style under a running locator keeps the locator.
                cell = board.last[1] if data.get("keep_locator") else None
                board.picture(data["grid"], cell, pair)
                if not data.get("keep_locator"):
                    board.manual = False  # replace_rack ends it
            elif kind == EVENT_RACK_LOCATE:
                under = data.get("picture")
                if not isinstance(under, str):
                    under = board.last[0]
                board.picture(under, parse_bin(data["bin"]), pair)
                board.manual = False  # light_bin ends it
                board.until = (
                    None if not data["seconds"] else self.now + timedelta(seconds=data["seconds"])
                )
        self.hass.bus.events.clear()

    def attrs(self, rack) -> dict:
        grid = self.coordinator.data["racks"][rack.location]["grid"]
        return rack_attributes(self.hass, rack, grid, self.idle_off, self.now)

    def sync(self, rng: random.Random, changed: bool) -> None:
        """A sync: maybe a new grid, then the paint automation repaints the
        picture the boards were allowed on racks showing the overview."""
        if changed:
            rack = rng.choice(self.racks)
            grid = list(self.coordinator.data["racks"][rack.location]["grid"])
            for _ in range(rng.randint(1, 20)):
                grid[rng.randrange(len(grid))] = rng.choice("RUPAN.")
            self.coordinator.data["racks"][rack.location]["grid"] = "".join(grid)
        rebalance(self.hass)  # the coordinator's listener
        self.take()
        for rack in self.racks:
            attrs = self.attrs(rack)
            if attrs["showing"] in (None, "overview") and not attrs["manual"]:
                board = self.boards[rack.location]
                # light_rack keeps a running locator.
                board.picture(attrs["picture"], board.last[1], self.pair(rack.location))
        self.check(("sync", changed))

    def reconnect(self, rack) -> None:
        """A board reboots and the automation sends it what it was allowed."""
        attrs = self.attrs(rack)
        if attrs["manual"]:
            return
        board = self.boards[rack.location]
        found = attrs["locator"]
        cell = None if found is None else parse_bin(found["bin"])
        board.picture(attrs["picture"], cell, self.pair(rack.location))
        self.check(("reconnect", rack.location))

    def wait(self, seconds: int) -> None:
        """Time passes without a timer: holds run out on the boards."""
        self.now += timedelta(seconds=seconds)
        self._run_out()
        self.check(("wait", seconds))

    def reached(self) -> None:
        """Each rack shows what it is asked for, if the budget can hold it."""
        loads, requests = rack_power._loads(self.hass, self.coordinator)
        ambient = self.coordinator.lighting_options.ambient_rgb
        # A rack under Manual control keeps all it may show reserved (at
        # least what its boards may show); the others share the rest.
        displays = rack_power._power(self.hass).displays
        held = {location_key(r.location): r for r in self.racks if manual(self.hass, r.location)}
        reserved = 0.0
        for key, r in held.items():
            kept = sum(displays[key].rows())
            assert sum(self.boards[r.location].worst(r, ambient)) <= kept + 1e-6, r.location
            reserved += kept
        least = reserved + sum(
            sum(shown_rows(load, (1, 1, ambient))) for key, load in loads.items() if key not in held
        )
        if least > self.budget:
            # Not even 1 % fits: only a dark request has to have landed.
            loads = {
                k: v for k, v in loads.items() if set(v.grid or ".") == {"."} and v.locator is None
            }
        else:
            # And at the brightness the budget allows now, not a step on
            # the way (a located bin that ran out no longer holds it down).
            budget_a = rack_power.estimate(self.hass)["budget"]
            target = effective_levels(
                {k: v for k, v in loads.items() if k not in held},
                ambient,
                budget_a - reserved / 1000,
            )
            for key, load in loads.items():
                if not manual(self.hass, load.rack.location):
                    assert self.pair(load.rack.location)[0] == target[key], (
                        load.rack.location,
                        self.pair(load.rack.location),
                        target[key],
                    )
        for rack in self.racks:
            # The boards agree with the switch.
            assert self.boards[rack.location].manual == manual(self.hass, rack.location), (
                rack.location
            )
        for load in loads.values():
            if manual(self.hass, load.rack.location) or load.grid is None:
                continue
            board = self.boards[load.rack.location]
            assert board.last[:2] == (load.grid, load.locator), (
                load.rack.location,
                board.last[:2],
                (load.grid, load.locator),
            )

    def check(self, what) -> None:
        ambient = self.coordinator.lighting_options.ambient_rgb
        total = sum(sum(self.boards[r.location].worst(r, ambient)) for r in self.racks)
        assert total <= self.budget + 1e-6, (what, round(total), self.boards)

    def settle(self) -> None:
        """Time passes: the integration's timers run one at a time, soonest
        first, each at least two seconds after the last change, so before
        each every board shows what it got last. The clock moves to each
        timer, so holds run out on the way."""
        rounds = 0
        while pending := sorted((t for t in self.hass.later if not t[2]), key=self._due):
            rounds += 1
            assert rounds < 40, "the integration keeps retrying"
            timer = pending[0]
            self.hass.later.remove(timer)
            self.now = max(self.now, self._due(timer))
            self._run_out()
            for board in self.boards.values():
                board.settle()
            timer[1](self.now)
            self.take()
            self.check(("timer", timer[0]))
        for board in self.boards.values():
            board.settle()

    def set_manual(self, location: str, value: bool, *, take: bool = True) -> None:
        """The rack's Manual control switch, by hand."""
        rack = next(r for r in self.racks if r.location == location)
        services.async_set_manual_control(self.hass, self.coordinator, rack, value)
        if take:
            self.take()
            self.check(("manual", location, value))

    def do(self, service: str, data: dict | None = None, *, take: bool = True) -> None:
        """A service call; ``take=False`` leaves its events queued, as when
        several requests come before the automation runs."""
        asyncio.run(self.hass.services.async_call(DOMAIN, service, data or {}))
        if take:
            self.take()
            self.check((service, data))


def test_a_white_locator_on_a_dark_rack_waits_for_the_other_to_dim(monkeypatch):
    """Gustav: rack 1 amber at 76 %, rack 2 off, then A1 located in white
    on rack 2. The locator must not land before rack 1 has dimmed."""
    c = Cellar(monkeypatch=monkeypatch)
    c.do("turn_off_racks", {"location": "Rack 2"})
    c.settle()
    c.do("locate_bottle", {"location": "Rack 2", "bin": "A1", "seconds": 0, "colour": WHITE})
    c.settle()
    assert c.boards["Rack 2"].last[1] == (0, 0), "the locator never came"


# --- Gustav's review of d31b460 ----------------------------------------------


def _locate_rack_1(c):
    c.do("locate_bottle", {"location": "Rack 1", "bin": "A1", "seconds": 0})


def test_a_sync_while_an_overview_waits_sends_nothing_around_the_budget(monkeypatch):
    """P1: off, settle (levels to 100 %), overview asked while those levels
    may be on their way, then a sync before the overview is let through."""
    c = Cellar(monkeypatch=monkeypatch)
    c.do("turn_off_racks")
    c.settle()
    c.do("show_overview")
    c.sync(random.Random(1), changed=False)
    c.sync(random.Random(2), changed=True)
    c.settle()
    c.reached()


def test_a_board_reconnecting_while_an_overview_waits_gets_what_was_allowed(monkeypatch):
    c = Cellar(monkeypatch=monkeypatch)
    c.do("turn_off_racks")
    c.settle()
    c.do("show_overview")
    for rack in c.racks:
        c.reconnect(rack)
    c.settle()
    c.reached()


def test_lights_off_lands_however_small_the_budget(monkeypatch):
    """P2: 1.5 A configured, below amber at 1 % (1.63 A): Lights off must
    land, and the integration must not keep retrying."""
    c = Cellar(budget_a=1.5, monkeypatch=monkeypatch)
    c.do("turn_off_racks")
    c.settle()
    for rack in c.racks:
        assert set(c.boards[rack.location].last[0]) == {"."}, rack.location
    assert not [t for t in c.hass.later if not t[2]]


def test_a_new_style_keeps_a_locator_that_waits(monkeypatch):
    """P2: off, settle, overview, A1 located while the overview waits, then
    Ambient on rack 1: the locator still reaches the board, over Ambient."""
    c = Cellar(monkeypatch=monkeypatch)
    c.do("turn_off_racks")
    c.settle()
    c.do("show_overview")
    _locate_rack_1(c)
    c.do("set_rack_lighting", {"location": "Rack 1", "preset": "ambient"})
    c.settle()
    c.reached()
    board = c.boards["Rack 1"]
    assert board.last[1] == (0, 0)
    assert set(board.last[0]) <= {"W", "."}


# --- Gustav's review of ff63de0 ----------------------------------------------


def test_brightness_comes_back_when_a_located_bin_runs_out(monkeypatch):
    """P2: a white locator on a dark rack 2 dims rack 1; when its hold runs out,
    with nothing else happening, rack 1 gets its brightness back."""
    c = Cellar(monkeypatch=monkeypatch)
    c.do("turn_off_racks", {"location": "Rack 2"})
    c.settle()
    before = c.pair("Rack 1")[0]
    c.do("locate_bottle", {"location": "Rack 2", "bin": "A1", "seconds": 120, "colour": WHITE})
    c.settle()
    assert c.now >= NOW + timedelta(seconds=120), "nothing ran when the hold ran out"
    assert c.boards["Rack 2"].last[1] is None
    assert c.pair("Rack 1")[0] == before
    c.reached()


def test_brightness_dips_while_a_white_locator_holds(monkeypatch):
    """The case above is only a test if the locator dims rack 1 at all."""
    c = Cellar(monkeypatch=monkeypatch)
    c.do("turn_off_racks", {"location": "Rack 2"})
    c.settle()
    before = c.pair("Rack 1")[0]
    c.do("locate_bottle", {"location": "Rack 2", "bin": "A1", "seconds": 0, "colour": WHITE})
    c.settle()
    assert c.pair("Rack 1")[0] < before


@pytest.mark.parametrize("seconds", [0, 120])
def test_the_same_bin_located_twice_before_the_automation_runs(seconds, monkeypatch):
    """P2: two identical locates queued before the automation runs: the
    first is stale by the time it runs, so the second must be a locate too,
    not a paint that keeps a locator the board never got."""
    c = Cellar(monkeypatch=monkeypatch)
    data = {"location": "Rack 1", "bin": "A1", "seconds": seconds}
    c.do("locate_bottle", data, take=False)
    c.do("locate_bottle", data, take=False)
    c.take()
    assert c.boards["Rack 1"].last[1] == (0, 0)
    if not seconds:
        c.settle()
        c.reached()


def test_the_grid_sensor_revision_is_the_last_request_sent(monkeypatch):
    """Found by the queued requests: the automation dropped a paint the
    budget had sent because a newer request, still waiting for room, had
    moved the revision on, so the board kept a locator the budget no longer
    counted. The grid sensor's revision is now the last request sent."""
    c = Cellar(monkeypatch=monkeypatch)
    c.do("turn_off_racks")
    c.settle()
    rack = c.racks[0]
    sent = c.attrs(rack)["revision"]
    # No room for any new picture, for now.
    step = rack_power.step_levels
    monkeypatch.setattr(rack_power, "step_levels", lambda *a, **k: (step(*a, **k)[0], set()))
    c.do("show_overview", {"location": "Rack 1"})
    assert revision(c.hass, "Rack 1") > sent
    assert c.attrs(rack)["revision"] == sent
    monkeypatch.setattr(rack_power, "step_levels", step)
    c.settle()
    assert c.attrs(rack)["revision"] == revision(c.hass, "Rack 1")
    c.reached()


# --- Gustav's review of ef5c112 ----------------------------------------------


def test_manual_control_during_a_pending_dimming_keeps_the_reservation(monkeypatch):
    """What rack 1 may still show stays counted when its switch goes on in
    the middle of a change, and its boards are told."""
    c = Cellar(monkeypatch=monkeypatch)
    c.do("turn_off_racks", {"location": "Rack 2"})
    c.settle()
    c.do("locate_bottle", {"location": "Rack 2", "bin": "A1", "seconds": 0, "colour": WHITE})
    state = rack_power._power(c.hass)
    key = "rack 1"
    before = dict(state.displays[key].states)
    amps = rack_power.estimate(c.hass)["amps"]
    assert len(before) > 1 or state.displays[key].in_flight, "nothing pending on rack 1"
    c.set_manual("Rack 1", True)
    assert c.boards["Rack 1"].manual
    assert set(before) <= set(state.displays[key].states)
    assert rack_power.estimate(c.hass)["amps"] >= amps
    c.settle()
    c.reached()


@pytest.mark.parametrize("first", ["locate", "manual"])
def test_manual_and_a_locate_queued_together(first, monkeypatch):
    """Locate then Manual: the locate is stale, the board goes manual.
    Manual then Automatic: the manual event is stale, the board repaints."""
    c = Cellar(monkeypatch=monkeypatch)
    if first == "locate":
        c.do("locate_bottle", {"location": "Rack 1", "bin": "A1", "seconds": 0}, take=False)
        c.set_manual("Rack 1", True, take=False)
    else:
        c.set_manual("Rack 1", True, take=False)
        c.set_manual("Rack 1", False, take=False)
    c.take()
    c.settle()
    c.reached()
    board = c.boards["Rack 1"]
    assert board.manual is (first == "locate")
    if first == "locate":
        assert board.last[1] is None


# --- Gustav's review of 88691b3 ----------------------------------------------


def _dim_rack_1_then_manual(c: Cellar) -> None:
    """Rack 1 asked 45 % and put under Manual control before the automation
    ran: its boards may keep 59 %, or one of them may have got 45 %."""
    c.do("set_rack_lighting", {"location": "Rack 1", "brightness": 45}, take=False)
    c.set_manual("Rack 1", True, take=False)
    c.take()
    c.check("manual during dimming")


def test_manual_before_dimming_lands_keeps_the_old_brightness_reserved(monkeypatch):
    c = Cellar(monkeypatch=monkeypatch)
    _dim_rack_1_then_manual(c)
    assert c.boards["Rack 1"].manual
    c.settle()
    c.do("set_rack_lighting", {"location": "Rack 2", "brightness": 100})
    c.settle()
    c.reached()


def test_the_reservation_survives_many_settles_without_retrying(monkeypatch):
    c = Cellar(monkeypatch=monkeypatch)
    _dim_rack_1_then_manual(c)
    for brightness in (100, 30, 100, 80):
        c.do("set_rack_lighting", {"location": "Rack 2", "brightness": brightness})
        c.settle()
        c.reached()
    assert not [t for t in c.hass.later if not t[2]], "still retrying"


def test_manual_during_a_brightness_increase_does_not_loop(monkeypatch):
    c = Cellar(monkeypatch=monkeypatch)
    c.do("set_rack_lighting", {"location": "Rack 2", "brightness": 10})
    c.settle()
    c.do("set_rack_lighting", {"location": "Rack 2", "brightness": 100}, take=False)
    c.set_manual("Rack 1", True, take=False)
    c.take()
    c.settle()
    c.reached()


def test_back_to_automatic_releases_the_reservation(monkeypatch):
    c = Cellar(monkeypatch=monkeypatch)
    _dim_rack_1_then_manual(c)
    c.settle()
    c.do("set_rack_lighting", {"location": "Rack 2", "brightness": 100})
    c.settle()
    c.set_manual("Rack 1", False)
    c.settle()
    c.reached()  # each rack at the brightness the budget allows now
    assert len(rack_power._power(c.hass).displays["rack 1"].states) == 1


def _operation(rng: random.Random, c: Cellar) -> tuple[str, dict]:
    rack = rng.choice(["Rack 1", "Rack 2"])
    cells = {"Rack 1": (14, 13), "Rack 2": (7, 7)}[rack]
    kind = rng.randrange(15)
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
        seconds = rng.choice([0, 0, 5, 30])
        return "locate_bottle", {
            "location": rack,
            "bin": bin_id,
            "seconds": seconds,
            "colour": colour,
        }
    if kind == 4:
        return "highlight_bottles", {"bottles": [], "seconds": rng.choice([0, 60])}
    if kind == 5:
        return "show_overview", rng.choice([{}, {"location": rack}, {"only_if_dark": True}])
    if kind == 6:
        return "turn_off_racks", rng.choice([{}, {"location": rack}])
    if kind == 7:
        return "sync", {"changed": rng.random() < 0.5}
    if kind == 8:
        return "reconnect", {"location": rack}
    if kind == 9:
        return "wait", {"seconds": rng.choice([3, 10, 40])}
    if kind == 10:
        return "burst", {}
    if kind == 11:
        return "manual", {"location": rack, "value": rng.random() < 0.6}
    return "settle", {}


def _burst(c: Cellar, rng: random.Random) -> None:
    """Two or three requests before the automation runs any of their events
    (a repeated locate among them now and then)."""
    calls = []
    while len(calls) < rng.randint(2, 3):
        service, data = _operation(rng, c)
        if service in ("settle", "sync", "reconnect", "wait", "burst"):
            continue
        calls.append((service, data))
        if service == "locate_bottle" and rng.random() < 0.5:
            calls.append((service, data))
    for service, data in calls:
        if service == "manual":
            c.set_manual(data["location"], data["value"], take=False)
        else:
            c.do(service, data, take=False)
    c.take()
    c.check(("burst", calls))


def _run(c: Cellar, rng: random.Random, steps: int) -> None:
    for _ in range(steps):
        service, data = _operation(rng, c)
        if service == "burst":
            _burst(c, rng)
        elif service == "settle":
            # Each time the racks settle, not only at the end: a later
            # request would hide one that never arrived.
            c.settle()
            c.reached()
        elif service == "sync":
            c.sync(rng, data["changed"])
        elif service == "reconnect":
            c.reconnect(next(r for r in c.racks if r.location == data["location"]))
        elif service == "wait":
            c.wait(data["seconds"])
        elif service == "manual":
            c.set_manual(data["location"], data["value"])
        else:
            c.do(service, data)
    c.settle()
    c.reached()


@pytest.mark.parametrize("seed", range(16))
@pytest.mark.parametrize("idle_off", [0, 120])
def test_random_operations_never_pass_the_budget(seed, idle_off, monkeypatch):
    _run(Cellar(idle_off=idle_off, monkeypatch=monkeypatch), random.Random(seed), 80)


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("budget_a", [1.5, 2.0, 2.5, 4.0])
def test_random_operations_near_the_least_the_racks_draw(seed, budget_a, monkeypatch):
    """The two racks can draw 1.9 A at 1 % (every bin Ambient) and 1.32 A
    dark. A budget below 1.9 A is refused by the options and held at 1.9 A
    if a rack line grew since; just above it most of the time is spent
    waiting for room."""
    _run(Cellar(budget_a=budget_a, monkeypatch=monkeypatch), random.Random(seed), 60)


@pytest.mark.parametrize(
    ("budget_a", "seed"),
    [(3.0, 1008), (3.0, 1025), (2.0, 1047), (1.5, 1046)],
)
def test_random_runs_that_once_failed(budget_a, seed, monkeypatch):
    """Longer runs the wider randomized search found: Manual control holding
    the budget, a retry loop near the minimum, a rack that had to go through
    dark to let go of what it might show since Manual control."""
    _run(Cellar(budget_a=budget_a, monkeypatch=monkeypatch), random.Random(seed), 100)
