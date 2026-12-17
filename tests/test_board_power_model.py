"""The per-board power controller against boards that really behave like boards.

Checkpoint 2 of phase 4 (docs/board-protocol.md 8.2). Three BoardModels -
1A (rack 1 rows A-G), 1B (rows H-N) and rack 2 - take commands over a network
that loses, delays and reorders them, and report back over one that does the
same. Boards go offline, reboot, take actions from an older blueprint; Home
Assistant restarts while the old run's commands are still on their way.

After every event two things must hold:

* **Containment**: what each board actually draws (its strands, row by row,
  at the strand limit) is within the controller's reservation for it.
* **Budget**: what all three draw, standing current included, is within
  14 A - from a cold start, with nothing outside the controller (a legacy
  action, a second controller) lighting anything.

And once the network is quiet, every board shows what its rack is asked for
and the controller says so (``delivery`` confirmed).
"""

from __future__ import annotations

import math
import random
from collections import Counter
from dataclasses import dataclass, field

import pytest

from cellar_tracker.board_power import (
    RECOVER_AFTER,
    RETRY_AFTER,
    BoardPower,
    BoardSpec,
    Want,
    WantLocator,
    board_illumination_ma,
)
from cellar_tracker.board_protocol import (
    BoardModel,
    Legacy,
    Levels,
    Locate,
    Manual,
    Open,
    Paint,
    Probe,
    ReportTracker,
    SessionTracker,
    SetLevels,
    Verdict,
)
from cellar_tracker.board_report import BOOT_PICTURE, parse_report
from cellar_tracker.power import RackLoad, effective_levels
from cellar_tracker.racks import Rack, parse_bin

BUDGET_A = 14.0
AMBIENT = (255, 140, 40)
WHITE = (255, 255, 255)
RACK1 = Rack("Rack 1", 14, 13)
RACK2 = Rack("Rack 2", 7, 7)
SPECS = [
    BoardSpec("1A", RACK1, 0, 7, 1300.0),
    BoardSpec("1B", RACK1, 7, 7, 1300.0),
    BoardSpec("R2", RACK2, 0, 7, 750.0),
]
RACKS = {"Rack 1": RACK1, "Rack 2": RACK2}
EPS = 1e-6


def standing_a() -> float:
    return sum(spec.standing_ma for spec in SPECS) / 1000


def test_board_maxima_and_standing_current_are_the_spec_figures():
    by = {spec.key: spec for spec in SPECS}
    assert by["1A"].max_ma == pytest.approx(9100)
    assert by["R2"].max_ma == pytest.approx(5250)
    assert [spec.standing_ma for spec in SPECS] == [518, 518, 280]
    assert standing_a() == pytest.approx(1.316)


# --- the world ----------------------------------------------------------------


@dataclass
class Message:
    due: float
    order: int
    to_board: bool
    board: str
    payload: object
    run: int


@dataclass
class Faults:
    loss: float = 0.0
    max_delay: float = 0.3
    offline: float = 0.0
    reboot: float = 0.0
    restart: float = 0.0
    legacy: float = 0.0


