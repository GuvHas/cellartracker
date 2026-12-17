"""A rack of older boards is two boards: rack 1 on 0.0.47 firmware.

Gustav's 19:39Z review, P1-1 and P1-2. The controller drives rack 1 as one
logical legacy rack ("rack:rack 1", every row); physically 1A (rows A-G) and
1B (rows H-N) each take the paint blueprint's calls when they take them. The
blueprint's run for each send is modelled as it runs in Home Assistant: in
parallel with other runs, board by board and call by call, checking before
each call that its send is still the rack's newest (the grid sensor's
``send``), sometimes held up for many seconds between calls, sometimes
stopped by a call that fails. A call lands on its board within two seconds
of being made, in the order the board was called (one API connection per
board). Only a run that made every call confirms its send.

After every call landing and every controller step:

* **Containment**: what the two boards draw together (the firmware oracle,
  every strand at its limit) is within the controller's reservation for the
  logical rack, both bounds.
* **Budget**: with standing current, within the budget - from a dark start.

Once nothing stalls or fails any more, both boards show what was asked.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

import pytest
from test_board_power_model import LOCATE_DEFAULT, RACK1, SPECS, firmware_draw

from cellar_tracker.board_power import BoardPower, BoardSpec, Want, WantLocator
from cellar_tracker.board_protocol import BoardModel, Legacy, Levels

EPS = 1e-6
LOGICAL = BoardSpec("rack:rack 1", RACK1, 0, 14, 1300.0, LOCATE_DEFAULT, legacy=True, din_column=1)
PHYSICAL = {"1A": SPECS[0], "1B": SPECS[1]}
WHITE = (255, 255, 255)
AMBIENT = (255, 140, 40)


@dataclass
class Faults:
    stall: float = 0.0  # a run held up between two calls (5-30 s)
    fail: float = 0.0  # a call that fails, stopping its run
    lost_ack: float = 0.0  # a run that made every call but confirms nothing
    fail_at: int = -1  # every run's call at this index fails (one board only)


@dataclass
class Run:
    op: int
    calls: list[tuple[str, Legacy]]
    at: float  # when its next call is made
    done: int = 0


@dataclass
class Rack:
    rng: random.Random
    order: tuple[str, str] = ("1A", "1B")
    budget: float = 14.0
    faults: Faults = field(default_factory=Faults)
    ambient: tuple[int, int, int] = WHITE
    now: float = 0.0
    send: int | None = None  # the grid sensor's newest send
    runs: list[Run] = field(default_factory=list)
    landings: list[tuple[float, int, str, Legacy]] = field(default_factory=list)
    acks: list[tuple[float, int]] = field(default_factory=list)
    fifo: dict[str, float] = field(default_factory=dict)
    seq: int = 0
    events: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.ctrl = BoardPower([LOGICAL], self.budget, first_op=1000)
        self.boards = {
            name: BoardModel(
                location="Rack 1",
                first_row=spec.first_row,
                row_count=spec.row_count,
                rack_rows=14,
                cols=13,
                boot=1 + i,
                ambient=self.ambient,
                locate_default=LOCATE_DEFAULT,
                strand_ma=1300,
                din_column=1,
            )
            for i, (name, spec) in enumerate(PHYSICAL.items())
        }
        for board in self.boards.values():
            board.accept(
                Legacy("replace_rack_levels", grid="." * RACK1.cells, levels=self.levels(1))
            )
        self.ask = Want("." * RACK1.cells, None, self.levels(1))

    def levels(self, level: int) -> Levels:
        return Levels(level, 100, self.ambient)

    def count(self, what: str) -> None:
        self.events[what] = self.events.get(what, 0) + 1

    # --- the invariants

    def drawn(self) -> tuple[float, float]:
        least = most = 0.0
        for name, board in self.boards.items():
            locator = board.locator_key()
            located = None if locator is None else (locator[0], locator[1])
            low, high = firmware_draw(PHYSICAL[name], board.grid, located, board.levels)
            least += low
            most += high
        return least, most

    def check(self, where: str) -> None:
        least, most = self.drawn()
        reserved = self.ctrl.range(LOGICAL.key)
        assert most <= reserved.high * 1000 + EPS, (where, self.now, most, reserved)
        assert least >= reserved.low * 1000 - EPS, (where, self.now, least, reserved)
        total = LOGICAL.standing_ma + most
        assert total <= self.budget * 1000 + EPS, (where, self.now, total)

    # --- the blueprint

    def _start(self, op: int, actions: list[Legacy]) -> None:
        self.send = op  # rack_power shows it before the event is fired
        calls = [(name, action) for name in self.order for action in actions]
        self.runs.append(Run(op, calls, self.now))

    def _call(self, run: Run) -> None:
        if self.send != run.op:
            self.count("superseded")
            self.runs.remove(run)
            return
        name, action = run.calls[run.done]
        if self.rng.random() < self.faults.fail or run.done == self.faults.fail_at:
            self.count("failed")
            self.runs.remove(run)
            return
        due = max(self.now + self.rng.uniform(0.0, 1.9), self.fifo.get(name, 0.0))
        due = min(due, self.now + 1.9)
        self.fifo[name] = due
        self.seq += 1
        self.landings.append((due, self.seq, name, action))
        run.done += 1
        if run.done == len(run.calls):
            self.runs.remove(run)
            if self.rng.random() < self.faults.lost_ack:
                self.count("unconfirmed")
            else:
                self.acks.append((self.now + self.rng.uniform(0.0, 0.3), run.op))
            return
        run.at = self.now + self.rng.uniform(0.0, 0.2)
        if self.rng.random() < self.faults.stall:
            self.count("stalled")
            run.at = self.now + self.rng.uniform(5.0, 30.0)

    # --- time

    def advance(self, seconds: float) -> None:
        end = self.now + seconds
        while self.now < end:
            step = min(end, math.floor(self.now * 4 + 1) / 4)
            for board in self.boards.values():
                board.tick(step - self.now)
            self.now = step
            for landing in sorted(x for x in self.landings if x[0] <= self.now):
                self.landings.remove(landing)
                self.boards[landing[2]].accept(landing[3])
                self.check("landing")
            for run in sorted(self.runs, key=lambda r: r.at):
                if run.at <= self.now and run in self.runs:
                    self._call(run)
            for ack in sorted(a for a in self.acks if a[0] <= self.now):
                self.acks.remove(ack)
                self.ctrl.dispatched(LOGICAL.key, ack[1], self.now)
            self.check("tick")
            if (self.now * 2) % 1 == 0:
                self.ctrl.want("Rack 1", self.ask)
                sent: dict[int, list[Legacy]] = {}
                for _, action in self.ctrl.step(self.now):
                    assert isinstance(action, Legacy)
                    sent.setdefault(action.op, []).append(action)
                for op, actions in sent.items():
                    self._start(op, actions)
                self.check("step")

    # --- asks

    def random_ask(self) -> None:
        roll = self.rng.random()
        cells = RACK1.cells
        if roll < 0.3:
            grid = self.rng.choice(["W" * 91 + "." * 91, "." * 91 + "W" * 91, "W" * cells])
        elif roll < 0.4:
            grid = "." * cells
        else:
            grid = "".join(self.rng.choice("RUPAN.W") for _ in range(cells))
        locator = None
        if self.rng.random() < 0.3:
            row, col = self.rng.randrange(14), self.rng.randrange(13)
            until = None if self.rng.random() < 0.2 else self.now + self.rng.choice([3, 10, 60])
            colour = self.rng.choice([(0, 0, 0), WHITE, (255, 0, 0)])
            locator = WantLocator(f"{'ABCDEFGHIJKLMN'[row]}{col + 1}", colour, until, self.now)
        level = self.rng.choice([1, 10, 25, 50, 100])
        if self.rng.random() < 0.1:
            # Manual control: what is shown stays (frozen), whatever was asked.
            self.ask = Want(self.ask.grid, self.ask.locator, self.ask.levels, manual=True)
            self.count("manual")
            return
        self.ask = Want(grid, locator, self.levels(level))


def run(seed: int, steps: int, faults: Faults, order=("1A", "1B"), budget=14.0) -> Rack:
    rack = Rack(random.Random(seed), order=order, budget=budget, faults=faults)
    rack.advance(10)
    for _ in range(steps):
        rack.random_ask()
        rack.advance(rack.rng.choice([0.25, 0.5, 2.0, 6.0, 20.0]))
    return rack


def settle(rack: Rack) -> None:
    """Nothing stalls or fails any more; ask for something that fits."""
    rack.faults = Faults()
    rack.ask = Want("W" * 91 + "." * 91, None, rack.levels(10 if rack.budget >= 8 else 1))
    rack.advance(400)
    for board in rack.boards.values():
        assert board.grid == rack.ask.grid
        assert board.levels == rack.ask.levels
    assert rack.ctrl.awaiting(LOGICAL.key) is None


# --- Gustav's reproductions -----------------------------------------------------


@pytest.mark.parametrize("order", [("1A", "1B"), ("1B", "1A")])
@pytest.mark.parametrize("first,second", [("lower", "upper"), ("upper", "lower")])
def test_moving_white_light_between_the_halves_in_either_order(order, first, second):
    halves = {"upper": "W" * 91 + "." * 91, "lower": "." * 91 + "W" * 91}
    rack = Rack(random.Random(1), order=order)
    rack.ask = Want(halves[first], None, rack.levels(25))
    rack.advance(30)
    assert rack.boards["1A"].grid + "" == halves[first]
    rack.ask = Want(halves[second], None, rack.levels(25))
    rack.advance(30)  # checked after every landing
    assert all(b.grid == halves[second] for b in rack.boards.values())


def test_a_run_stalled_before_lights_off_never_lights_a_half_after_it():
    """Send 1 (1B white) stalls after its call to 1A; Lights off goes out
    when the resend wait has passed, is confirmed and settles; send 1 then
    resumes - and makes no more calls."""
    rack = Rack(random.Random(2), budget=14.0)
    rack.advance(10)
    rack.ask = Want("." * 91 + "W" * 91, None, rack.levels(25))
    rack.faults = Faults(stall=1.0)
    rack.advance(1.0)
    rack.faults = Faults()
    rack.ask = Want("." * RACK1.cells, None, rack.levels(25))
    rack.advance(60)  # checked after every landing
    assert rack.events.get("superseded", 0) >= 1
    assert all(set(b.grid) == {"."} for b in rack.boards.values())


def test_manual_control_that_reached_only_1a_is_sent_again_until_both_have_it():
    """Gustav's re-review of 62c7916 (P2): the run calls 1A, then fails on
    1B. Unconfirmed, Manual control is sent again (a new number) until a run
    reaches both halves; nothing reserved is released by it."""
    rack = Rack(random.Random(3))
    rack.ask = Want("W" * 91 + "." * 91, None, rack.levels(10))
    rack.advance(20)
    rack.ask = Want(rack.ask.grid, None, rack.ask.levels, manual=True)
    rack.faults = Faults(fail_at=1)
    rack.advance(5)
    assert rack.boards["1A"].manual and not rack.boards["1B"].manual
    assert rack.ctrl.awaiting(LOGICAL.key) is not None, "raised as unconfirmed"
    high = rack.ctrl.range(LOGICAL.key).high
    rack.faults = Faults()
    rack.advance(30)
    assert all(b.manual for b in rack.boards.values())
    assert rack.ctrl.awaiting(LOGICAL.key) is None
    assert rack.ctrl.range(LOGICAL.key).high == pytest.approx(high)
    assert rack.events["failed"] >= 1


def test_lights_off_during_every_retry_wait_goes_at_once():
    """No confirmation ever comes back (no automation) for a bright send:
    Lights off asked during each of the 10, 20, 40 and 60 s waits goes out
    at the controller's next step."""
    for wait in range(4):
        rack = Rack(random.Random(4))
        rack.advance(10)
        rack.faults = Faults(lost_ack=1.0)
        rack.ask = Want("W" * 91 + "." * 91, None, rack.levels(10))
        rack.advance(3 + sum([10, 20, 40][:wait]))
        sent = rack.send
        rack.ask = Want("." * RACK1.cells, None, rack.levels(10))
        rack.advance(0.5)
        assert rack.send != sent, ("a new send at once", wait)
        rack.advance(2.5)  # its calls land (checked after every landing)
        assert all(set(b.grid) == {"."} for b in rack.boards.values()), wait


# --- randomized -----------------------------------------------------------------


@pytest.mark.parametrize("seed", range(10))
def test_random_sends_with_stalls_and_failures(seed):
    order = ("1A", "1B") if seed % 2 else ("1B", "1A")
    rack = run(1100 + seed, 80, Faults(stall=0.1, fail=0.05, lost_ack=0.05), order)
    settle(rack)


@pytest.mark.parametrize("seed", range(6))
def test_random_sends_on_tight_budgets(seed):
    budget = random.Random(seed).choice([2.0, 4.0, 8.0])
    rack = run(1200 + seed, 60, Faults(stall=0.1, fail=0.05), budget=budget)
    settle(rack)


def test_the_random_runs_reach_every_fault():
    seen: dict[str, int] = {}
    for seed in range(4):
        rack = run(1100 + seed, 80, Faults(stall=0.1, fail=0.05, lost_ack=0.05))
        for key, n in rack.events.items():
            seen[key] = seen.get(key, 0) + n
    assert {"superseded", "failed", "stalled", "unconfirmed", "manual"} <= set(seen), seen
