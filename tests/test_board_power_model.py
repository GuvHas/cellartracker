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

import copy
import math
import random
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path

import pytest

from cellar_tracker.board_power import (
    RECOVER_AFTER,
    RETRY_AFTER,
    BoardPower,
    BoardSpec,
    Want,
    WantLocator,
    bin_led_counts,
    board_bounds,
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
from cellar_tracker.board_report import BOOT_PICTURE, locate_colour, parse_report
from cellar_tracker.power import RackLoad, effective_levels
from cellar_tracker.racks import Rack, parse_bin

BUDGET_A = 14.0
AMBIENT = (255, 140, 40)
WHITE = (255, 255, 255)
#: The boards' colour_locate, used when a locate asks for r=g=b=0.
LOCATE_DEFAULT = (150, 120, 0)
RACK1 = Rack("Rack 1", 14, 13)
RACK2 = Rack("Rack 2", 7, 7)
SPECS = [
    BoardSpec("1A", RACK1, 0, 7, 1300.0, LOCATE_DEFAULT, din_column=1),
    BoardSpec("1B", RACK1, 7, 7, 1300.0, LOCATE_DEFAULT, din_column=1),
    BoardSpec("R2", RACK2, 0, 7, 750.0, LOCATE_DEFAULT, din_column=7),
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


# --- what a board actually draws: the firmware, written out again ----------
#
# Independent of board_power and power.py on purpose: what compose_cells,
# scale_colour, the pulsing locator (pulse_level / pulse_colour) and the
# strands' power limit do, from the board YAML. Only the LED geometry (each
# bin's share of a 95 mm bin at 60 LEDs/m) is the same arithmetic.

FIRMWARE_PALETTE = {
    "R": (0, 110, 0),  # colour_ready
    "U": (150, 55, 0),  # colour_urgent
    "P": (140, 0, 0),  # colour_past
    "A": (0, 45, 120),  # colour_aging
    "N": (35, 35, 35),  # colour_no_window
}
PULSE_FLOOR = 0.20  # locate_pulse_floor_pct
MA_PER_CHANNEL = 20.0  # led_ma_per_channel
IDLE_MA = 1.0


def firmware_scale(colour: tuple[int, int, int], level: int) -> tuple[int, ...]:
    at = min(100, max(1, level))
    return tuple(0 if v == 0 else max(1, (v * at + 50) // 100) for v in colour)


def firmware_pulse(colour: tuple[int, ...], level: float) -> tuple[int, ...]:
    return tuple(0 if v == 0 else min(255, max(1, int(v * level + 0.5))) for v in colour)


#: din_column of each board's YAML: where DIN enters every row. The firmware
#: mirrors the column first when it is not 1 (bin_first_led).
FIRMWARE_DIN = {"1A": 1, "1B": 1, "R2": 7}


def bin_led_count(rack: Rack, col: int, din: int) -> int:
    """LEDs logical column ``col`` owns, as bin_first_led counts them."""
    if din != 1:
        col = rack.cols - 1 - col

    def edge(k: int) -> int:
        return (2 * k * 95 * 60 + 999) // 2000

    return edge(col + 1) - edge(col)


@lru_cache(maxsize=65536)
def firmware_draw(
    spec: BoardSpec, grid: str, locator, levels: Levels, breathing: bool = True
) -> tuple[float, float]:
    """(least, most) illumination mA the board's strands draw showing this:
    a locator blacks out every other bin, its own bin breathes between the
    pulse floor and full; the other half of rack 1 is dark while it is lit."""
    rack = spec.rack
    cells = "." * rack.cells if grid == BOOT_PICTURE else grid.upper()
    least = most = 0.0
    for row in range(spec.first_row, spec.first_row + spec.row_count):
        din = FIRMWARE_DIN[spec.key]
        leds = sum(bin_led_count(rack, c, din) for c in range(rack.cols))
        low = high = leds * IDLE_MA
        for col in range(rack.cols):
            n = bin_led_count(rack, col, din)
            if locator is not None:
                cell = parse_bin(locator[0])
                if cell != (row, col):
                    continue
                full = firmware_scale(locator[1], levels.locate)
                dim = firmware_pulse(full, PULSE_FLOOR) if breathing else full
                low += n * MA_PER_CHANNEL * sum(dim) / 255
                high += n * MA_PER_CHANNEL * sum(full) / 255
                continue
            state = cells[row * rack.cols + col]
            colour = levels.ambient if state == "W" else FIRMWARE_PALETTE.get(state)
            if colour is not None:
                lit = n * MA_PER_CHANNEL * sum(firmware_scale(colour, levels.level)) / 255
                low += lit
                high += lit
        # The strand's power limit scales the whole row down past it.
        least += min(low, spec.strand_ma) - leds * IDLE_MA
        most += min(high, spec.strand_ma) - leds * IDLE_MA
    return least, most


def test_the_oracle_blanks_the_other_half_while_locating():
    levels = Levels(25, 100, AMBIENT)
    overview = "U" * RACK1.cells
    on_1a = ("A1", WHITE)
    low_1b, high_1b = firmware_draw(SPECS[1], overview, on_1a, levels)
    assert low_1b == high_1b == 0.0
    plain_low, plain_high = firmware_draw(SPECS[1], overview, None, levels)
    assert plain_low == plain_high > 2000  # about 2.1 A of overview on 1B
    low_1a, high_1a = firmware_draw(SPECS[0], overview, on_1a, levels)
    assert 0 < low_1a < high_1a  # the bin breathes


# --- the world ----------------------------------------------------------------


@dataclass
class Message:
    due: float
    order: int
    to_board: bool
    board: str
    payload: object
    run: int
    sent_at: float = 0.0


@dataclass
class Faults:
    loss: float = 0.0
    max_delay: float = 0.3
    offline: float = 0.0
    reboot: float = 0.0
    restart: float = 0.0
    legacy: float = 0.0
    # Older firmware, through the paint blueprint: a call that fails (nothing
    # sent, nothing confirmed), a send made but never confirmed.
    failed_call: float = 0.0
    unconfirmed: float = 0.0
    # 0.0.48 boards, through board_dispatch: a call that fails, and a
    # command dropped from the queue before its call (stage 5 diagnostics).
    v2_failed: float = 0.0
    v2_dropped: float = 0.0
    # A dispatcher of its own (re-review of c9600dc): a queue per board,
    # one call at a time, each call completing, failing or timing out
    # later, after more commands were queued; some go to no action.
    async_dispatch: bool = False
    v2_no_action: float = 0.0


#: Health counters that only grow within one controller's run.
COUNTERS = (
    "sent", "retried", "failed", "timed_out", "dropped", "outside_actions", "slow_confirmations",
)  # fmt: skip
#: Waits that are no communication failure (docs 8.7 section 3).
NOT_FAILING = ("power_budget", "contested", "topology_incomplete", "awaiting_request")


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
    budget: float = BUDGET_A
    external_a: float = 0.0
    external_peak_at_action: float = 0.0
    pending_draw: dict[str, float] = field(default_factory=dict)
    # A board changed from outside: the same board without the outside
    # actions (every other command still lands on it), and what it drew
    # under Manual control - the world the controller admitted against.
    shadow: dict[str, BoardModel] = field(default_factory=dict)
    shadow_frozen: dict[str, tuple] = field(default_factory=dict)
    # When the controller first had the report of each changed board: a
    # command decided before then may still land and raise it.
    known_at: dict[str, float] = field(default_factory=dict)
    # How often the no-rise-while-over-budget recovery check ran.
    recovery_checks: int = 0
    # The highest total any outside action caused (never reset).
    outside_peak: float = 0.0
    # How many of the controller's decisions were checked while it knew the
    # racks were over budget.
    admission_checks: int = 0
    # Commands the network drops on purpose: (board, command type name).
    blocked: set[tuple[str, str]] = field(default_factory=set)
    _asked: str = ""
    resync: set[str] = field(default_factory=set)
    legacy_pending: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Legacy actions from outside the controller (an automation).
    # Kept, not their ids: a freed action's id can come back on a new command.
    outside: list[object] = field(default_factory=list)
    specs: list[BoardSpec] = field(default_factory=lambda: list(SPECS))
    # What the boards' firmware actually has (strand limits): the controller's
    # specs may know less (unknown limit: full white) - never more.
    firmware: list[BoardSpec] | None = None
    ambient: tuple[int, int, int] = AMBIENT
    fifo: dict[str, float] = field(default_factory=dict)
    # The blueprint's confirmations on their way: (due, board, send number).
    acks: list[tuple[float, str, int]] = field(default_factory=list)
    # Sends whose run stopped at a failed call, or that go unconfirmed: the
    # blueprint makes no later call of a stopped run and confirms neither.
    stopped: set[tuple[str, int]] = field(default_factory=set)
    unacked: set[tuple[str, int]] = field(default_factory=set)
    _targets: dict[str, Levels] = field(default_factory=dict)
    # Diagnostics seen at the previous check, per (run, board).
    _health: dict[tuple[int, str], dict] = field(default_factory=dict)
    diagnostic_checks: int = 0
    # The asynchronous dispatcher: each board's queue (command, enqueued at)
    # and its call in flight (command, done at, outcome).
    dq: dict[str, list[tuple[object, float]]] = field(default_factory=dict)
    inflight: dict[str, tuple[object, float, str]] = field(default_factory=dict)
    queue_checks: int = 0

    def __post_init__(self) -> None:
        self.boards: dict[str, BoardModel] = {}
        self.spec = {spec.key: spec for spec in self.specs}
        self.fw = {spec.key: spec for spec in (self.firmware or self.specs)}
        for spec in self.fw.values():
            self.boards[spec.key] = BoardModel(
                location=spec.rack.location,
                first_row=spec.first_row,
                row_count=spec.row_count,
                rack_rows=spec.rack.rows,
                cols=spec.rack.cols,
                boot=self._boot(),
                ambient=self.ambient,
                locate_default=LOCATE_DEFAULT,
                strand_ma=int(spec.strand_ma),
                din_column=FIRMWARE_DIN[spec.key],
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
            self.budget,
            external_a=self.external_a,
            reports=ReportTracker(nonce=lambda: rng.randrange(1, 2**31)),
            sessions=SessionTracker(nonce=lambda: rng.randrange(1, 2**31)),
            first_op=1_000_000 * self.run,  # distinct per run, rng untouched
        )

    # -- what is asked

    def _manual_reserved(self) -> float:
        """What the boards of racks under Manual control keep reserved, as
        rack_power works the others' levels out: their standing current and
        their highest illumination."""
        return sum(
            spec.standing_ma / 1000 + self.ctrl.range(spec.key).high
            for spec in self.specs
            if self.asks[spec.rack.location]["manual"]
        )

    def feeds(self, location: str) -> tuple:
        """Each row's feed end from the board drawing it: the planner uses
        the same geometry as the controller's admission."""
        rack = RACKS[location]
        out: list = [None] * rack.rows
        for spec in self.specs:
            if spec.rack.location == location:
                for r in range(spec.first_row, spec.first_row + spec.row_count):
                    out[r] = spec.din_column
        return tuple(out)

    def targets(self) -> dict[str, Levels]:
        """Each rack's levels: one common factor over the automatic racks in
        what the Manual racks and the external reservation leave (power.py);
        a rack under Manual control keeps the levels it had."""
        loads = {}
        for location, ask in self.asks.items():
            if ask["manual"]:
                continue
            cell = None
            if ask["locator"] is not None:
                cell = parse_bin(ask["locator"][0])
            loads[location] = RackLoad(
                RACKS[location],
                ask["grid"],
                ask["brightness"],
                cell,
                ask["locate"],
                fixed=None,
                feeds=self.feeds(location),
            )
        room = self.budget - self.external_a - self._manual_reserved()
        levels = effective_levels(loads, self.ambient, room) if loads else {}
        out = {}
        for location, ask in self.asks.items():
            if location in levels:
                out[location] = Levels(levels[location], ask["locate"], self.ambient)
            else:
                out[location] = self._targets.get(
                    location, Levels(100, ask["locate"], self.ambient)
                )
        return out

    def push_wants(self, force: bool = False) -> None:
        for ask in self.asks.values():
            locator = ask["locator"]
            if locator is not None and locator[2] is not None and locator[2] <= self.now:
                ask["locator"] = None
        asked = repr(self.asks) + repr(round(self._manual_reserved(), 3))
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
        if old and isinstance(payload, Legacy) and payload.op:
            # The controller's send, made by the paint blueprint: a call to
            # a board that is not there fails; a failed call is confirmed
            # by nothing; a send made may still go unconfirmed (an older
            # blueprint, an automation that stopped halfway).
            run = (board, payload.op)
            if run in self.stopped:
                return  # the run stopped at an earlier call of this send
            if not self.online[board] or self.rng.random() < self.faults.failed_call:
                self.events["failed_call"] += 1
                self.stopped.add(run)
                self.acks = [a for a in self.acks if (a[1], a[2]) != run]
                return
            if run in self.unacked or self.rng.random() < self.faults.unconfirmed:
                if run not in self.unacked:
                    self.events["unconfirmed"] += 1
                self.unacked.add(run)
                self.acks = [a for a in self.acks if (a[1], a[2]) != run]
            else:
                # One confirmation per send, after its last call.
                self.acks = [a for a in self.acks if (a[1], a[2]) != run]
                self.acks.append((self.now + self.rng.uniform(0.0, 0.3), board, payload.op))
        if old and self.online[board]:
            # 0.0.47's limit, kept here: its schedule assumes every action
            # lands, in order, within two seconds of the call.
            due = max(
                self.now + self.rng.uniform(0.0, min(self.faults.max_delay, 1.5)),
                self.fifo.get(board, 0.0),
            )
            due = min(due, self.now + 1.9)
            self.fifo[board] = due
            self.order += 1
            self.queue.append(
                Message(due, self.order, to_board, board, payload, self.run, self.now)
            )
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
        self.queue.append(
            Message(self.now + delay, self.order, to_board, board, payload, self.run, self.now)
        )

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
        outside = any(message.payload is action for action in self.outside)
        if outside and key not in self.shadow:
            self.shadow[key] = copy.deepcopy(board)
            if key in self.frozen:
                self.shadow_frozen[key] = self.frozen[key]
        elif not outside and key in self.shadow:
            self._accept(self.shadow[key], self.shadow_frozen, key, message.payload)
        verdict = self._accept(board, self.frozen, key, message.payload)
        if outside:
            # Outside the controller: contained only once it has seen it.
            self.legacy_pending[key] = (board.boot, board.counter)
            drawn = sum(self.actual(k)[1] for k in self.boards)
            total = (standing_a() + self.external_a) * 1000 + drawn
            self.external_peak_at_action = max(self.external_peak_at_action, total)
            self.outside_peak = max(self.outside_peak, total)
            self.pending_draw[key] = self.actual(key)[1]  # a new starting point
        elif key in self.legacy_pending and message.sent_at < self.known_at.get(key, math.inf):
            # Decided before the controller knew of the outside action: it
            # may land now and raise the board.
            self.pending_draw[key] = self.actual(key)[1]
        self.verdicts[(type(message.payload).__name__, verdict.value)] += 1
        self._publish(key)

    def _accept(
        self, board: BoardModel, frozen: dict[str, tuple], key: str, command: object
    ) -> Verdict:
        """``board`` takes ``command``; under Manual control its strands keep
        what they drew when it began."""
        before = self._drawn(board)
        was_manual = board.manual
        verdict = board.accept(command)
        if board.manual and not was_manual:
            frozen[key] = before
        if not board.manual:
            frozen.pop(key, None)
        return verdict

    def advance(self, seconds: float) -> None:
        """Let time pass in small steps: deliveries, holds, the controller."""
        end = self.now + seconds
        while True:
            due = [m for m in self.queue if m.due <= end]
            step_to = min([m.due for m in due] + [math.floor(self.now * 2 + 1) / 2, end])
            # The shadows keep the same time as their boards: a hold runs
            # out on both.
            for board in [*self.boards.values(), *self.shadow.values()]:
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
            for ack in sorted(a for a in self.acks if a[0] <= self.now):
                self.acks.remove(ack)
                # Whichever run is current: an earlier run's numbers must
                # match nothing in this one.
                self.ctrl.dispatched(ack[1], ack[2], self.now)
            self.push_wants()
            over = self._overrun_known()
            for key, command in self.ctrl.step(self.now):
                if over:
                    self._check_admission(key, command)
                self.events[type(command).__name__] += 1
                if not self.spec[key].legacy and self.faults.async_dispatch:
                    self.dq.setdefault(key, []).append((command, self.now))
                    continue
                if not self.spec[key].legacy and self._dispatch_fails(key, command):
                    continue
                self._send(True, key, command)
            if self.faults.async_dispatch:
                self._pump()
            self.check("step")
            self.check_diagnostics()
            if self.now >= end:
                return

    def _dispatch_fails(self, key: str, command: object) -> bool:
        """board_dispatch's part: a command dropped before its call, or a
        call that fails, never reaches the board; a call made is told."""
        f = self.faults
        if f.v2_dropped and self.rng.random() < f.v2_dropped:
            self.events["v2_dropped"] += 1
            reason = self.rng.choice(["dropped", "superseded", "expired"])
            self.ctrl.call_failed(key, command, self.now, reason)
            return True
        if f.v2_failed and self.rng.random() < f.v2_failed:
            # The call starts, then fails (as board_dispatch tells it).
            self.events["v2_failed"] += 1
            self.ctrl.called(key, command, self.now)
            self.ctrl.call_failed(key, command, self.now, "call_failed")
            return True
        self.ctrl.called(key, command, self.now)
        return False

    def _pump(self) -> None:
        """board_dispatch, asynchronously: a call ends (made, failed or timed
        out) after others were queued; then the next copy goes, is dropped
        before its call, or finds no action."""
        f = self.faults
        for key in sorted(self.dq):
            while True:
                flight = self.inflight.get(key)
                if flight is not None:
                    command, done_at, outcome = flight
                    if self.now < done_at:
                        break
                    del self.inflight[key]
                    self.events["call_" + outcome] += 1
                    if outcome == "ok":
                        self._send(True, key, command)
                    elif outcome == "failed":
                        self.ctrl.call_failed(key, command, self.now, "call_failed")
                    else:  # timed out: it may still have landed
                        self.ctrl.call_failed(key, command, self.now, "timed_out")
                        if self.rng.random() < 0.5:
                            self._send(True, key, command)
                    continue
                if not self.dq[key]:
                    break
                command, _ = self.dq[key].pop(0)
                roll = self.rng.random()
                if roll < f.v2_dropped:
                    self.events["v2_dropped"] += 1
                    reason = self.rng.choice(["superseded", "expired", "dropped"])
                    self.ctrl.call_failed(key, command, self.now, reason)
                    continue
                if roll < f.v2_dropped + f.v2_no_action:
                    self.events["v2_no_action"] += 1
                    self.ctrl.call_failed(key, command, self.now, "no_action")
                    continue
                self.ctrl.called(key, command, self.now)
                took = self.rng.choice([0.0, 0.2, 1.0, 3.0, 11.0])
                outcome = "timed_out" if took > 10 else (
                    "failed" if self.rng.random() < f.v2_failed else "ok"
                )  # fmt: skip
                self.inflight[key] = (command, self.now + took, outcome)

    def check_queue(self, key: str) -> None:
        """The diagnostics' queue is the dispatcher's: every copy the
        controller counts waits there with the same enqueue time, and every
        copy waiting there for a command still outstanding is counted."""
        self.queue_checks += 1
        outstanding = self.ctrl._boards[key].outstanding
        counted = [(c, t) for o in outstanding for c, t in o.copies]
        waiting = list(self.dq.get(key, []))
        for command, at in counted:
            match = next(
                (i for i, (c, t) in enumerate(waiting) if same(c, command) and t == at), None
            )
            assert match is not None, (key, command, at, waiting)
            del waiting[match]
        for command, _ in waiting:
            assert not any(
                same(o.command, command) or any(same(c, command) for c, _ in o.copies)
                for o in outstanding
            ), (key, command, "waits in the queue, not counted")
        h = self.ctrl.health(key, self.now)
        assert h["queued"] == len(counted)
        assert h["queued_since"] == min((t for _, t in counted), default=None)

    # -- diagnostics (stage 5, docs 8.7)

    def check_diagnostics(self) -> None:
        """What the diagnostics say agrees with the controller's own state,
        and holds over time: a failure keeps its original time, counters
        only grow within a run, timing only comes from calls made."""
        self.diagnostic_checks += 1
        for spec in self.specs:
            key = spec.key
            h = self.ctrl.health(key, self.now)
            delivery = self.ctrl.delivery(key)
            assert h["delivery"] == delivery, (key, h)
            reserved = spec.standing_ma / 1000 + self.ctrl.range(key).high
            assert h["reserved_a"] == pytest.approx(reserved), (key, h)
            if delivery in ("confirmed", "offline"):
                assert h["pending_reason"] is None, (key, h)
            previous = self._health.get((self.run, key))
            self._health[(self.run, key)] = h
            if spec.legacy:
                if h["next_resend_at"] is not None:
                    assert h["awaiting_since"] is not None or h["manual_delivery"] == "waiting"
                continue
            # Queue membership is not the reservation: a command dropped
            # before its call stays outstanding, queued nowhere. This world's
            # dispatcher gives every copy an outcome at once.
            if self.faults.async_dispatch:
                self.check_queue(key)
            else:
                assert h["queued"] == 0 and h["queued_since"] is None, (key, h)
            assert h["unanswered"] <= h["outstanding"], (key, h)
            if delivery == "offline":
                assert h["failing_since"] is None, (key, h)
            if h["failing_since"] is not None:
                assert h["failing_since"] <= self.now
                assert h["pending_reason"] not in NOT_FAILING, (key, h)
                # Blamed only for what reached it: a call made, a call that
                # failed, or a session that does not open.
                assert h["pending_reason"] != "awaiting_dispatch", (key, h)
                if h["pending_reason"] == "awaiting_report":
                    assert h["unanswered"] >= 1, (key, h)
                if previous is not None and previous["failing_since"] is not None:
                    # The same failure keeps its original time; a new one
                    # (the board recovered in between) starts later, never
                    # from a stale origin.
                    assert h["failing_since"] >= previous["failing_since"], (key, previous, h)
            if h["last_confirmation_ms"] is not None:
                assert h["sent"] >= 1, (key, h)
                assert h["slowest_confirmation_ms"] >= h["last_confirmation_ms"] >= 0
            if h["slow_confirmations"]:
                assert h["slowest_confirmation_ms"] > SLOW_MS, (key, h)
            if previous is not None:
                for name in COUNTERS:
                    assert h[name] >= previous[name], (key, name, previous, h)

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
        self._forget_outside(key)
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
        # A new link, a new dispatcher: the old one's queue goes with it.
        self.dq.clear()
        self.inflight.clear()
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
        action = Legacy("light_rack", grid=grid)
        self.outside.append(action)
        self._send(True, key, action)

    # -- the invariants

    def actual(self, key: str) -> tuple[float, float]:
        """(least, most) the board draws now, over the breath of a locator.
        Under Manual control the strands keep what they showed when it began
        (a locator held at whatever point of its breath it was)."""
        board = self.boards[key]
        grid, locator, levels = self.frozen.get(key, self._drawn(board))
        located = None if locator is None else (locator[0], locator[1])
        return firmware_draw(self.fw[key], grid, located, levels)

    def actual_ma(self, key: str) -> float:
        return self.actual(key)[1]

    def _unreported(self, key: str) -> bool:
        """An outside legacy action the controller has not had a report of."""
        pending = self.legacy_pending.get(key)
        seen = self.ctrl.reports.current(key)
        return bool(pending) and (seen is None or (seen.boot, seen.counter) < pending)

    def _unseen_reboot(self, key: str) -> bool:
        """The board restarted (dark) and the controller has not seen it yet:
        it can only draw less than the controller thinks."""
        if self.spec[key].legacy:
            # No reports: a restart is seen only when it is reachable again.
            return not self.online[key]
        seen = self.ctrl.reports.current(key)
        return seen is not None and seen.boot != self.boards[key].boot

    def _overrun_known(self) -> bool:
        """The racks are over budget because of an outside action, and the
        controller has every changed board's report."""
        if not self.legacy_pending or any(self._unreported(k) for k in self.legacy_pending):
            return False
        total = (standing_a() + self.external_a) * 1000
        total += sum(self.actual(k)[1] for k in self.boards)
        return total > self.budget * 1000 + EPS

    def _after(self, key: str, command: object) -> float | None:
        """The most ``key`` would draw with ``command`` landing on what it
        shows now (the firmware's own verdict on it); None if it would go on
        drawing exactly what it does."""
        board = copy.deepcopy(self.boards[key])
        board.accept(command)
        if board.manual or self._drawn(board) == self._drawn(self.boards[key]):
            return None  # the strands keep what they show
        grid, locator, levels = self._drawn(board)
        located = None if locator is None else (locator[0], locator[1])
        return firmware_draw(self.fw[key], grid, located, levels)[1]

    def _check_admission(self, key: str, command: object) -> None:
        """Admission checked on its own, not through the accounting: once the
        controller knows of the overrun, what it decides to send - a new
        command or a retry - either leaves the board drawing what it does or
        takes it to no more than the least it draws now (a breathing locator
        at its floor). Commands decided earlier may still land."""
        if isinstance(command, (Probe, Open)):
            return
        self.admission_checks += 1
        least = self.actual(key)[0]
        after = self._after(key, command)
        assert after is None or after <= least + EPS, (
            "admitted",
            key,
            type(command).__name__,
            after,
            least,
        )

    def check(self, where: str) -> None:
        total = standing_a() * 1000 + self.external_a * 1000
        for key in self.boards:
            least, most = self.actual(key)
            total += most
            if self._unreported(key):
                continue  # explicitly unknown to the controller, for now
            reserved = self.ctrl.range(key)
            assert most <= reserved.high * 1000 + EPS, (where, key, most, reserved)
            if not self._unseen_reboot(key):
                assert least >= reserved.low * 1000 - EPS, (where, key, least, reserved)
        budget = self.budget * 1000 + EPS
        for key in list(self.legacy_pending):
            # Reconciled: the controller has the report and its own
            # picture and levels confirmed above it.
            if not self._unreported(key) and self.ctrl.delivery(key) in ("pending", "confirmed"):
                del self.legacy_pending[key]
                self._forget_outside(key)
            elif not self._unreported(key):
                self.known_at.setdefault(key, self.now)
        if self.legacy_pending:
            # An outside action may have taken the racks over budget before
            # the controller could know. Two things hold until it has
            # reconciled the board. The world without the outside actions -
            # each changed board counted at what its shadow (the same board,
            # every other command landed on it) draws, if that is less -
            # stays within budget: commands in flight may still land on
            # either. And while over budget a changed board never draws more
            # than it did at the previous check, except where a command
            # decided before the controller knew lands (recovery only takes
            # it down). What the controller decides once it knows is checked
            # on its own (_check_admission).
            others = total - sum(
                self.actual(key)[1] - min(self.actual(key)[1], self._shadow_ma(key))
                for key in self.legacy_pending
            )
            assert others <= budget, (where, total, others)
            for key in self.legacy_pending:
                most = self.actual(key)[1]
                before = self.pending_draw.get(key)
                if total > budget and before is not None and where != "tick":
                    # (On a tick only the board's own clock moved: a hold
                    # running out shows what was painted under it.)
                    self.recovery_checks += 1
                    assert most <= before + EPS, (where, key, most, before)
                self.pending_draw[key] = most
            return
        self.external_peak_at_action = 0.0
        self.pending_draw.clear()
        for key in list(self.shadow):
            self._forget_outside(key)
        assert total <= budget, (where, total)

    def _forget_outside(self, key: str) -> None:
        self.shadow.pop(key, None)
        self.shadow_frozen.pop(key, None)
        self.known_at.pop(key, None)

    def _shadow_ma(self, key: str) -> float:
        """The most ``key`` would draw had no outside action landed on it."""
        shadow = self.shadow[key]
        grid, locator, levels = self.shadow_frozen.get(key, self._drawn(shadow))
        located = None if locator is None else (locator[0], locator[1])
        return firmware_draw(self.fw[key], grid, located, levels)[1]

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

    def settle(self, seconds: float = 2400.0, keep_manual: bool = False) -> None:
        """Every board back, a perfect network, Manual off, time passes (the
        same dispatcher: an asynchronous one keeps its slow calls)."""
        self.faults = Faults(async_dispatch=self.faults.async_dispatch)
        for location in self.asks:
            if not keep_manual:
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
            expected = "unconfirmed" if spec.legacy else "confirmed"
            if ask["manual"]:
                # Left under Manual control: it says so, and nothing was
                # repainted over the rows set by hand.
                assert board.manual, spec.key
                assert self.ctrl.delivery(spec.key) == expected, spec.key
                continue
            assert board.grid == ask["grid"].upper(), spec.key
            if ask["locator"] is None:
                assert board.locator is None, spec.key
            else:
                assert board.locator is not None and board.locator.bin == ask["locator"][0]
            assert board.levels == targets[spec.rack.location], spec.key
            assert not board.manual
            assert self.ctrl.delivery(spec.key) == expected, spec.key


def run(
    seed: int,
    steps: int,
    faults: Faults,
    specs: list[BoardSpec] | None = None,
    *,
    budget: float = BUDGET_A,
    external_a: float = 0.0,
    keep_manual: bool = False,
    firmware: list[BoardSpec] | None = None,
    world_type: type[World] | None = None,
) -> World:
    world = (world_type or World)(
        random.Random(seed),
        faults,
        specs=specs or list(SPECS),
        budget=budget,
        external_a=external_a,
        firmware=firmware,
    )
    world.advance(30)
    for _ in range(steps):
        world.random_ask()
        world.random_fault()
        world.advance(world.rng.choice([0.1, 0.5, 2.0, 6.0, 16.0]))
    world.settle(keep_manual=keep_manual)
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

#: The slow-confirmation threshold, in ms (board_power.SLOW_CONFIRMATION).
SLOW_MS = 5000


def same(a, b) -> bool:
    """board_power._same: the same command, a retry included."""
    return type(a) is type(b) and all(
        getattr(a, name, None) == getattr(b, name, None)
        for name in ("boot", "session", "pseq", "lseq")
    )


@pytest.mark.parametrize("seed", range(8))
def test_diagnostic_queue_matches_an_asynchronous_dispatcher(seed):
    """Re-review of c9600dc: calls complete, fail or time out after more
    commands were queued; some are dropped or find no action before their
    call. The diagnostics' queue membership and oldest enqueue time match
    the dispatcher's queue throughout, alongside the power invariants."""
    faults = Faults(
        loss=0.1, max_delay=2.0, offline=0.04, reboot=0.04, restart=0.02,
        v2_failed=0.1, v2_dropped=0.1, v2_no_action=0.05, async_dispatch=True,
    )  # fmt: skip
    world = run(seed, 120, faults)
    world.reached()
    assert world.queue_checks > 100
    assert world.events["call_timed_out"] and world.events["call_failed"]


@pytest.mark.parametrize("seed", range(8))
def test_diagnostics_stay_consistent_with_failing_and_dropped_calls(seed):
    """Review of 09d111f: the randomized model checks diagnostic consistency
    alongside the power invariants, with calls failing and commands dropped
    before their call (board_dispatch), loss, reboots and restarts."""
    faults = Faults(
        loss=0.15, max_delay=3.0, offline=0.05, reboot=0.05, restart=0.02,
        v2_failed=0.1, v2_dropped=0.1,
    )  # fmt: skip
    world = run(seed, 120, faults)
    world.reached()
    assert world.diagnostic_checks > 100
    assert world.events["v2_dropped"] and world.events["v2_failed"]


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
    for seed in range(16):  # refused locates are rare (a few per 10 runs)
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
    lost = {o.session for o in world.ctrl.outstanding("1A")}
    foreign_open(world, "1A", 99)
    world.advance(0.5)
    assert not [o for o in world.ctrl.outstanding("1A") if o.session in lost]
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


MIXED = [
    SPECS[0],
    SPECS[1],
    BoardSpec("R2", RACK2, 0, 7, 750.0, LOCATE_DEFAULT, legacy=True, din_column=7),
]


@pytest.mark.parametrize("seed", range(8))
def test_mixed_firmware_rack2_on_older_firmware(seed):
    """Rack 1 reports (0.0.48), rack 2 still runs 0.0.47: rack 2 settles by
    the 2 s schedule, never confirmed, and shares the budget."""
    faults = Faults(loss=0.15, max_delay=3.0, offline=0.05, reboot=0.05, restart=0.03)
    world = run(500 + seed, 120, faults, MIXED)
    world.reached()
    assert world.ctrl.delivery("R2") == "unconfirmed"


def test_cancelling_a_locator_is_not_a_decrease_on_the_half_it_blanked():
    """Review P1: a locator on A1 blanks all of 1B (rows H-N), though the
    overview is still stored. Cancelling it lights 1B's seven rows: never a
    provable decrease, so it must wait while a board is contested."""
    world = World(random.Random(21))
    world.asks["Rack 1"].update(grid="U" * RACK1.cells, brightness=25)
    world.advance(60)
    world.asks["Rack 1"]["locator"] = ("A1", WHITE, None)
    world.asks["Rack 1"]["ident"] += 1
    world.advance(30)
    world.reached()
    assert world.actual("1B") == (0.0, 0.0)
    # The overview is not drawn: the least 1B may draw is nothing. (The most
    # still counts the overview, which the hold ending would bring back.)
    assert world.ctrl.range("1B").low == 0.0
    contest(world, "R2")
    assert world.ctrl.contested(world.now)
    world.asks["Rack 1"]["locator"] = None
    world.advance(30)
    assert world.ctrl.contested(world.now)
    assert world.boards["1B"].locator is not None
    assert world.actual("1B")[1] == 0.0
    # Once the contest is over it goes.
    world.advance(1800)
    world.reached()


def test_no_brighter_retry_while_contested():
    """Review P2: a brighter picture lost on its way, then a board becomes
    contested: its retry is an increase too and waits, its reservation
    kept, and goes once the contest is over."""
    world = owned_world()
    dark = "." * RACK1.cells
    world.asks["Rack 1"]["grid"] = dark
    world.advance(30)
    world.reached()
    world.blocked = {("1A", "Paint")}
    world.asks["Rack 1"]["grid"] = "W" * RACK1.cells
    world.advance(0.5)
    pending = [c for c in world.ctrl.outstanding("1A") if isinstance(c, Paint)]
    assert pending and pending[-1].grid == "W" * RACK1.cells
    reserved = world.ctrl.range("1A").high
    world.blocked = set()
    sent: list = []
    original = world._send

    def spy(to_board, board, payload):
        if world.ctrl.contested(world.now):
            sent.append((board, payload))
        original(to_board, board, payload)

    world._send = spy
    contest(world, "R2")
    world.advance(20)
    assert world.ctrl.contested(world.now)
    brighter = [p for b, p in sent if b == "1A" and getattr(p, "grid", dark) != dark]
    assert brighter == []
    assert world.ctrl.range("1A").high == pytest.approx(reserved)  # still reserved
    assert world.boards["1A"].grid == dark
    world._send = original
    world.advance(1800)
    world.reached()


# --- more of the space (review round 2) -------------------------------------


def plan_fits(world: World) -> bool:
    """Whether what every rack is asked for fits the budget at its planned
    levels, as each board would show it (the locator or the picture)."""
    targets = world.targets()
    total = standing_a() + world.external_a
    for spec in world.specs:
        ask = world.asks[spec.rack.location]
        if ask["manual"]:
            total += world.ctrl.range(spec.key).high
            continue
        levels = targets[spec.rack.location]
        states = [board_bounds(spec, ask["grid"].upper(), None, levels)[0]]
        if ask["locator"] is not None:
            bin_id, colour, _ = ask["locator"]
            located = (bin_id, locate_colour(colour, LOCATE_DEFAULT), 0, 0)
            states.append(board_bounds(spec, ask["grid"].upper(), located, levels)[0])
        total += (sum(max(rows) for rows in zip(*states, strict=True)) - spec.standing_ma) / 1000
    return total <= world.budget + EPS


def settled_or_quiet(world: World) -> None:
    """Either everything is reached, or - when the plan cannot fit - the
    controller has stopped sending: no endless waiting loop through dark."""
    if plan_fits(world):
        world.reached()
        return
    before = sum(n for kind, n in world.events.items() if kind in ("Paint", "Locate", "SetLevels"))
    world.advance(600)
    after = sum(n for kind, n in world.events.items() if kind in ("Paint", "Locate", "SetLevels"))
    assert after - before <= 3, "still sending with nothing able to change"


@pytest.mark.parametrize("seed", range(8))
def test_budgets_near_the_floor(seed):
    rng = random.Random(600 + seed)
    budget = rng.choice([1.9, 2.0, 2.5, 3.0, 4.0, 6.0])
    world = run(600 + seed, 100, Faults(loss=0.1, max_delay=3.0, reboot=0.03), budget=budget)
    settled_or_quiet(world)


MIXED_1B = [
    SPECS[0],
    BoardSpec("1B", RACK1, 7, 7, 1300.0, LOCATE_DEFAULT, legacy=True, din_column=1),
    SPECS[2],
]


@pytest.mark.parametrize("seed", range(6))
def test_mixed_firmware_within_rack_1(seed):
    """1A reports, 1B still runs 0.0.47: only 1B is settled by the schedule."""
    faults = Faults(loss=0.15, max_delay=3.0, offline=0.05, reboot=0.05, restart=0.03)
    world = run(700 + seed, 100, faults, MIXED_1B)
    world.reached()
    assert world.ctrl.delivery("1A") == "confirmed"
    assert world.ctrl.delivery("1B") == "unconfirmed"


@pytest.mark.parametrize("seed", range(6))
def test_manual_control_left_on_at_the_end(seed):
    world = run(800 + seed, 100, Faults(loss=0.1, max_delay=3.0, reboot=0.03), keep_manual=True)
    settled_or_quiet(world)


@pytest.mark.parametrize("external", [0.8, 2.5, 6.0])
def test_external_reservations_always_count(external):
    world = run(
        900 + int(external * 10),
        100,
        Faults(loss=0.1, max_delay=3.0, offline=0.04, reboot=0.03),
        external_a=external,
    )
    settled_or_quiet(world)
    assert world.ctrl.reserved_a() <= BUDGET_A + EPS


@pytest.mark.parametrize("seed", range(6))
def test_repeated_restarts_while_locators_run_out(seed):
    world = World(random.Random(1000 + seed), Faults(loss=0.1, max_delay=4.0))
    world.advance(30)
    for _ in range(25):
        location = world.rng.choice(sorted(RACKS))
        rack = RACKS[location]
        bin_id = f"{chr(65 + world.rng.randrange(rack.rows))}{world.rng.randrange(rack.cols) + 1}"
        world.asks[location]["locator"] = (bin_id, WHITE, world.now + world.rng.uniform(1, 8))
        world.asks[location]["ident"] += 1
        world.advance(world.rng.uniform(0.5, 6))
        world.restart()
        world.advance(world.rng.uniform(0.5, 6))
    world.settle()
    world.reached()


def test_older_board_reconnect_and_resend_at_the_same_instant():
    """Review P2: Rack 2 (0.0.47) bright, unreachable, asked to go dark,
    back: the reconnect and the resend share one instant. Once the resend has
    had its two seconds, only dark stays reserved - for good."""
    world = World(random.Random(31), specs=MIXED)
    world.asks["Rack 2"].update(grid="W" * RACK2.cells, brightness=100)
    world.advance(60)
    assert world.ctrl.range("R2").high > 3.0
    world.go_offline("R2")
    world.asks["Rack 2"]["grid"] = "." * RACK2.cells
    world.advance(5)
    assert world.ctrl.range("R2").high > 3.0  # unreachable: everything kept
    world.come_back("R2")
    world.advance(0.0)
    world.advance(300)
    assert world.ctrl.range("R2").high == 0.0
    assert world.boards["R2"].grid == "." * RACK2.cells
    # And a levels change alone does not bring old pictures back.
    world.asks["Rack 2"]["brightness"] = 40
    world.advance(300)
    assert world.ctrl.range("R2").high == 0.0


# --- feed direction (review round 3) ------------------------------------------

#: LEDs per bin in logical column order, as tests/cpp/test_yaml_lambdas.cpp
#: checks the firmware's own bin_first_led against.
RACK1_COUNTS = [6, 5, 6, 6, 5, 6, 6, 6, 5, 6, 6, 5, 6]
RACK2_COUNTS = [6, 6, 5, 6, 6, 5, 6]


def test_led_counts_are_the_firmwares_for_every_column():
    cpp = (Path(__file__).parent / "cpp" / "test_yaml_lambdas.cpp").read_text()
    assert "rack1_counts[13] = {" + ", ".join(map(str, RACK1_COUNTS)) + "}" in cpp
    assert "rack2_counts[7] = {" + ", ".join(map(str, RACK2_COUNTS)) + "}" in cpp
    for spec in SPECS:
        yaml = Path(__file__).parents[1] / "examples" / "esphome" / FIRMWARE_FILES[spec.key]
        din = re.search(r'^  din_column: "(\d+)"', yaml.read_text(), re.MULTILINE)
        assert din is not None and int(din.group(1)) == FIRMWARE_DIN[spec.key]
        assert spec.din_column == FIRMWARE_DIN[spec.key]
        counts = RACK1_COUNTS if spec.rack is RACK1 else RACK2_COUNTS
        for col, expected in enumerate(counts):
            assert bin_led_count(spec.rack, col, FIRMWARE_DIN[spec.key]) == expected
            assert bin_led_counts(spec.rack.cols, col, spec.din_column) == (expected, expected)


FIRMWARE_FILES = {"1A": "winerack1aled.yaml", "1B": "winerack1bled.yaml", "R2": "winerack2led.yaml"}


@pytest.mark.parametrize("col", [1, 2, 4, 5])
def test_rack2_single_column_overview_both_bounds(col):
    """Only column col+1 lit in U at full: the bins with 6 LEDs on rack 2 are
    3 and 6 counted from bin 7, so bins 2 and 5 draw more than bin-1 counting
    says, bins 3 and 6 less."""
    grid = "".join("U" if c == col else "." for r in range(7) for c in range(7))
    levels = Levels(100, 100, AMBIENT)
    least, most = firmware_draw(SPECS[2], grid, None, levels)
    high_rows, low_total = board_bounds(SPECS[2], grid, None, levels)
    assert sum(high_rows) - SPECS[2].standing_ma == pytest.approx(most)
    assert low_total - SPECS[2].standing_ma == pytest.approx(least)
    # Direction unknown: the dearer orientation above, the cheaper below.
    unknown = BoardSpec("R2", RACK2, 0, 7, 750.0, LOCATE_DEFAULT, din_column=None)
    high_u, low_u = board_bounds(unknown, grid, None, levels)
    mirror = 6 - col
    dear = max(RACK2_COUNTS[col], RACK2_COUNTS[mirror])
    cheap = min(RACK2_COUNTS[col], RACK2_COUNTS[mirror])
    per_led = 20.0 * (150 + 55) / 255
    assert sum(high_u) - unknown.standing_ma == pytest.approx(7 * dear * per_led)
    assert low_u - unknown.standing_ma == pytest.approx(7 * cheap * per_led)


def test_rack2_locator_on_a_six_led_bin_within_budget():
    """Gustav's reproduction: rack 1 W * 133 + dark * 49, rack 2 dark with an
    indefinite white locator on A2 (6 LEDs from bin 7), both at 100 %: the
    plan and the admission must count A2's 6 LEDs, so the firmware's draw
    stays within 14 A."""
    world = World(random.Random(41))
    world.asks["Rack 1"].update(grid="W" * 133 + "." * 49, brightness=100, locate=100)
    world.asks["Rack 2"].update(grid="." * 49, brightness=100, locate=100)
    world.asks["Rack 2"]["locator"] = ("A2", WHITE, None)
    world.asks["Rack 2"]["ident"] += 1
    world.advance(90)
    world.reached()
    least, most = world.actual("R2")
    assert most == pytest.approx(6 * 20.0 * 3)  # 360 mA: six white LEDs
    total = standing_a() * 1000 + sum(world.actual(k)[1] for k in world.boards)
    assert total <= BUDGET_A * 1000 + EPS


def test_an_outside_light_rack_over_budget_only_falls_until_reconciled():
    """Gustav, 2026-12-17: rack 1 dark, rack 2 full ambient at 100 %, then an
    outside legacy light_rack paints 1A full ambient: about 14.87 A before
    the controller knows. While over budget 1A may only fall, and once it is
    reconciled the racks are back within budget and converge."""
    world = World(random.Random(43))
    world.asks["Rack 1"].update(grid="." * RACK1.cells, brightness=100)
    world.asks["Rack 2"].update(grid="W" * RACK2.cells, brightness=100)
    world.advance(90)
    world.reached()
    action = Legacy("light_rack", grid="W" * RACK1.cells)
    world.outside.append(action)
    world._send(True, "1A", action)
    world.advance(0.0)
    world.check("sent")
    world.advance(5)
    assert world.outside_peak / 1000 == pytest.approx(14.868, abs=0.01)
    world.advance(120)
    assert world.recovery_checks >= 3  # Gustav counted 6
    world.reached()
    total = standing_a() * 1000 + sum(world.actual(k)[1] for k in world.boards)
    assert total <= BUDGET_A * 1000 + EPS


# --- admission after an overrun is known (Gustav, 2026-12-17 15:26Z) ---------------


ROW_H = "." * 91 + "W" * 13 + "." * 78  # rack 1: one white row on 1B


def overrun_world(seed: int) -> World:
    """Rack 1 dark, rack 2 full ambient at 100 %, settled."""
    world = World(random.Random(seed))
    world.asks["Rack 1"].update(grid="." * RACK1.cells, brightness=100)
    world.asks["Rack 2"].update(grid="W" * RACK2.cells, brightness=100)
    world.advance(90)
    world.reached()
    return world


def overrun_1a(world: World) -> None:
    """An outside light_rack paints 1A full ambient (about 14.87 A in all),
    and the controller's own commands to 1A are lost from now on: the
    overrun lasts until the network lets them through."""
    action = Legacy("light_rack", grid="W" * RACK1.cells)
    world.outside.append(action)
    world._send(True, "1A", action)
    for name in ("Paint", "SetLevels", "Locate", "Manual"):
        world.blocked.add(("1A", name))


def total_ma(world: World) -> float:
    return standing_a() * 1000 + sum(world.actual(k)[1] for k in world.boards)


def hold_paint(world: World, key: str, until: float) -> Message:
    """The paint on its way to ``key`` lands only at ``until``."""
    (message,) = [
        m for m in world.queue if m.to_board and m.board == key and isinstance(m.payload, Paint)
    ]
    message.due = until
    return message


def test_a_command_admitted_before_the_overrun_may_land_after_it():
    """1B's brighter picture is admitted while 1A is dark and is still on
    its way when the outside action lands and the controller hears of it:
    it may land then. The controller's own decisions after that are checked
    on their own: only what provably lowers a board's draw goes."""
    world = overrun_world(47)
    world.asks["Rack 1"]["grid"] = ROW_H
    world.advance(0.0)
    held = hold_paint(world, "1B", world.now + 4.0)
    world.advance(1.0)
    overrun_1a(world)
    world.advance(1.0)
    assert not world._unreported("1A"), "the controller has 1A's report"
    assert total_ma(world) > BUDGET_A * 1000
    assert world.actual("1B")[1] == 0.0
    world.advance(2.5)
    assert held not in world.queue
    assert world.actual("1B")[1] > 0.0, "the earlier admitted increase landed"
    assert total_ma(world) > BUDGET_A * 1000, "while the racks were over budget"
    assert world.admission_checks > 0
    world.blocked.clear()
    world.advance(60)
    world.reached()


def test_no_retry_of_an_increase_while_the_overrun_is_known():
    """The same paint lost on its way: its retry is a new decision and only
    goes once the budget allows it."""
    world = overrun_world(47)
    world.asks["Rack 1"]["grid"] = ROW_H
    world.advance(0.0)
    held = hold_paint(world, "1B", world.now + 1000.0)
    world.advance(1.0)
    overrun_1a(world)
    world.advance(30)  # the retry is due at 5 s
    assert total_ma(world) > BUDGET_A * 1000
    assert world.actual("1B")[1] == 0.0, "no brighter retry while over budget"
    assert world.admission_checks > 0
    world.queue.remove(held)
    world.blocked.clear()
    world.advance(60)
    world.reached()


def test_the_oracle_catches_an_increase_admitted_after_the_overrun_is_known():
    """Admission broken on purpose once the controller knows: the brighter
    1B picture it then lets through must fail the independent check, even
    though everything else is accounted for."""
    world = overrun_world(47)
    overrun_1a(world)
    world.advance(2.0)
    assert not world._unreported("1A")
    assert total_ma(world) > BUDGET_A * 1000
    world.ctrl._admit_range = lambda *args, **kwargs: True  # type: ignore[method-assign]
    world.asks["Rack 1"]["grid"] = ROW_H
    with pytest.raises(AssertionError, match="admitted"):
        world.advance(1.0)


# --- the shadow's own clock (Gustav, 2026-12-17 16:49Z) -------------------------------

BRIGHT = "W" * RACK1.cells
DARK = "." * RACK1.cells


def shadowed(grid: str, hold: float | None, *, manual: bool = False) -> World:
    """1A shows ``grid`` with a white locator on A1 held ``hold`` seconds
    (None: indefinitely), optionally under Manual control; then an outside
    action paints 1A dark and the controller's commands to 1A are lost, so
    it stays unreconciled and 1A has a shadow."""
    world = World(random.Random(61))
    world.asks["Rack 1"].update(grid=grid, brightness=60)
    world.asks["Rack 2"].update(grid="." * RACK2.cells)
    world.advance(60)
    world.reached()
    until = None if hold is None else world.now + hold
    world.asks["Rack 1"].update(locator=("A1", WHITE, until), ident=1)
    world.advance(1.0)
    assert world.boards["1A"].locator is not None
    if manual:
        world.asks["Rack 1"]["manual"] = True
        world.advance(1.0)
        assert world.boards["1A"].manual
    outside(world, "1A", DARK)
    world.advance(0.5)
    assert "1A" in world.shadow
    return world


def outside(world: World, key: str, grid: str) -> None:
    action = Legacy("light_rack", grid=grid)
    world.outside.append(action)
    for name in ("Paint", "SetLevels", "Locate", "Manual"):
        world.blocked.add((key, name))
    world._send(True, key, action)


def overview_ma(world: World, grid: str) -> float:
    levels = world.boards["1A"].levels
    return firmware_draw(world.fw["1A"], grid, None, levels)[1]


def test_a_shadow_locator_runs_out_over_a_bright_overview():
    world = shadowed(BRIGHT, 3.0)
    located = world._shadow_ma("1A")
    world.advance(5.0)
    assert "1A" in world.legacy_pending, "still unreconciled"
    assert world.shadow["1A"].locator is None, "the shadow's hold ran out too"
    assert world._shadow_ma("1A") == pytest.approx(overview_ma(world, BRIGHT))
    assert world._shadow_ma("1A") > located


def test_a_shadow_locator_runs_out_over_a_dark_overview():
    world = shadowed(DARK, 3.0)
    assert world._shadow_ma("1A") > 0.0
    world.advance(5.0)
    assert world.shadow["1A"].locator is None
    assert world._shadow_ma("1A") == 0.0


def test_an_indefinite_shadow_locator_stays():
    world = shadowed(BRIGHT, None)
    located = world._shadow_ma("1A")
    world.advance(60.0)
    assert world.shadow["1A"].locator is not None
    assert world._shadow_ma("1A") == pytest.approx(located)


def test_a_shadow_under_manual_control_keeps_its_rows_past_the_hold():
    world = shadowed(BRIGHT, 4.0, manual=True)
    frozen = world._shadow_ma("1A")
    world.advance(6.0)
    assert world.shadow["1A"].manual
    assert world._shadow_ma("1A") == pytest.approx(frozen), "Manual keeps what it drew"


def test_a_second_outside_action_leaves_the_shadow_and_its_clock_alone():
    world = shadowed(BRIGHT, 3.0)
    outside(world, "1A", BRIGHT)
    world.advance(5.0)
    assert world.boards["1A"].grid == BRIGHT, "the second action landed"
    assert world.shadow["1A"].grid == BRIGHT.upper() and world.shadow["1A"].locator is None
    assert world._shadow_ma("1A") == pytest.approx(overview_ma(world, BRIGHT))


def overrun_run(seed: int) -> World:
    """Random requests on a lossy, slow network under a 5 A budget, with
    outside full-white paints on two boards now and then."""
    world = World(random.Random(seed), Faults(loss=0.05, max_delay=2.0), budget=5.0)
    world.advance(30)
    for _ in range(60):
        world.random_ask()
        world.random_fault()
        if world.rng.random() < 0.2:
            for key in world.rng.sample(sorted(world.boards), 2):
                rack = RACKS[world.boards[key].location]
                for action in (
                    Legacy("set_levels", levels=Levels(100, 100, AMBIENT)),
                    Legacy("light_rack", grid="W" * rack.cells),
                ):
                    world.outside.append(action)
                    world._send(True, key, action)
        world.advance(world.rng.choice([0.1, 0.5, 2.0, 6.0, 16.0]))
    world.settle()
    world.reached()
    return world


def test_random_overruns_are_followed_only_by_decreases():
    """Every decision the controller takes while it knows of an overrun is
    checked on its own (the controller often repaints a changed board before
    its report arrives, so not every run has one: the runs together must)."""
    checks = [overrun_run(900 + seed).admission_checks for seed in range(6)]
    assert sum(checks) >= 10, checks


# --- unknown and obsolete hardware knowledge (Gustav, 2026-12-17 13:13Z) ---------


def unknown_limits(spec: BoardSpec) -> BoardSpec:
    """What the controller knows of a board that has not said its limits:
    a strand at full white, either feed end."""
    from cellar_tracker.board_link import full_white_row_ma

    return replace(
        spec,
        strand_ma=full_white_row_ma(spec.rack.cols),
        strand_known=False,
        din_column=None,
    )


ONE_WHITE_ROW = "W" * 7 + "." * 42
TWO_WHITE_ROWS = "W" * 14 + "." * 35


def test_an_unknown_limit_costs_the_least_as_dark():
    """Full white is the most a strand with an unknown limit draws; the
    least it can be proven to draw is nothing (its limit may be tiny)."""
    spec = unknown_limits(MIXED[2])
    high, low = board_bounds(spec, ONE_WHITE_ROW, None, Levels(100, 100, WHITE))
    assert sum(high) - spec.standing_ma == pytest.approx(2400.0)
    assert low == pytest.approx(spec.standing_ma), "no illumination can be counted on"


def test_rack2_unknown_limit_is_no_decrease_while_contested():
    """Gustav's reproduction: rack 2 on older firmware with a 750 mA limit the
    controller does not know, one white row at 100 % (0.71 A drawn, 2.40 A
    estimated) to two white rows at 20 % (0.96 A): not a decrease."""
    world = World(
        random.Random(51),
        specs=[SPECS[0], SPECS[1], unknown_limits(MIXED[2])],
        firmware=MIXED,
        ambient=WHITE,
    )
    world.asks["Rack 2"].update(grid=ONE_WHITE_ROW, brightness=100)
    world.advance(60)
    assert world.actual("R2")[1] == pytest.approx(710.0)
    contest(world, "1A")
    assert world.ctrl.contested(world.now)
    world.asks["Rack 2"].update(grid=TWO_WHITE_ROWS, brightness=20)
    world.advance(30)
    assert world.ctrl.contested(world.now)
    assert world.actual("R2")[1] <= 710.0 + EPS, "no increase while contested"


def test_rack2_unknown_limit_is_no_decrease_over_budget():
    """The same transition while the budget has no room for it: the
    controller must not take it for a provable decrease."""
    spec = unknown_limits(MIXED[2])
    ctrl = BoardPower([spec], 14.0)
    one = Levels(100, 100, WHITE)
    ctrl.want("Rack 2", Want(ONE_WHITE_ROW, None, one))
    sent = []
    for t in (0.0, 3.0):  # unknown at first: through dark
        for key, action in ctrl.step(t):
            sent.append((key, action))
            if isinstance(action, Legacy) and action.op:
                ctrl.dispatched(key, action.op, t)  # the blueprint made the calls
    assert ONE_WHITE_ROW in [a.grid for _, a in sent if isinstance(a, Legacy)]
    ctrl.step(6.0)  # its two seconds have passed: the schedule settles on it
    ctrl.budget_a = spec.standing_ma / 1000 + 0.85  # no room for 0.96 A
    ctrl.want("Rack 2", Want(TWO_WHITE_ROWS, None, Levels(20, 100, WHITE)))
    later = ctrl.step(7.0) + ctrl.step(10.0)
    assert not [a for _, a in later if isinstance(a, Legacy) and a.grid == TWO_WHITE_ROWS]


@pytest.mark.parametrize("seed", range(6))
def test_random_runs_with_limits_the_controller_does_not_know(seed):
    """Every board's strand limit and feed end unknown to the controller
    (full white, either end) while its firmware has the real ones: every
    bound still holds after every delivery, and it still converges."""
    run(
        700 + seed,
        120,
        Faults(loss=0.15, max_delay=4.0, offline=0.03, reboot=0.03, restart=0.02, legacy=0.03),
        [unknown_limits(spec) for spec in SPECS],
        firmware=SPECS,
    )


@pytest.mark.parametrize("seed", range(4))
def test_random_runs_with_older_rack2_whose_limit_is_unknown(seed):
    run(
        720 + seed,
        120,
        Faults(loss=0.15, max_delay=4.0, offline=0.03, reboot=0.03, legacy=0.03),
        [SPECS[0], SPECS[1], unknown_limits(MIXED[2])],
        firmware=MIXED,
    )


@pytest.mark.parametrize("seed", range(4))
def test_random_contested_runs_with_unknown_limits_never_rise(seed):
    """Contention only lets provable decreases through: with limits unknown,
    the board's actual draw must never rise while any board is contested."""
    world = World(
        random.Random(740 + seed),
        Faults(loss=0.1, max_delay=3.0),
        specs=[SPECS[0], SPECS[1], unknown_limits(MIXED[2])],
        firmware=MIXED,
        ambient=WHITE,
    )
    world.advance(30)
    for _ in range(40):
        world.random_ask()
        world.advance(world.rng.choice([0.5, 2.0, 6.0]))
    world.settle()
    contest(world, "1B")
    before = {key: world.actual(key)[1] for key in world.boards}
    for _ in range(20):
        world.random_ask()
        world.advance(world.rng.choice([0.5, 2.0, 6.0]))
        if not world.ctrl.contested(world.now):
            break
        for key in world.boards:
            assert world.actual(key)[1] <= before[key] + EPS, key
            before[key] = world.actual(key)[1]


@pytest.mark.parametrize("strand", [0.0, 1.0, 39.0])
def test_no_reservation_is_negative_whatever_limit_reaches_the_controller(strand):
    spec = replace(MIXED[2], legacy=False, strand_ma=strand)
    assert spec.max_illumination_ma == 0.0
    high, low = board_bounds(spec, "W" * 49, None, Levels(100, 100, WHITE))
    assert sum(high) >= spec.standing_ma and low >= spec.standing_ma - EPS
    ctrl = BoardPower([spec], 14.0)
    assert ctrl.range("R2").high >= 0.0 and ctrl.range("R2").low >= 0.0


# --- random paths that once failed (a draw more at each controller start) ------


class ShiftedWorld(World):
    """The same seeds along other paths: one random draw more whenever a
    controller starts. These paths found a deadlock (two halves of rack 1
    each waiting for the other to come down from Manual control)."""

    def _controller(self) -> BoardPower:
        self.rng.randrange(0, 2**30)
        return super()._controller()


def test_shifted_paths_lossy_network():
    run(7, 120, Faults(loss=0.2, max_delay=4.0), world_type=ShiftedWorld).reached()


def test_shifted_paths_offline_and_reboots():
    world = run(
        109,
        120,
        Faults(loss=0.1, max_delay=3.0, offline=0.08, reboot=0.05),
        world_type=ShiftedWorld,
    )
    world.reached()


def test_shifted_paths_restarts():
    world = run(
        204,
        120,
        Faults(loss=0.1, max_delay=6.0, restart=0.04, reboot=0.02),
        world_type=ShiftedWorld,
    )
    world.reached()


@pytest.mark.parametrize("seed", [601, 607])
def test_shifted_paths_near_the_floor(seed):
    budget = random.Random(seed).choice([1.9, 2.0, 2.5, 3.0, 4.0, 6.0])
    world = run(
        seed,
        100,
        Faults(loss=0.1, max_delay=3.0, reboot=0.03),
        budget=budget,
        world_type=ShiftedWorld,
    )
    settled_or_quiet(world)


# --- older firmware through the paint blueprint (stage 4B, spec 8.6) ------------


@pytest.mark.parametrize("seed", range(8))
def test_older_rack2_with_failed_and_unconfirmed_sends(seed):
    """The blueprint's calls fail or go unconfirmed: what such a send may
    have left stays reserved, it is sent again, and the racks still get
    what they are asked for."""
    faults = Faults(
        loss=0.1, max_delay=3.0, offline=0.04, reboot=0.03, failed_call=0.2, unconfirmed=0.2
    )
    world = run(900 + seed, 100, faults, MIXED)
    world.reached()
    seen.update(world.events)


seen: Counter = Counter()


def test_failed_and_unconfirmed_sends_happened():
    for seed in range(8):
        if not (seen["failed_call"] and seen["unconfirmed"]):
            test_older_rack2_with_failed_and_unconfirmed_sends(seed)
    assert seen["failed_call"] > 5 and seen["unconfirmed"] > 5


def test_an_older_board_whose_sends_are_never_confirmed_keeps_them_reserved():
    """An older blueprint (or none): nothing is ever confirmed, so nothing
    the controller sent ever settles - containment and budget still hold."""
    world = World(random.Random(950), Faults(loss=0.05, unconfirmed=1.0), specs=list(MIXED))
    world.advance(30)
    for _ in range(60):
        world.random_ask()
        world.advance(world.rng.choice([0.1, 0.5, 2.0, 6.0, 16.0]))
    world.asks["Rack 2"].update(grid="W" * RACK2.cells, manual=False)
    world.advance(1.0)
    assert world.ctrl.awaiting("R2") is not None
    assert world.events["unconfirmed"] > 1