@dataclass
class World:
    rng: random.Random
    faults: Faults = field(default_factory=Faults)
    now: float = 0.0
    run: int = 0
    queue: list[Message] = field(default_factory=list)
    order: int = 0
    online: dict[str, bool] = field(default_factory=dict)
    frozen: dict[str, tuple] = field(default_factory=dict)
    sent: dict[str, int] = field(default_factory=dict)
    verdicts: Counter = field(default_factory=Counter)
    events: Counter = field(default_factory=Counter)
    # What each rack is asked for: grid, locator (bin, colour, until), brightness, manual.
    asks: dict[str, dict] = field(default_factory=dict)
    legacy_seen: bool = False
    # Commands the network drops on purpose: (board, command type name).
    blocked: set[tuple[str, str]] = field(default_factory=set)
    _asked: str = ""
    resync: set[str] = field(default_factory=set)
    legacy_pending: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Legacy actions from outside the controller (an automation).
    outside: set[int] = field(default_factory=set)
    specs: list[BoardSpec] = field(default_factory=lambda: list(SPECS))
    fifo: dict[str, float] = field(default_factory=dict)
    _targets: dict[str, Levels] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.boards: dict[str, BoardModel] = {}
        self.spec = {spec.key: spec for spec in self.specs}
        for spec in self.specs:
            self.boards[spec.key] = BoardModel(
                location=spec.rack.location,
                first_row=spec.first_row,
                row_count=spec.row_count,
                rack_rows=spec.rack.rows,
                cols=spec.rack.cols,
                boot=self._boot(),
                ambient=AMBIENT,
                locate_default=WHITE,
            )
            self.online[spec.key] = True
            self.sent[spec.key] = 0
        for location, rack in RACKS.items():
            self.asks[location] = {
                "grid": "." * rack.cells,
                "locator": None,
                "brightness": 100,
                "locate": 100,
                "manual": False,
                "ident": 0,
            }
        self.ctrl = self._controller()
        for key in self.boards:
            self._publish(key)
        self.push_wants()

    def _boot(self) -> int:
        return self.rng.randrange(1, 2**32)

    def _controller(self) -> BoardPower:
        rng = self.rng
        return BoardPower(
            self.specs,
            BUDGET_A,
            reports=ReportTracker(nonce=lambda: rng.randrange(1, 2**31)),
            sessions=SessionTracker(nonce=lambda: rng.randrange(1, 2**31)),
        )

    # -- what is asked

    def targets(self) -> dict[str, Levels]:
        loads = {}
        for location, ask in self.asks.items():
            rack = RACKS[location]
            cell = None
            if ask["locator"] is not None:
                cell = parse_bin(ask["locator"][0])
            loads[location] = RackLoad(
                rack, ask["grid"], ask["brightness"], cell, ask["locate"], fixed=None
            )
        levels = effective_levels(loads, AMBIENT, BUDGET_A)
        return {
            location: Levels(levels[location], self.asks[location]["locate"], AMBIENT)
            for location in loads
        }

    def push_wants(self, force: bool = False) -> None:
        for ask in self.asks.values():
            locator = ask["locator"]
            if locator is not None and locator[2] is not None and locator[2] <= self.now:
                ask["locator"] = None
        asked = repr(self.asks)
        if asked == self._asked and not force:
            return
        self._asked = asked
        targets = self._targets = self.targets()
        for location, ask in self.asks.items():
            locator = None
            if ask["locator"] is not None:
                bin_id, colour, until = ask["locator"]
                locator = WantLocator(bin_id, colour, until, ask["ident"])
            self.ctrl.want(location, Want(ask["grid"], locator, targets[location], ask["manual"]))

    # -- the network

    def _send(self, to_board: bool, board: str, payload: object) -> None:
        old = self.spec[board].legacy
        if old and not to_board:
            return  # older firmware has no Display state sensor
        if to_board and (board, type(payload).__name__) in self.blocked:
            self.events["blocked"] += 1
            return
        if old and self.online[board]:
            # 0.0.47's limit, kept here: its schedule assumes every action
            # lands, in order, within two seconds.
            due = max(
                self.now + self.rng.uniform(0.0, min(self.faults.max_delay, 1.5)),
                self.fifo.get(board, 0.0),
            )
            due = min(due, self.now + 1.9)
            self.fifo[board] = due
            self.order += 1
            self.queue.append(Message(due, self.order, to_board, board, payload, self.run))
            return
        if not self.online[board] or self.rng.random() < self.faults.loss:
            self.events["lost"] += 1
            if not to_board:
                # Home Assistant may miss a state in between, never the
                # newest one for long: the API connection is TCP, and the
                # sensor's state is sent again when it reconnects.
                self.resync.add(board)
            return
        delay = self.rng.uniform(0.0, self.faults.max_delay)
        self.order += 1
        self.queue.append(Message(self.now + delay, self.order, to_board, board, payload, self.run))

    def _publish(self, key: str) -> None:
        board = self.boards[key]
        while self.sent[key] < len(board.reports):
            text = board.reports[self.sent[key]]
            self.sent[key] += 1
            self._send(False, key, text)

    def _drawn(self, board: BoardModel) -> tuple:
        return (board.grid, board.locator_key(), board.levels)

    def _deliver(self, message: Message) -> None:
        key = message.board
        if not message.to_board:
            if message.run == self.run and self.online[key]:
                self.ctrl.report(key, parse_report(message.payload), self.now)
            return
        if not self.online[key]:
            return
        board = self.boards[key]
        before = self._drawn(board)
        was_manual = board.manual
        verdict = board.accept(message.payload)
        if id(message.payload) in self.outside:
            # Outside the controller: contained only once it has seen it.
            self.legacy_pending[key] = (board.boot, board.counter)
        self.verdicts[(type(message.payload).__name__, verdict.value)] += 1
        if board.manual and not was_manual:
            self.frozen[key] = before
        if not board.manual:
            self.frozen.pop(key, None)
        self._publish(key)

    def advance(self, seconds: float) -> None:
        """Let time pass in small steps: deliveries, holds, the controller."""
        end = self.now + seconds
        while True:
            due = [m for m in self.queue if m.due <= end]
            step_to = min([m.due for m in due] + [math.floor(self.now * 2 + 1) / 2, end])
            for board in self.boards.values():
                board.tick(step_to - self.now)
            self.now = step_to
            for key in self.boards:
                self._publish(key)
            for key in sorted(self.resync):
                if self.online[key]:
                    self.resync.discard(key)
                    self.order += 1
                    due = self.now + self.rng.uniform(0.5, 3.0)
                    text = self.boards[key].reports[-1]
                    self.queue.append(Message(due, self.order, False, key, text, self.run))
            self.check("tick")
            for message in sorted(
                (m for m in self.queue if m.due <= self.now), key=lambda m: (m.due, m.order)
            ):
                self.queue.remove(message)
                self._deliver(message)
                self.check("deliver")
            self.push_wants()
            for key, command in self.ctrl.step(self.now):
                self.events[type(command).__name__] += 1
                self._send(True, key, command)
            self.check("step")
            if self.now >= end:
                return

    # -- faults

    def go_offline(self, key: str) -> None:
        self.online[key] = False
        self.ctrl.online(key, False, self.now)

    def come_back(self, key: str) -> None:
        self.online[key] = True
        self.ctrl.online(key, True, self.now)
        # Home Assistant gets the sensor's state again when the API reconnects.
        board = self.boards[key]
        self.sent[key] = len(board.reports)
        self._send(False, key, board.reports[-1])

    def reboot(self, key: str) -> None:
        self.boards[key].reboot(self._boot())
        self.frozen.pop(key, None)
        self.legacy_pending.pop(key, None)
        if self.spec[key].legacy and self.online[key]:
            # Home Assistant saw it drop off and come back.
            self.ctrl.online(key, False, self.now)
            self.ctrl.online(key, True, self.now)
        self.sent[key] = 0
        self._publish(key)

    def restart(self) -> None:
        """Home Assistant restarts: a new controller; the old run's commands
        already on their way still land; reports reach the new run only."""
        self.run += 1
        self.ctrl = self._controller()
        for key, up in self.online.items():
            self.ctrl.online(key, up, self.now)
        for key, board in self.boards.items():
            self.sent[key] = len(board.reports)
            if self.online[key]:
                self._send(False, key, board.reports[-1])
        self.push_wants(force=True)

    def legacy(self, key: str) -> None:
        """An older blueprint or an automation paints one board."""
        rack = RACKS[self.boards[key].location]
        grid = "".join(self.rng.choice("RUPAN.W") for _ in range(rack.cells))
        self.legacy_seen = True
        action = Legacy("light_rack", grid=grid)
        self.outside.add(id(action))
        self._send(True, key, action)

    # -- the invariants

    def actual_ma(self, key: str) -> float:
        board = self.boards[key]
        spec = self.spec[key]
        grid, locator, levels = self.frozen.get(key, self._drawn(board))
        if grid == BOOT_PICTURE:
            grid = "." * spec.rack.cells
        return board_illumination_ma(spec, grid, locator, levels)

    def check(self, where: str) -> None:
        total = standing_a() * 1000
        for key in self.boards:
            drawn = self.actual_ma(key)
            total += drawn
            reserved = self.ctrl.range(key)
            pending = self.legacy_pending.get(key)
            seen = self.ctrl.reports.current(key)
            if pending and (seen is None or (seen.boot, seen.counter) < pending):
                continue
            assert drawn <= reserved.high * 1000 + EPS, (where, key, drawn, reserved)
        if not self.legacy_seen:
            assert total <= BUDGET_A * 1000 + EPS, (where, total)

    # -- random requests

    def random_ask(self) -> None:
        location = self.rng.choice(sorted(RACKS))
        rack = RACKS[location]
        ask = self.asks[location]
        roll = self.rng.random()
        if roll < 0.35:
            letters = self.rng.choice(["RUPAN.", "U", ".", "W", "RUPANW."])
            ask["grid"] = "".join(self.rng.choice(letters) for _ in range(rack.cells))
        elif roll < 0.55:
            row = self.rng.randrange(rack.rows)
            col = self.rng.randrange(rack.cols)
            hold = self.rng.choice([None, 3.0, 20.0, 90.0])
            colour = self.rng.choice([WHITE, (255, 0, 0), (0, 0, 0)])
            until = None if hold is None else self.now + hold
            ask["locator"] = (f"{chr(65 + row)}{col + 1}", colour, until)
            ask["ident"] += 1
        elif roll < 0.62:
            ask["locator"] = None
        elif roll < 0.85:
            ask["brightness"] = self.rng.choice([1, 10, 35, 60, 100])
            ask["locate"] = self.rng.choice([1, 40, 100])
        else:
            ask["manual"] = not ask["manual"]

    def random_fault(self) -> None:
        f = self.faults
        key = self.rng.choice(sorted(self.boards))
        roll = self.rng.random()
        if roll < f.offline:
            if self.online[key]:
                self.go_offline(key)
            else:
                self.come_back(key)
        elif roll < f.offline + f.reboot:
            self.reboot(key)
        elif roll < f.offline + f.reboot + f.restart:
            self.restart()
        elif roll < f.offline + f.reboot + f.restart + f.legacy:
            self.legacy(key)

    # -- quiet

    def settle(self, seconds: float = 2400.0) -> None:
        """Every board back, a perfect network, Manual off, time passes."""
        self.faults = Faults()
        for location in self.asks:
            self.asks[location]["manual"] = False
        for key in self.boards:
            if not self.online[key]:
                self.come_back(key)
        self.advance(seconds)

    def reached(self) -> None:
        targets = self.targets()
        assert not self.ctrl.contested(self.now)
        for spec in self.specs:
            board = self.boards[spec.key]
            ask = self.asks[spec.rack.location]
            assert board.grid == ask["grid"].upper(), spec.key
            if ask["locator"] is None:
                assert board.locator is None, spec.key
            else:
                assert board.locator is not None and board.locator.bin == ask["locator"][0]
            assert board.levels == targets[spec.rack.location], spec.key
            assert not board.manual
            expected = "unconfirmed" if spec.legacy else "confirmed"
            assert self.ctrl.delivery(spec.key) == expected, spec.key


def run(seed: int, steps: int, faults: Faults, specs: list[BoardSpec] | None = None) -> World:
    world = World(random.Random(seed), faults, specs=specs or list(SPECS))
    world.advance(30)
    for _ in range(steps):
        world.random_ask()
        world.random_fault()
        world.advance(world.rng.choice([0.1, 0.5, 2.0, 6.0, 16.0]))
    world.settle()
    return world


# --- a cold start --------------------------------------------------------------


def test_cold_start_reaches_every_board_and_confirms():
    world = World(random.Random(1))
    world.asks["Rack 1"]["grid"] = "U" * RACK1.cells
    world.asks["Rack 2"]["grid"] = "R" * RACK2.cells
    world.advance(60)
    world.reached()


def test_until_a_board_answers_its_probe_and_open_it_is_at_its_maximum():
    world = World(random.Random(2))
    ctrl = world.ctrl
    for spec in SPECS:
        assert ctrl.range(spec.key).high * 1000 == pytest.approx(spec.max_ma - spec.standing_ma)
    assert ctrl.reserved_a() == pytest.approx(23.45)


# --- the randomized model --------------------------------------------------------


@pytest.mark.parametrize("seed", range(12))
def test_random_requests_on_a_lossy_reordering_network(seed):
    world = run(seed, 120, Faults(loss=0.2, max_delay=4.0))
    world.reached()


@pytest.mark.parametrize("seed", range(12))
def test_random_requests_with_offline_boards_and_reboots(seed):
    world = run(100 + seed, 120, Faults(loss=0.1, max_delay=3.0, offline=0.08, reboot=0.05))
    world.reached()
    assert world.events["Open"] > 3


@pytest.mark.parametrize("seed", range(10))
def test_random_requests_across_home_assistant_restarts(seed):
    world = run(200 + seed, 120, Faults(loss=0.1, max_delay=6.0, restart=0.04, reboot=0.02))
    world.reached()


@pytest.mark.parametrize("seed", range(6))
def test_legacy_actions_are_contained_and_repaired(seed):
    world = run(300 + seed, 80, Faults(loss=0.05, max_delay=2.0, legacy=0.08))
    world.reached()


def test_the_model_reaches_every_kind_of_delivery():
    totals: Counter = Counter()
    events: Counter = Counter()
    for seed in range(6):
        world = run(400 + seed, 120, Faults(loss=0.2, max_delay=6.0, offline=0.05, reboot=0.05))
        totals += world.verdicts
        events += world.events
    for kind in ("Paint", "Locate", "SetLevels", "Manual", "Open", "Probe"):
        assert sum(n for (k, _), n in totals.items() if k == kind) > 5, kind
    for kind in ("Paint", "Locate", "SetLevels"):
        assert totals[(kind, Verdict.APPLIED.value)] > 5, kind
        assert totals[(kind, Verdict.IDEMPOTENT.value)] > 0, kind
        assert totals[(kind, Verdict.REFUSED.value)] > 0, kind
    assert events["lost"] > 50


# --- the six wiring requirements (Gustav, 2026-12-17) ------------------------------


def owned_world(seed: int = 7) -> World:
    world = World(random.Random(seed))
    world.asks["Rack 1"]["grid"] = "U" * RACK1.cells
    world.asks["Rack 2"]["grid"] = "A" * RACK2.cells
    world.advance(60)
    world.reached()
    return world


def foreign_open(world: World, key: str, nonce: int) -> None:
    board = world.boards[key]
    board.accept(Open(board.boot, nonce))
    world._publish(key)


def test_losing_ownership_restores_the_maximum_at_once():
    world = owned_world()
    spec = SPECS[0]
    assert world.ctrl.range("1A").high * 1000 < spec.max_ma - spec.standing_ma
    foreign_open(world, "1A", 99)
    world.advance(0.5)
    assert world.ctrl.range("1A").high * 1000 == pytest.approx(spec.max_ma - spec.standing_ma)
    assert world.ctrl.delivery("1A") == "unknown"


def test_session_loss_cancels_its_retries():
    world = owned_world()
    world.faults = Faults(loss=1.0)  # nothing reaches the boards
    world.asks["Rack 1"]["grid"] = "R" * RACK1.cells
    world.advance(1.0)
    assert world.ctrl.outstanding("1A")
    world.faults = Faults()
    foreign_open(world, "1A", 99)
    world.advance(0.5)
    assert world.ctrl.outstanding("1A") == []
    sent: list = []
    original = world._send

    def spy(to_board, board, payload):
        sent.append((board, payload))
        original(to_board, board, payload)

    world._send = spy
    world.advance(RETRY_AFTER + RECOVER_AFTER + 1)
    lost_session = [
        p
        for b, p in sent
        if b == "1A" and isinstance(p, (Paint, Locate, SetLevels, Manual)) and p.session == 1
    ]
    assert lost_session == []


def contest(world: World, key: str) -> None:
    for nonce in (91, 92, 93):
        foreign_open(world, key, nonce)
        world.advance(1.0)


def test_contention_on_one_board_blocks_increases_on_both_racks():
    world = owned_world()
    contest(world, "R2")
    assert world.ctrl.contested(world.now)
    before = {spec.key: world.ctrl.range(spec.key).high for spec in SPECS}
    world.asks["Rack 1"]["grid"] = "W" * RACK1.cells  # brighter
    world.asks["Rack 1"]["brightness"] = 100
    world.advance(30)
    for spec in SPECS[:2]:
        assert world.ctrl.range(spec.key).high <= before[spec.key] + EPS
        assert world.boards[spec.key].grid == "U" * RACK1.cells
    # A decrease still goes.
    world.asks["Rack 1"]["grid"] = "." * RACK1.cells
    world.advance(30)
    assert world.boards["1A"].grid == "." * RACK1.cells


def test_contention_clears_after_ten_quiet_minutes_without_a_report():
    world = owned_world()
    contest(world, "R2")
    while not world.ctrl.session_owned("R2"):  # after the take-over back-off
        world.advance(0.5)
    held_from = world.now
    assert world.ctrl.contested(world.now)
    world.faults = Faults(loss=1.0)  # from now on no report reaches the controller
    world.advance(held_from + 590 - world.now)
    assert world.ctrl.contested(world.now)
    world.advance(20)
    assert not world.ctrl.contested(world.now)


def test_an_open_never_counts_as_confirmation():
    world = owned_world()
    world.blocked = {("1A", kind) for kind in ("Paint", "Locate", "SetLevels", "Manual")}
    world.restart()
    world.advance(30)
    # The new run owns a session on 1A and its report shows exactly the asked
    # picture and levels - but nothing was confirmed in this session.
    assert world.ctrl.session_owned("1A")
    assert world.ctrl.delivery("1A") == "pending"
    assert world.ctrl.delivery("1B") == "confirmed"
    world.blocked = set()
    world.advance(30)
    world.reached()


def test_reconciliation_costs_the_reported_picture_before_any_increase():
    world = owned_world()
    world.restart()
    world.advance(30)
    # The boards still showed the old run's picture, which the new run knows
    # (it is what the racks are asked for), so each is reserved at exactly
    # that once its session is owned, with no trip through dark.
    world.reached()
    assert world.ctrl.dark_recoveries == 0


def test_an_unknown_picture_is_recovered_through_dark():
    world = owned_world()
    world.legacy("1A")
    world.advance(30)
    world.reached()
    assert world.ctrl.dark_recoveries >= 1


def test_restart_over_budget_recovers_without_deadlock():
    world = World(random.Random(9))
    world.asks["Rack 1"]["grid"] = "U" * RACK1.cells
    world.asks["Rack 2"]["grid"] = "U" * RACK2.cells
    world.advance(60)
    world.reached()
    world.restart()
    assert world.ctrl.reserved_a() == pytest.approx(23.45)
    world.advance(60)
    world.reached()
    assert world.ctrl.reserved_a() <= BUDGET_A


def test_a_legacy_action_unconfirms_until_a_new_picture_and_levels_confirm():
    world = owned_world()
    same = world.targets()["Rack 1"]
    world.blocked = {("1A", kind) for kind in ("Paint", "Locate", "SetLevels", "Manual")}
    # Changes nothing on the strands, but the board does not judge (spec 7).
    world._send(True, "1A", Legacy("set_levels", levels=same))
    world.advance(10)
    assert world.ctrl.delivery("1A") == "unconfirmed"
    assert world.ctrl.range("1A").high * 1000 == pytest.approx(SPECS[0].max_illumination_ma)
    world.blocked = set()
    world.advance(30)
    world.reached()
    assert world.boards["1A"].legacy == 1


# --- fixed regressions -------------------------------------------------------


def test_rack2_gets_only_what_1a_confirmed_and_1b_offline_leave():
    """Gustav, 2026-12-17: 1A confirms dimming, 1B stays offline, Rack 2
    asks for full brightness. Rack 2 may only be sent what the confirmed and
    outstanding reservations leave - checked after every single delivery
    and every step - and gets the rest once 1B is back."""
    world = World(random.Random(11))
    world.asks["Rack 1"].update(grid="W" * RACK1.cells, brightness=100)
    world.advance(60)
    world.reached()
    lit_1b = world.ctrl.range("1B").high
    assert lit_1b > 4.0  # rack 1 takes most of the budget
    world.go_offline("1B")
    world.asks["Rack 2"].update(grid="W" * RACK2.cells, brightness=100)
    targets = world.targets()
    assert targets["Rack 1"].level < world.boards["1A"].levels.level  # the plan dims rack 1

    seen: list[tuple[float, float, float]] = []
    original = world.check

    def check(where: str) -> None:
        original(where)
        # The reservations themselves, not only what is drawn, stay in budget.
        assert world.ctrl.reserved_a() <= BUDGET_A + EPS, where
        assert world.ctrl.range("1B").high == pytest.approx(lit_1b)  # offline: kept
        seen.append((world.ctrl.range("1A").high, world.ctrl.range("R2").high, world.now))

    world.check = check
    world.advance(60)
    # 1A took the dimming and said so; 1B, offline, still counts as lit.
    assert world.ctrl.delivery("1A") == "confirmed"
    assert world.boards["1A"].levels == targets["Rack 1"]
    assert world.ctrl.delivery("1B") == "offline"
    room = BUDGET_A - standing_a() - world.ctrl.range("1A").high - lit_1b
    assert world.ctrl.range("R2").high <= room + EPS
    assert world.actual_ma("R2") / 1000 <= room + EPS
    # Rack 2 never got ahead of 1A's confirmed dimming.
    for high_1a, high_r2, _ in seen:
        assert standing_a() + high_1a + lit_1b + high_r2 <= BUDGET_A + EPS
    # Here that is about 1.4 A, less than Rack 2's picture at the planned
    # level: it waits, dark, and does not claim to be confirmed.
    needed = board_illumination_ma(SPECS[2], "W" * RACK2.cells, None, targets["Rack 2"]) / 1000
    assert room < needed
    assert world.boards["R2"].grid != "W" * RACK2.cells
    assert world.ctrl.delivery("R2") == "pending"
    # 1B comes back. Rack 2 may gain brightness only once 1B has reported
    # the dimming: until then 1B counts as lit as before, even with the
    # dimming on its way.
    stuck_r2 = world.ctrl.range("R2").high
    gains: list[tuple[float, float, int | None]] = []

    def check_back(where: str) -> None:
        original(where)
        assert world.ctrl.reserved_a() <= BUDGET_A + EPS, where
        r2 = world.ctrl.range("R2").high
        if r2 > stuck_r2 + EPS:
            reported = world.ctrl._boards["1B"].observed
            gains.append((r2, world.ctrl.range("1B").high, reported and reported.level))

    world.check = check_back
    world.come_back("1B")
    world.advance(60)
    assert gains, "Rack 2 got its brightness once 1B was back"
    for _, high_1b, level_1b in gains:
        assert high_1b < lit_1b - 0.5  # 1B's lower draw is what made room
        assert level_1b == targets["Rack 1"].level  # and 1B reported it
    world.check = original
    world.reached()


def test_no_stale_report_releases_a_current_reservation():
    world = owned_world()
    lit = world.ctrl.range("1A").high
    world.blocked = {("1A", kind) for kind in ("Paint", "SetLevels")}
    world.asks["Rack 1"]["grid"] = "." * RACK1.cells  # down: goes at once
    world.advance(1.0)
    world.asks["Rack 1"]["grid"] = "W" * RACK1.cells  # and up again
    world.advance(1.0)
    outstanding = world.ctrl.outstanding("1A")
    assert outstanding
    high = world.ctrl.range("1A").high
    assert high >= lit
    # A newer report that has not reached those numbers (the board answered
    # a probe meanwhile): nothing is released.
    board = world.boards["1A"]
    board.accept(Probe(board.boot, 4242))
    world._publish("1A")
    world.advance(0.5)
    assert world.ctrl.outstanding("1A") == outstanding
    assert world.ctrl.range("1A").high == pytest.approx(high)
    # A report from before (an older counter, equal or not): ignored.
    old = parse_report(board.reports[-3])
    world.ctrl.report("1A", old, world.now)
    assert world.ctrl.outstanding("1A") == outstanding
    # A report from another session with numbers at or above them: the
    # session is lost - the maximum, never a release.
    board.accept(Open(board.boot, 77))
    world._publish("1A")
    world.advance(0.5)
    assert world.ctrl.range("1A").high * 1000 == pytest.approx(SPECS[0].max_illumination_ma)
    world.blocked = set()
    world.advance(60)
    world.reached()


@pytest.mark.parametrize("how", ["session lost", "restart", "reboot"])
def test_a_locator_running_out_during_recovery(how):
    world = owned_world()
    world.asks["Rack 1"]["locator"] = ("C3", WHITE, world.now + 8.0)
    world.asks["Rack 1"]["ident"] += 1
    world.advance(4.0)
    assert world.boards["1A"].locator is not None
    if how == "session lost":
        foreign_open(world, "1A", 55)
    elif how == "restart":
        world.restart()
    else:
        world.reboot("1A")
    world.advance(6.0)  # the hold ends while 1A is being taken back
    assert world.asks["Rack 1"]["locator"] is None
    world.advance(60)
    world.reached()
    assert world.boards["1B"].locator is None


MIXED = [SPECS[0], SPECS[1], BoardSpec("R2", RACK2, 0, 7, 750.0, legacy=True)]


@pytest.mark.parametrize("seed", range(8))
def test_mixed_firmware_rack2_on_older_firmware(seed):
    """Rack 1 reports (0.0.48), rack 2 still runs 0.0.47: rack 2 settles by
    the 2 s schedule, never confirmed, and shares the budget."""
    faults = Faults(loss=0.15, max_delay=3.0, offline=0.05, reboot=0.05, restart=0.03)
    world = run(500 + seed, 120, faults, MIXED)
    world.reached()
    assert world.ctrl.delivery("R2") == "unconfirmed"
