"""The power budget per board, settled by what the boards report (0.0.48).

docs/board-protocol.md 4.3 and 8.2. Pure: no Home Assistant here; rack_power
feeds it and sends what it returns. For each board (1A, 1B, rack 2) it keeps

* what the board last reported in the session this run owns on it,
* the commands sent in that session that no report has covered yet,
* and from both, every state the board may be in: the reported picture and
  levels, each outstanding command's, a locator's hold running out.

A board's **range** is the illumination current (standing current aside) it
may draw: the most per row over all of those states, and the least in total.
A board is **unknown**, and reserved at its maximum (strand limit times
strands), with no boot established, no session owned on it, no report in that
session, a picture whose fingerprint this run cannot cost, a legacy action
since the last confirmed sequenced picture and levels, or Manual control it
did not see start. Standing current, 1 mA per LED, is always reserved.

A command goes when the worst case fits (every board's standing current, the
other boards' highs, and the larger of this board's old and new highs within
budget) or when it is a provable decrease (what it takes the board to costs no
more than the least the board may draw now). While any board is contested,
only provable decreases go, on every rack. An unknown board under automatic
control, or a picture that cannot go straight from the one shown, goes
through dark: an all-dark replace paint always lowers the draw.

Nothing expires: an outstanding command leaves the reservation only when a
report from the same boot and session shows its numbers reached. A command is
resent once (``RETRY_AFTER``) under its own numbers; one still not covered
``RECOVER_AFTER`` later is sent again as a new request with new numbers. A
session that is lost takes its outstanding commands and their retries with
it, and the board is at its maximum until a session is owned again; the
first report in the new session is costed from what it shows (its picture is
known if it is one this run asks for), and the asked picture and levels are
sent again in it - an open never counts as confirmation.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any

from .board_protocol import (
    Legacy,
    Levels,
    Locate,
    Manual,
    Open,
    Paint,
    Probe,
    Range,
    ReportTracker,
    Sequenced,
    SessionTracker,
    SetLevels,
    reachable_levels,
    reachable_pictures,
    retry_command,
)
from .board_report import BOOT_PICTURE, Report, fingerprint, locate_colour
from .power import (
    IDLE_MA_PER_LED,
    MA_PER_FULL_CHANNEL,
    Feed,
    bin_led_counts,
    picture_rows,
    reserve,
    row_leds,
    scale_channel,
)
from .racks import Rack, parse_bin

#: A command no report has covered is resent once, this long after it went.
RETRY_AFTER = 5.0
#: Still not covered this long after its retry: sent again with new numbers.
RECOVER_AFTER = 10.0
#: Older firmware: what is sent counts as shown this long after (0.0.47's
#: schedule, not an acknowledgement).
SETTLE_SECONDS = 2.0
#: Older firmware: a send the paint blueprint has not confirmed is sent again
#: (with a new number) this long after it went, the wait doubling each time
#: up to ACK_RESEND_MAX, back to ACK_RESEND once one is confirmed.
ACK_RESEND = 10.0
ACK_RESEND_MAX = 60.0
#: Manual control's latest unconfirmed send numbers kept: a confirmation of
#: any of them counts (its run made every call).
MANUAL_NUMBERS_KEPT = 8
#: An older board's schedule keeps at most this many ops (the oldest two are
#: merged) and a merged op at most this many states (then: anything).
SCHEDULE_OPS_KEPT = 32
SCHEDULE_STATES_KEPT = 64
#: An older board's state from before this run: costed at its maximum.
UNKNOWN = "?"
#: Pictures this run can cost from a fingerprint, newest kept.
KNOWN_PICTURES = 512

PictureKey = tuple[str, Any]
Command = Sequenced | Probe | Open | Legacy


@dataclass(frozen=True)
class BoardSpec:
    """One board: its rack, the rows it draws, its strands' current limit."""

    key: str
    rack: Rack
    first_row: int
    row_count: int
    #: The firmware's per-strand limit (strand_max_current_ma), one strand a row.
    strand_ma: float
    #: The firmware's colour_locate, for a locate that asks for 0, 0, 0.
    locate_default: tuple[int, int, int] = (150, 120, 0)
    #: Older firmware without the Display state sensor (spec 8.3): legacy
    #: actions, settled by the 2 s schedule as in 0.0.47, never confirmed.
    legacy: bool = False
    #: locate_pulse_floor_pct: the dimmest point of a locator's breath.
    pulse_floor_pct: int = 20
    #: din_column: the column DIN enters every row at (1, or the rack's last
    #: column, mirrored as bin_first_led does). None: not known - each row
    #: at its dearer orientation for the most, its cheaper for the least
    #: (a located bin at its dearer and cheaper count).
    din_column: int | None = None
    #: Whether ``strand_ma`` is the firmware's own limit (from a fresh
    #: report). When not, ``strand_ma`` is a strand at full white: right for
    #: the most it may draw, never for the least - its real limit may be far
    #: lower, so no illumination is counted on (board_bounds).
    strand_known: bool = True

    def feeds(self) -> tuple[Feed, ...]:
        """Every rack row's feed as far as this board knows: its own rows."""
        mine = range(self.first_row, self.first_row + self.row_count)
        return tuple(self.din_column if r in mine else None for r in range(self.rack.rows))

    @property
    def standing_ma(self) -> float:
        return row_leds(self.rack) * IDLE_MA_PER_LED * self.row_count

    @property
    def strand_cap_ma(self) -> float:
        """The most a strand draws: its limit, but never below its standing
        current, which no limit cuts (a limit that low is refused on the way
        in; this keeps every reservation non-negative regardless)."""
        return max(self.strand_ma, row_leds(self.rack) * IDLE_MA_PER_LED)

    @property
    def max_ma(self) -> float:
        return self.strand_cap_ma * self.row_count

    @property
    def max_illumination_ma(self) -> float:
        return max(0.0, self.max_ma - self.standing_ma)


@lru_cache(maxsize=8192)
def board_bounds(
    spec: BoardSpec, grid: str, locator: tuple[Any, ...] | None, levels: Levels
) -> tuple[tuple[float, ...], float]:
    """(mA per strand at the most, the least in total): board_row_bounds."""
    high, low = board_row_bounds(spec, grid, locator, levels)
    return high, sum(low)


def board_row_bounds(
    spec: BoardSpec, grid: str, locator: tuple[Any, ...] | None, levels: Levels
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """What ``spec``'s strands draw showing ``grid`` (or ``locator``) at
    ``levels``: mA per strand at the most, and the least in total; standing
    current included, each strand at most its limit.

    As the firmware draws it (compose_cells): a locator blacks out every
    other bin, so while it is lit the picture under it is not drawn at all,
    and a locator on the rack's other half leaves every row of this board
    dark. Its bin breathes, from full down to the pulse floor. The picture
    the board shows again when the hold runs out is a state of its own."""
    rack = spec.rack
    mine = range(spec.first_row, spec.first_row + spec.row_count)
    standing = row_leds(rack) * IDLE_MA_PER_LED
    feeds = spec.feeds()
    # The least a strand is proven to draw: with its limit unknown, only its
    # standing current (the limit may cut it to nothing lit).
    cap = spec.strand_cap_ma
    floor_cap = cap if spec.strand_known else standing
    if locator is None:
        drawn = "." * rack.cells if grid == BOOT_PICTURE else grid
        most = picture_rows(rack, drawn, levels.level, levels.ambient, feeds)
        least = picture_rows(rack, drawn, levels.level, levels.ambient, feeds, least=True)
        high = tuple(min(most[r], cap) for r in mine)
        return high, tuple(min(least[r], floor_cap) for r in mine)
    cell = parse_bin(locator[0])
    colour = locator[1]
    full = [scale_channel(int(c), levels.locate) for c in colour]
    floor = [0 if v == 0 else max(1, int(v * spec.pulse_floor_pct / 100 + 0.5)) for v in full]
    high_rows: list[float] = []
    low_rows: list[float] = []
    for r in mine:
        row_high = row_low = standing
        if cell is not None and cell[0] == r and 0 <= cell[1] < rack.cols:
            fewest, most_leds = bin_led_counts(rack.cols, cell[1], spec.din_column)
            row_high += most_leds * MA_PER_FULL_CHANNEL * sum(full) / 255
            row_low += fewest * MA_PER_FULL_CHANNEL * sum(floor) / 255
        high_rows.append(min(row_high, cap))
        low_rows.append(min(row_low, floor_cap))
    return tuple(high_rows), tuple(low_rows)


def board_rows(
    spec: BoardSpec, grid: str, locator: tuple[Any, ...] | None, levels: Levels
) -> tuple[float, ...]:
    """mA per strand at the most (board_bounds)."""
    return board_bounds(spec, grid, locator, levels)[0]


def board_illumination_ma(
    spec: BoardSpec, grid: str, locator: tuple[Any, ...] | None, levels: Levels
) -> float:
    """The most illumination current, standing current aside."""
    return sum(board_rows(spec, grid, locator, levels)) - spec.standing_ma


@dataclass(frozen=True)
class WantLocator:
    """A located bin: canonical id, colour, when its hold ends (None: no
    end), and what tells one request from another (the rack's revision)."""

    bin: str
    colour: tuple[int, int, int]
    until: float | None
    ident: object


@dataclass(frozen=True)
class Want:
    """What a rack is asked to show, at the levels it is given."""

    grid: str
    locator: WantLocator | None
    levels: Levels
    manual: bool = False


@dataclass
class _Out:
    command: Sequenced
    sent_at: float
    retried: bool = False
    #: Its first actual call (BoardPower.called): confirmation timing and a
    #: missed report count from it, never from a retry.
    called_at: float | None = None
    #: Copies handed to the dispatcher with no outcome yet (the first send
    #: and same-number retries), and since when one has waited there. Queue
    #: membership only: the reservation is the outstanding command's, kept
    #: until a report settles it (re-review of 58e9c4d).
    #: (A retry may go as another command: levels only once the picture
    #: channel moved on.)
    #: Each copy with its own enqueue time; each leaves exactly once: when
    #: its call starts, or when it is dropped or fails before its call
    #: (re-review of c9600dc).
    copies: list[tuple[Command, float]] = field(default_factory=list)
    #: An active dispatch failure of this command: its first failed call
    #: since a call for it was made. Settled with it by a covering report,
    #: so no later request inherits it (re-review of c9600dc).
    failed_at: float | None = None
    #: Copies whose call started, newest last: a call that fails or times
    #: out later is still this command's, a retry sent as another command
    #: included (review of 9f46d6c, P3). Bounded: a call that succeeds
    #: reports nothing more.
    calls: list[Command] = field(default_factory=list)

    def call_started(self, command: Command) -> None:
        self.calls = [*self.calls[-(CALLS_KEPT - 1) :], command]

    @property
    def queued(self) -> int:
        return len(self.copies)

    @property
    def queued_since(self) -> float | None:
        return min((at for _, at in self.copies), default=None)

    def enqueue(self, command: Command, now: float) -> None:
        self.copies.append((command, now))

    def dequeue(self, command: Command) -> bool:
        """Take the oldest waiting copy of ``command`` off the queue."""
        for i, (copy, _) in enumerate(self.copies):
            if _same(copy, command):
                del self.copies[i]
                return True
        return False


#: A confirmation slower than this (s, from the first call) is counted.
SLOW_CONFIRMATION = 5.0
#: Why the dispatcher dropped a command before its call (board_dispatch).
QUEUE_DROPS = frozenset({"dropped", "superseded", "expired"})
#: Started calls an outstanding command remembers (board_dispatch makes one
#: call at a time per board; a call outcome after these is never late).
CALLS_KEPT = 8
#: Failures of a call that had started (BoardPower.called came first).
AFTER_CALL = frozenset({"call_failed", "timed_out"})


@dataclass
class _Health:
    """What diagnostics show of a board (docs 8.7): this run's counters,
    confirmation timing, the last failure, and since when it is failing."""

    sent: int = 0
    retried: int = 0
    failed: int = 0
    timed_out: int = 0
    dropped: int = 0
    outside_actions: int = 0
    slow_confirmations: int = 0
    last_confirmation_ms: int | None = None
    slowest_confirmation_ms: int | None = None
    last_confirmed_at: float | None = None
    last_report_at: float | None = None
    last_failure_at: float | None = None
    last_failure_reason: str | None = None
    #: Why a wanted change waits with nothing outstanding: power_budget or
    #: contested (None: it does not wait).
    blocked: str | None = None
    #: Online with no owned session since.
    unowned_since: float | None = None
    #: Older firmware: the newest send's number, and the newest confirmed.
    last_send: int | None = None
    last_confirmed_send: int | None = None
    #: A genuine delivery failure since (the original failure; sticky until
    #: it is no longer failing).
    failing_since: float | None = None


def _same(a: Command, b: Command) -> bool:
    """The same command, a retry included (same kind and numbers; a
    locate's seconds may differ)."""
    return (
        type(a) is type(b)
        and getattr(a, "boot", None) == getattr(b, "boot", None)
        and getattr(a, "session", None) == getattr(b, "session", None)
        and getattr(a, "pseq", None) == getattr(b, "pseq", None)
        and getattr(a, "lseq", None) == getattr(b, "lseq", None)
    )


def _merged(older: _Op, newer: _Op) -> _Op:
    """Two ops as one, losing no state either may leave (Gustav's re-review
    of 62c7916, P3: a schedule that is never confirmed must not grow without
    bound). It settles no earlier than either, is awaited since the older
    was sent, a hold ends no earlier than either's (0: never), and answers to
    the newer number - a late confirmation of the older one settles nothing.
    Past SCHEDULE_STATES_KEPT states it is anything at all (UNKNOWN)."""
    states = tuple(dict.fromkeys((*older.states, *newer.states)))
    if len(states) > SCHEDULE_STATES_KEPT:
        states = ((UNKNOWN, None, newer.states[-1][2]),)
    hold = 0.0 if 0.0 in (older.hold, newer.hold) else max(older.hold, newer.hold)
    return _Op(newer.number, max(older.at, newer.at), states, min(older.sent, newer.sent), hold)


@dataclass(frozen=True)
class _Op:
    """One logical action sent to an older board (a picture with its locator,
    new levels, a reconnect) and every state it may leave the board in. Ops
    are ordered by ``number``: under the FIFO assumption the board has taken
    every op up to the newest one whose two seconds have passed."""

    number: int
    #: When its two seconds start: when the blueprint confirmed it made the
    #: calls (inf until then; a send never confirmed never settles).
    at: float
    states: tuple[tuple[str, Any, Levels], ...]
    #: When the controller handed it to the blueprint.
    sent: float = -math.inf
    #: A timed locator's hold (seconds, as sent; 0: none or no end): the
    #: board ends it itself, by ``at`` + two seconds + the hold at the latest.
    hold: float = 0.0


@dataclass
class _Board:
    spec: BoardSpec
    online: bool = True
    #: The newest report of the session this run owns on the board.
    observed: Report | None = None
    outstanding: list[_Out] = field(default_factory=list)
    #: What was last sent in this session, per channel; None: nothing yet.
    sent_picture: tuple[str, object, float | None] | None = None
    sent_locator: tuple[Any, ...] | None = None
    sent_levels: Levels | None = None
    sent_manual: bool | None = None
    last_p: int = 0
    last_l: int = 0
    legacy: int = 0
    #: A legacy action was seen: (pseq, lseq) both must be confirmed above.
    diverged: tuple[int, int] | None = None
    #: What the board may have been drawing when Manual control began:
    #: rows (mA, standing included) and the least in total.
    frozen: tuple[tuple[float, ...], float] | None = None
    recovered_at: float = -math.inf
    #: Older firmware: every (grid, locator, levels) sent, with when; and
    #: what was last sent (picture key, levels, Manual).
    schedule: list[_Op] = field(default_factory=list)
    schedule_sent: tuple[Any, ...] | None = None
    schedule_held: bool = False
    resend_wait: float = ACK_RESEND
    #: Manual control's delivery, apart from what is reserved (Gustav's
    #: re-review of 62c7916, P2): the numbers of its sends not confirmed yet,
    #: since when it has waited, when it was last sent and the wait before
    #: the next try; ``manual_done`` once a confirmation said it reached
    #: every board. A confirmation settles nothing: under Manual control
    #: everything sent stays reserved.
    manual_ops: set[int] = field(default_factory=set)
    manual_since: float | None = None
    manual_last: float = -math.inf
    manual_wait: float = ACK_RESEND
    manual_done: bool = False
    #: Sends numbered below this were superseded by a Manual send (their
    #: blueprint runs stopped): still reserved, no longer awaited.
    superseded_below: int = 0
    #: When a report last showed an action from outside this controller (an
    #: older paint blueprint, an automation) on a board it drives.
    outside_at: float | None = None
    #: What Home Assistant shows of it cannot be trusted (an invalid report,
    #: an ambiguous entity, geometry or limits not vouched for): unknown.
    distrusted: bool = False
    #: Diagnostics only (docs 8.7): never read by admission.
    health: _Health = field(default_factory=_Health)

    def clear(self) -> None:
        """No session owned: nothing known, nothing outstanding."""
        self.observed = None
        self.outstanding = []
        self.sent_picture = self.sent_locator = None
        self.sent_levels = None
        self.sent_manual = None
        self.last_p = self.last_l = 0
        self.diverged = None
        self.frozen = None
        self.recovered_at = -math.inf


def _covered(command: Sequenced, report: Report) -> bool:
    pseq = getattr(command, "pseq", None)
    lseq = getattr(command, "lseq", None)
    return (pseq is None or report.pseq >= pseq) and (lseq is None or report.lseq >= lseq)


def _ends_manual(command: Sequenced) -> bool:
    if isinstance(command, Manual):
        return not command.manual
    return isinstance(command, Locate) or (isinstance(command, Paint) and command.replace)


class BoardPower:
    """Reservations and admission for every board, from their reports."""

    def __init__(
        self,
        boards: Iterable[BoardSpec],
        budget_a: float,
        *,
        reports: ReportTracker | None = None,
        sessions: SessionTracker | None = None,
        external_a: float = 0.0,
        first_op: int = 0,
    ) -> None:
        """``first_op``: where this run's send numbers start, so a
        confirmation meant for an earlier run (a reload while the blueprint
        was still sending) matches nothing here."""
        self.budget_a = budget_a
        #: Reserved outside these boards (legacy racks, unplaced boards).
        self.external_a = external_a
        self.reports = reports or ReportTracker()
        self.sessions = sessions or SessionTracker()
        self._boards = {spec.key: _Board(spec) for spec in boards}
        self._wants: dict[str, Want] = {}
        self._known: OrderedDict[int, PictureKey] = OrderedDict()
        self.dark_recoveries = 0
        self.retries = 0
        self._ops = first_op
        self._now = 0.0
        self._learn(BOOT_PICTURE, None)
        for st in self._boards.values():
            self._learn("." * st.spec.rack.cells, None)

    # --- lifecycle

    def board_keys(self) -> list[str]:
        return list(self._boards)

    def spec(self, key: str) -> BoardSpec:
        return self._boards[key].spec

    def reconfigure(
        self,
        boards: Iterable[BoardSpec],
        *,
        budget_a: float | None = None,
        external_a: float | None = None,
    ) -> None:
        """The boards changed (discovery, the LED racks option). A board whose
        spec is unchanged keeps everything: its reports, session, outstanding
        commands and reservation. One whose spec changed (moved, resized,
        firmware) starts unknown, at its maximum, keeping its boot and
        session. One no longer listed is forgotten entirely - boot, session
        and all - so if it comes back it is established and opened afresh."""
        if budget_a is not None:
            self.budget_a = budget_a
        if external_a is not None:
            self.external_a = external_a
        new: dict[str, _Board] = {}
        for spec in boards:
            old = self._boards.get(spec.key)
            if old is not None and old.spec == spec:
                new[spec.key] = old
            else:
                fresh = _Board(spec)
                if old is not None:
                    fresh.online = old.online
                new[spec.key] = fresh
                self._learn("." * spec.rack.cells, None)
        for key in self._boards.keys() - new.keys():
            self.reports.forget(key)
            self.sessions.forget(key)
        self._boards = new

    def trusted(self, key: str, ok: bool) -> None:
        """Whether what Home Assistant shows of a reporting board can be
        trusted. Losing trust puts it at its maximum at once and forgets its
        boot and session (outstanding commands of that session can never
        land later: the board refuses them in any other session), so only a
        fresh probe, a new open and reports in that session bring it back."""
        st = self._boards[key]
        if not ok and not st.distrusted:
            st.clear()
            self.reports.forget(key)
            self.sessions.forget(key)
        st.distrusted = not ok

    # --- what is asked

    def want(self, location: str, want: Want) -> None:
        self._wants[location] = want
        self._learn(want.grid.upper(), None)

    def online(self, key: str, up: bool, now: float | None = None) -> None:
        if now is not None:
            self._now = max(self._now, now)
        st = self._boards[key]
        if up and not st.online and st.spec.legacy:
            # Back after being unreachable (perhaps restarted, dark): it gets
            # what it was last sent again, as 0.0.47's recovery paint did;
            # anything sent before may be what it shows until that settles.
            st.schedule_sent = None
            # A restart ends Manual control: it is delivered again, at once,
            # and no confirmation of a send from before the reconnect counts
            # for it (Gustav's re-review of 7d0895e, P2). What is reserved
            # stays as it is.
            st.manual_done = False
            st.manual_ops.clear()
            st.manual_since = None
            st.manual_last = -math.inf
            st.manual_wait = ACK_RESEND
            if st.schedule:
                # It may show anything sent before, or have restarted dark:
                # one op, so the resend that follows settles over all of it.
                states = [state for op in st.schedule for state in op.states]
                boot = (BOOT_PICTURE, None, st.schedule[-1].states[0][2])
                self._schedule_op(st, (*states, boot), self._now)
        st.online = up

    # --- reports

    def report(self, key: str, report: Report, now: float) -> None:
        self._report(key, report, now)
        st = self._boards.get(key)
        if st is not None:
            # A report of a new boot starts an unresolved challenge at once:
            # a failure counts from it (review of 09d111f, P2-1).
            self._update_health(st, self._now)

    def _report(self, key: str, report: Report, now: float) -> None:
        self._now = max(self._now, now)
        st = self._boards.get(key)
        verdict = self.reports.observe(key, report, now)
        if verdict == "adopted":
            self.sessions.established(key, report, now)
            if st is not None:
                st.clear()
            return
        if verdict not in ("accepted", "confirmed"):
            return
        seen = self.sessions.observe(key, report, now)
        if st is not None:
            st.health.last_report_at = now
        if st is None:
            # No spec yet (not placed): boot and session are followed, so
            # the directory can trust its placement; nothing is reserved here.
            return
        if seen == "owned":
            st.clear()
            st.observed = report
            st.legacy = report.legacy
        elif seen == "lost":
            st.clear()
        elif seen == "kept":
            self._kept(st, report, now)

    def _kept(self, st: _Board, report: Report, now: float) -> None:
        st.observed = report
        if report.legacy != st.legacy:
            st.health.outside_actions += 1
            # Anything may have changed: unknown until a new picture and new
            # levels, both numbered above everything sent so far, confirm.
            st.legacy = report.legacy
            st.outside_at = self._now
            st.diverged = (st.last_p, st.last_l)
            st.sent_picture = st.sent_locator = None
            st.sent_levels = None
            st.sent_manual = None
        if st.diverged is not None and (
            report.pseq > st.diverged[0] and report.lseq > st.diverged[1]
        ):
            st.diverged = None
        if report.pseq > st.last_p or report.lseq > st.last_l:
            # Numbers this run never sent: another controller (unsupported).
            st.diverged = (report.pseq, report.lseq)
        covered = [o for o in st.outstanding if _covered(o.command, report)]
        st.outstanding = [o for o in st.outstanding if not _covered(o.command, report)]
        for o in covered:
            self._confirmed(st, o, now)
        self._diverged_content(st, report, now)
        if not report.manual and not any(
            isinstance(o.command, Manual) and o.command.manual for o in st.outstanding
        ):
            st.frozen = None

    def _diverged_content(self, st: _Board, report: Report, now: float) -> None:
        """A channel whose newest number is reached but whose content is not
        what was sent (a later command in the channel overtook a lost one:
        a Manual switch over a locate, a paint keeping a locator that never
        landed) is asked again, as a new request with new numbers."""
        if st.diverged is not None:
            return
        if report.pseq == st.last_p and st.sent_picture is not None:
            held = self._known.get(report.picture)
            grid, locator, until = st.sent_picture[0], st.sent_locator, st.sent_picture[2]
            ran_out = until is not None and until <= now
            if (
                held is None
                or held[0] != grid
                or (held[1] != locator and not (held[1] is None and ran_out))
            ):
                st.sent_picture = st.sent_locator = None
            if st.sent_manual is not None and report.manual != st.sent_manual:
                st.sent_manual = None
        reported = Levels(report.level, report.locate, report.ambient)
        if report.lseq == st.last_l and st.sent_levels not in (None, reported):
            st.sent_levels = None

    # --- what each board may draw

    def _learn(self, grid: str, locator: tuple[Any, ...] | None) -> None:
        print_ = fingerprint(grid, locator)
        self._known[print_] = (grid, locator)
        self._known.move_to_end(print_)
        while len(self._known) > KNOWN_PICTURES:
            self._known.popitem(last=False)

    def _owned(self, key: str) -> tuple[int, int] | None:
        return self.sessions.owned(key)

    def _held(self, st: _Board) -> PictureKey | None:
        """The reported picture, if this run can cost it."""
        if st.observed is None:
            return None
        return self._known.get(st.observed.picture)

    def _unknown(self, key: str) -> bool:
        st = self._boards[key]
        owned = self._owned(key)
        obs = st.observed
        return (
            st.distrusted
            or self.reports.candidate(key) is not None
            or owned is None
            or obs is None
            or (obs.boot, obs.session) != owned
            or st.diverged is not None
            or self._held(st) is None
        )

    def _states(
        self, st: _Board, commands: list[Sequenced]
    ) -> tuple[set[tuple[PictureKey, Levels]], bool, bool]:
        """Every (picture, levels) the board may hold, whether it may be
        under Manual control, and whether it may be drawing them."""
        obs = st.observed
        assert obs is not None
        held = self._held(st)
        assert held is not None
        pictures = reachable_pictures(held, commands, st.spec.locate_default)
        levels = reachable_levels(Levels(obs.level, obs.locate, obs.ambient), commands)
        manual = obs.manual or any(isinstance(c, Manual) and c.manual for c in commands)
        drawing = not obs.manual or any(_ends_manual(c) for c in commands)
        return {(p, lv) for p in pictures for lv in levels}, manual, drawing

    def _cost(
        self,
        st: _Board,
        states: Iterable[tuple[PictureKey, Levels]],
        manual: bool,
        drawing: bool,
    ) -> Range | None:
        """The range over ``states``; None if it cannot be costed."""
        spec = st.spec
        rows: list[tuple[float, ...]] = []
        lows: list[float] = []
        if manual:
            if st.frozen is None:
                return None
            rows.append(st.frozen[0])
            lows.append(st.frozen[1])
        if drawing:
            for (grid, locator), levels in states:
                high_rows, low = board_bounds(spec, grid, locator, levels)
                rows.append(high_rows)
                lows.append(low)
        if not rows:
            return Range(0.0, 0.0)
        high = sum(reserve(*rows)) - spec.standing_ma
        low = min(lows) - spec.standing_ma
        return Range(max(0.0, low) / 1000, max(0.0, high) / 1000)

    def _maximum(self, st: _Board) -> Range:
        return Range(0.0, st.spec.max_illumination_ma / 1000)

    def range(self, key: str) -> Range:
        """The illumination current (A) the board may draw now."""
        st = self._boards[key]
        if st.spec.legacy:
            return self._schedule_range(st, self._schedule_states(st))
        if self._unknown(key):
            return self._maximum(st)
        states, manual, drawing = self._states(st, [o.command for o in st.outstanding])
        found = self._cost(st, states, manual, drawing)
        return found if found is not None else self._maximum(st)

    # --- older firmware (spec 8.3)

    def _schedule_op(self, st: _Board, states: Iterable[tuple[str, Any, Levels]], at: float) -> int:
        self._ops += 1
        st.schedule.append(_Op(self._ops, at, tuple(dict.fromkeys(states)), self._now))
        while len(st.schedule) > SCHEDULE_OPS_KEPT:
            st.schedule[:2] = [_merged(st.schedule[0], st.schedule[1])]
        return self._ops

    def dispatched(self, key: str, op: int, at: float) -> None:
        """The paint blueprint made every call of send ``op`` by ``at``: its
        two seconds start now. Anything else (a number this run did not
        give, a board this controller does not drive) changes nothing."""
        st = self._boards.get(key)
        if st is None or not st.spec.legacy or op <= 0:
            return
        if op in st.manual_ops or any(o.number == op for o in st.schedule):
            st.health.last_confirmed_send = max(st.health.last_confirmed_send or 0, op)
            st.health.last_confirmed_at = at
        if op in st.manual_ops:
            # Manual control reached every board: no more tries. Nothing is
            # released by it.
            st.manual_ops.clear()
            st.manual_since = None
            st.manual_wait = ACK_RESEND
            st.manual_done = True
            return
        for i, found in enumerate(st.schedule):
            if found.number == op and found.at == math.inf:
                st.schedule[i] = replace(found, at=at)
                st.resend_wait = ACK_RESEND
                return

    def outside_at(self, key: str) -> float | None:
        """When a report of a board this controller drives last showed an
        action sent from outside it (None: never, this run)."""
        st = self._boards.get(key)
        return None if st is None else st.outside_at

    def awaiting(self, key: str) -> float | None:
        """Since when a send to an older board waits for the blueprint's
        confirmation (None: nothing does)."""
        st = self._boards.get(key)
        if st is None or not st.spec.legacy:
            return None
        # A send superseded by Manual control will never be confirmed (its
        # run stopped): what it may light stays reserved, but it is not
        # waited for (Gustav's re-review of dbda525, P3).
        waiting = self._waited(st)
        since = [waiting[0].sent] if waiting else []
        if st.manual_since is not None:
            since.append(st.manual_since)
        return min(since) if since else None

    def _waited(self, st: _Board) -> list[_Op]:
        """The unconfirmed sends still waited for: not those Manual control
        superseded (their run stopped; they stay reserved)."""
        return [op for op in self._unconfirmed(st) if op.number >= st.superseded_below]

    @staticmethod
    def _unconfirmed(st: _Board) -> list[_Op]:
        """The sends after the newest one confirmed (or stamped otherwise):
        an older unconfirmed send is behind one the board has taken."""
        out: list[_Op] = []
        for op in st.schedule:
            out = [*out, op] if op.at == math.inf else []
        return out

    def _schedule_base(self, st: _Board) -> int:
        """Index of the newest op whose two seconds have passed: what the
        board shows by now, under the FIFO assumption (0: none has)."""
        since = self._now - SETTLE_SECONDS
        base = 0
        for i, op in enumerate(st.schedule):
            if op.at <= since:
                base = i
        return base

    def _schedule_states(self, st: _Board) -> list[tuple[str, Any, Levels]]:
        """What an older board may show: the newest op that has had its two
        seconds and every op after it; every op while Manual control holds
        what it drew or while the board is unreachable (it may have missed
        anything sent)."""
        if not st.schedule:
            return []
        ops = st.schedule
        if st.schedule_held or not st.online:
            # Manual control freezes the located bin as it is (the hold
            # does not end it); unreachable, it may have missed anything.
            return list(dict.fromkeys(state for op in ops for state in op.states))
        ops = ops[self._schedule_base(st) :]
        return list(dict.fromkeys(state for op in ops for state in self._op_states(op)))

    def _op_states(self, op: _Op) -> tuple[tuple[str, Any, Levels], ...]:
        if op.hold > 0 and self._now >= op.at + SETTLE_SECONDS + op.hold:
            return tuple(dict.fromkeys((g, None, lv) for g, _, lv in op.states))
        return op.states

    def _schedule_rows(
        self, st: _Board, states: Iterable[tuple[str, Any, Levels]]
    ) -> tuple[list[tuple[float, ...]], list[tuple[float, ...]]]:
        """Each state's (most, least) per strand, standing current included."""
        highs: list[tuple[float, ...]] = []
        lows: list[tuple[float, ...]] = []
        spec = st.spec
        for g, loc, lv in states:
            if g == UNKNOWN:  # anything, dark included
                highs.append((spec.strand_cap_ma,) * spec.row_count)
                lows.append((spec.standing_ma / spec.row_count,) * spec.row_count)
                continue
            high_rows, low_rows = board_row_bounds(spec, g, loc, lv)
            highs.append(high_rows)
            lows.append(low_rows)
        return highs, lows

    def _schedule_range(self, st: _Board, states: list[tuple[str, Any, Levels]]) -> Range:
        if not states:
            return self._maximum(st)  # nothing sent this run: unknown
        highs, lows = self._schedule_rows(st, states)
        high = sum(reserve(*highs)) - st.spec.standing_ma
        # Row by row: its boards take a send each when they take it, so one
        # half may show one state while the other shows another.
        low = sum(min(rows) for rows in zip(*lows, strict=True)) - st.spec.standing_ma
        return Range(max(0.0, low) / 1000, max(0.0, high) / 1000)

    def _admit_legacy(
        self,
        key: str,
        new_states: list[tuple[str, Any, Levels]],
        ranges: dict[str, Range],
        contested: bool,
    ) -> bool:
        """A rack of older boards is several boards that each take a send
        when they take it: while it lands, any row may still show any state
        it may show now, or the new one. Admitted when every row's most in
        the new states is within that row's least now (whichever board takes
        it first, nothing rises), or - not contested - when the reservation
        over both, row by row, fits the budget."""
        st = self._boards[key]
        now_states = self._schedule_states(st)
        if now_states:
            new_high, _ = self._schedule_rows(st, new_states)
            _, now_low = self._schedule_rows(st, now_states)
            ceiling = [min(rows) for rows in zip(*now_low, strict=True)]
            most = [max(rows) for rows in zip(*new_high, strict=True)]
            if all(m <= c + 1e-9 for m, c in zip(most, ceiling, strict=True)):
                return True
        if contested:
            return False
        both = self._schedule_range(st, [*now_states, *new_states])
        others = sum(r.high for name, r in ranges.items() if name != key)
        total = self.standing_a() + self.external_a + others + both.high
        return total <= self.budget_a + 1e-9

    def _prune_schedule(self, st: _Board) -> None:
        if st.schedule and not st.schedule_held and st.online:
            st.schedule = st.schedule[self._schedule_base(st) :]

    def _freeze(self, st: _Board) -> None:
        """While a Manual(True) of this run may still land, the rows it would
        freeze: anything the board may draw before it lands, every command
        sent since included (the levels channel goes on without it)."""
        obs = st.observed
        if obs is None or self._held(st) is None or (obs.manual and st.frozen is None):
            st.frozen = None
            return
        states, _, _ = self._states(st, [o.command for o in st.outstanding])
        bounds = [board_bounds(st.spec, g, loc, lv) for (g, loc), lv in states]
        rows = [high for high, _ in bounds]
        lows = [low for _, low in bounds]
        if st.frozen is not None:
            rows.append(st.frozen[0])
            lows.append(st.frozen[1])
        st.frozen = (reserve(*rows), min(lows))

    def _destination(self, key: str, command: Sequenced) -> Range:
        """What ``command`` takes the board to once it lands (both its
        channels newest): exact for a replace paint and a locate, whatever
        the board shows now."""
        st = self._boards[key]
        if isinstance(command, Paint) and command.replace:
            return self._cost(st, {((command.grid.upper(), None), command.levels)}, False, True)  # type: ignore[return-value]
        if isinstance(command, Locate):
            located = self._locator_key(st, command)
            states = {
                ((command.grid.upper(), located), command.levels),
                ((command.grid.upper(), None), command.levels),
            }
            return self._cost(st, states, False, True)  # type: ignore[return-value]
        if self._unknown(key):
            return self._maximum(st)
        current = [o.command for o in st.outstanding]
        states, manual, drawing = self._states(st, current)
        if isinstance(command, Paint):
            locators = {p[1] for p, _ in states}
            states = {((command.grid.upper(), loc), command.levels) for loc in locators}
        elif isinstance(command, SetLevels):
            states = {(p, command.levels) for p, _ in states}
        elif isinstance(command, Manual) and not command.manual:
            manual, drawing = False, True
        found = self._cost(st, states, manual, drawing)
        return found if found is not None else self._maximum(st)

    def _locator_key(self, st: _Board, command: Locate) -> tuple[Any, ...]:
        cell = parse_bin(command.bin)
        assert cell is not None
        canonical = f"{chr(ord('A') + cell[0])}{cell[1] + 1}"
        colour = locate_colour(command.colour, st.spec.locate_default)
        return (canonical, colour, command.session, command.pseq)

    def standing_a(self) -> float:
        return sum(st.spec.standing_ma for st in self._boards.values()) / 1000

    def reserved_a(self) -> float:
        """Standing current, every board's highest illumination, the rest."""
        highs = sum(self.range(key).high for key in self._boards)
        return self.standing_a() + highs + self.external_a

    # --- what the integration reads

    def outstanding(self, key: str) -> list[Sequenced]:
        return [o.command for o in self._boards[key].outstanding]

    def newest(self, key: str) -> tuple[int, int]:
        """The newest picture and levels numbers sent to the board in the
        session this run owns (0: none yet)."""
        st = self._boards[key]
        return st.last_p, st.last_l

    def session_owned(self, key: str) -> bool:
        return self._owned(key) is not None

    def contested(self, now: float) -> bool:
        """Any board contested: no increase anywhere (amendment 3). Asking
        also lets ten quiet minutes clear it, report or not."""
        return any([self.sessions.contested(key, now) for key in self._boards])

    # --- diagnostics (docs 8.7)

    def called(self, key: str, command: Command, at: float) -> None:
        """The dispatcher made the call for ``command`` (its outcome may still
        be unknown): timing counts from a command's first call."""
        st = self._boards.get(key)
        if st is None:
            return
        st.health.sent += 1
        o = self._dequeued(st, command)
        if o is not None:
            o.call_started(command)
            o.failed_at = None  # a call for it was made
            if o.called_at is None:
                o.called_at = at

    @staticmethod
    def _outstanding(st: _Board, command: Command) -> _Out | None:
        """The outstanding command a dispatcher outcome is about (a retry may
        go as another command: matched by its copies too)."""
        for o in st.outstanding:
            if (
                _same(o.command, command)
                or any(_same(c, command) for c, _ in o.copies)
                or any(_same(c, command) for c in o.calls)
            ):
                return o
        return None

    def _dequeued(self, st: _Board, command: Command) -> _Out | None:
        """The outstanding command a dispatcher outcome is about, with its
        oldest waiting copy taken off the queue."""
        for o in st.outstanding:
            if o.dequeue(command):
                return o
        return self._outstanding(st, command)

    def call_failed(self, key: str, command: Command, at: float, reason: str) -> None:
        """The call for ``command`` could not be made, failed, timed out or
        was dropped from the queue: the command stays outstanding."""
        st = self._boards.get(key)
        if st is None:
            return
        h = st.health
        # After its call had started, called() took the copy off the queue:
        # a later copy still waiting is not this one. Before it (no action,
        # dropped), the oldest waiting copy leaves now.
        after = reason in AFTER_CALL
        o = self._outstanding(st, command) if after else self._dequeued(st, command)
        if reason == "timed_out":
            h.timed_out += 1
            # Made, outcome unknown: a missed report counts from it.
            if o is not None and o.called_at is None:
                o.called_at = at
        elif reason in QUEUE_DROPS:
            h.dropped += 1
            if reason != "dropped":
                # Superseded or run out before its call: counted, never a
                # failure, and never delivered (review of 09d111f, P2-2).
                return
        else:
            h.failed += 1
        h.last_failure_at, h.last_failure_reason = at, reason
        if reason != "dropped" and o is not None and o.failed_at is None:
            o.failed_at = at

    def _confirmed(self, st: _Board, o: _Out, now: float) -> None:
        """A report covers ``o``: its reservation is settled (by the caller).
        Delivery statistics count only a command whose call was made: a
        newer number also settles one dropped before its call, which never
        reached the board (review of 09d111f, P2-2)."""
        if o.called_at is None:
            return
        h = st.health
        start = o.called_at
        ms = max(0, round((now - start) * 1000))
        h.last_confirmation_ms = ms
        h.slowest_confirmation_ms = max(h.slowest_confirmation_ms or 0, ms)
        h.last_confirmed_at = now
        if now - start > SLOW_CONFIRMATION:
            h.slow_confirmations += 1

    def _update_health(self, st: _Board, now: float) -> None:
        """Since when the board is genuinely failing: commands unanswered past
        the retry, a call that failed, or a session that does not open while
        the board reports. Waiting for power, contention or an untrusted
        placement never count; a retry never restarts the count."""
        h = st.health
        key = st.spec.key
        if not st.online:
            h.unowned_since = None
            h.failing_since = None
            return
        # Not owned, or owned but the board's report shows another boot or
        # session, or a boot challenge is unanswered (Gustav's review of
        # 09d111f, P2-1): the session is not established, whatever the
        # previous one still holds.
        if self._unknown_session(key):
            if h.unowned_since is None:
                h.unowned_since = now
        else:
            h.unowned_since = None
        origins: list[float] = []
        missed = False
        for o in st.outstanding:
            # Only a call made can go unanswered: a queued or dropped command
            # never reached the board (re-review of 58e9c4d); a failed call
            # counts from the failure itself (its command's failed_at).
            if o.called_at is not None and now >= o.called_at + RETRY_AFTER:
                origins.append(o.called_at)
                missed = True
        if missed and h.last_failure_reason != "missed_report":
            h.last_failure_at, h.last_failure_reason = now, "missed_report"
        origins += [o.failed_at for o in st.outstanding if o.failed_at is not None]
        contested = self.sessions.contested(key, now)
        if (
            h.unowned_since is not None
            and now >= h.unowned_since + RETRY_AFTER
            and not contested
            and not st.distrusted
        ):
            origins.append(h.unowned_since)
        if not origins:
            h.failing_since = None
        elif h.failing_since is None:
            h.failing_since = min(origins)

    def pending_reason(self, key: str, now: float) -> str | None:
        """Why the board is not confirmed, from the controller's own state
        (docs 8.7); None while confirmed or offline."""
        st = self._boards[key]
        delivery = self.delivery(key)
        if delivery in ("confirmed", "offline"):
            return None
        if st.spec.legacy:
            if st.health.blocked is not None:
                return st.health.blocked
            return "awaiting_confirmation" if self.awaiting(key) is not None else None
        if st.distrusted:
            return "topology_incomplete"
        if self._unknown_session(key):
            return "contested" if self.sessions.contested(key, now) else "awaiting_session"
        if delivery == "unconfirmed":
            return "outside_action"
        if any(o.failed_at is not None for o in st.outstanding):
            return "dispatch_failed"
        if st.outstanding:
            if all(o.called_at is None for o in st.outstanding):
                return "awaiting_dispatch"  # no call made yet
            return "awaiting_report"
        if self._wants.get(st.spec.rack.location) is None:
            return "awaiting_request"
        if st.health.blocked is not None:
            return st.health.blocked
        return "awaiting_report"

    def health(self, key: str, now: float) -> dict[str, Any]:
        """Everything diagnostics show of one board (docs 8.7). Times are
        this controller's clock; the link turns them into timestamps."""
        st = self._boards[key]
        if st.spec.legacy:
            return self._legacy_health(st, now)
        self._update_health(st, max(self._now, now))
        h = st.health
        delivery = self.delivery(key)
        obs = st.observed
        want = self._wants.get(st.spec.rack.location)
        return {
            "delivery": delivery,
            "pending_reason": self.pending_reason(key, now),
            "reserved_a": st.spec.standing_ma / 1000 + self.range(key).high,
            "behind": want is not None and delivery != "confirmed",
            "boot": None if obs is None else obs.boot,
            "session": None if obs is None else obs.session,
            "confirmed_picture": None if obs is None else f"{obs.picture:08x}",
            "confirmed_levels": (None if obs is None else [obs.level, obs.locate, *obs.ambient]),
            "outstanding": len(st.outstanding),
            "queued": sum(o.queued for o in st.outstanding),
            "queued_since": min(
                (o.queued_since for o in st.outstanding if o.queued_since is not None),
                default=None,
            ),
            "unanswered": sum(1 for o in st.outstanding if o.called_at is not None),
            "failing_since": h.failing_since,
            "last_report_at": h.last_report_at,
            "last_confirmed_at": h.last_confirmed_at,
            "last_failure_at": h.last_failure_at,
            "last_failure_reason": h.last_failure_reason,
            "last_confirmation_ms": h.last_confirmation_ms,
            "slowest_confirmation_ms": h.slowest_confirmation_ms,
            "slow_confirmations": h.slow_confirmations,
            "sent": h.sent,
            "retried": h.retried,
            "failed": h.failed,
            "timed_out": h.timed_out,
            "dropped": h.dropped,
            "outside_actions": h.outside_actions,
        }

    def _legacy_health(self, st: _Board, now: float) -> dict[str, Any]:
        """A rack of older boards (one sensor per rack, docs 8.7)."""
        key = st.spec.key
        h = st.health
        # The same supersession rule as awaiting(): no resend is shown for
        # a send Manual control superseded (review of 09d111f, P3-1).
        pending = self._waited(st)
        if st.manual_done:
            manual = "confirmed"
        elif st.manual_ops:
            manual = "waiting"
        else:
            manual = None
        if st.manual_ops:
            resend: float | None = st.manual_last + st.manual_wait
        elif pending:
            resend = pending[-1].sent + st.resend_wait
        else:
            resend = None
        return {
            "delivery": self.delivery(key),
            "pending_reason": self.pending_reason(key, now),
            "reserved_a": st.spec.standing_ma / 1000 + self.range(key).high,
            "awaiting_since": self.awaiting(key),
            "last_send": h.last_send,
            "last_confirmed": h.last_confirmed_send,
            "last_confirmed_at": h.last_confirmed_at,
            "next_resend_at": resend,
            "manual_delivery": manual,
            "sent": h.sent,
        }

    def delivery(self, key: str) -> str:
        """offline, unconfirmed (a legacy action, spec 7), unknown, pending or
        confirmed: confirmed only when a
        sequenced picture and levels sent in the session this run owns are
        both reported with exactly the content asked."""
        st = self._boards[key]
        if not st.online:
            return "offline"
        if st.spec.legacy:
            return "unconfirmed" if st.schedule else "unknown"
        if not self._unknown_session(key) and st.diverged is not None:
            return "unconfirmed"  # a legacy action since (spec 7)
        if self._unknown(key):
            return "unknown"
        want = self._wants.get(st.spec.rack.location)
        obs = st.observed
        assert obs is not None
        if want is None or st.outstanding or st.last_p == 0:
            return "pending"
        if want.manual:
            # Manual control sent in this session and reported on.
            return (
                "confirmed"
                if obs.manual and st.sent_manual and obs.pseq == st.last_p
                else "pending"
            )
        if st.last_l == 0:
            return "pending"
        held = self._held(st)
        assert held is not None
        grid, locator = held
        expect = self._picture_key(want, self._now)
        sent = self._sent_key(st, self._now)
        ok = (
            sent is not None
            and sent[:2] == expect[:2]
            and grid == want.grid.upper()
            and (locator == (None if sent[1] is None else st.sent_locator))
            and Levels(obs.level, obs.locate, obs.ambient) == want.levels
            and st.sent_levels == want.levels
            and not obs.manual
            and obs.pseq == st.last_p
            and obs.lseq == st.last_l
        )
        return "confirmed" if ok else "pending"

    # --- what to send

    def _picture_key(self, want: Want, now: float) -> tuple[str, object, float | None]:
        locator = want.locator
        if locator is None or (locator.until is not None and locator.until <= now):
            return (want.grid.upper(), None, None)
        return (want.grid.upper(), locator.ident, locator.until)

    def _sent_key(self, st: _Board, now: float) -> tuple[str, object, float | None] | None:
        sent = st.sent_picture
        if sent is not None and sent[1] is not None and sent[2] is not None and sent[2] <= now:
            return (sent[0], None, None)  # the board ends the hold itself
        return sent

    def _admit(
        self, key: str, command: Sequenced, ranges: dict[str, Range], contested: bool
    ) -> bool:
        return self._admit_range(
            key, ranges[key], self._destination(key, command), ranges, contested
        )

    def _fits_from_dark(self, key: str, command: Sequenced, ranges: dict[str, Range]) -> bool:
        """Whether ``command`` can follow once the board is dark: with the
        others at what they hold now, or at what they are asked for where
        they are on their way down to it (two boards each waiting for the
        other to come down - from Manual control, from an unconfirmed
        transition - both go through dark rather than wait for ever)."""
        others = sum(
            min(r.high, self._aim_high(name, r)) for name, r in ranges.items() if name != key
        )
        new = self._destination(key, command)
        return self.standing_a() + self.external_a + others + new.high <= self.budget_a + 1e-9

    def _aim_high(self, key: str, now_range: Range) -> float:
        """The most an online board with a known session draws once it shows
        what it is asked for; what it may draw now for any other board."""
        st = self._boards[key]
        want = self._wants.get(st.spec.rack.location)
        if want is None or want.manual or not st.online or st.spec.legacy:
            return now_range.high
        if self._unknown_session(key) or self._unknown(key):
            return now_range.high
        obs = st.observed
        assert obs is not None
        target = self._picture_key(want, self._now)
        picture = self._picture_command(
            st, want, target, obs.boot, obs.session, st.last_p + 1, st.last_l + 1, self._now
        )
        found = self._destination(key, picture)
        if not (isinstance(picture, Locate) or (isinstance(picture, Paint) and picture.replace)):
            return now_range.high  # not exact: what it shows now still counts
        return found.high

    def handshakes(self, keys: Iterable[str], now: float) -> list[tuple[str, Command]]:
        """The probes and opens due now for ``keys`` (reachable reporting
        boards, placed or not): they change nothing a board shows."""
        out: list[tuple[str, Command]] = []
        for key in keys:
            for boot, nonce in self.reports.probes_due(key, now):
                out.append((key, Probe(boot, nonce)))
            for boot, nonce in self.sessions.opens_due(key, now):
                out.append((key, Open(boot, nonce)))
        return out

    def step(self, now: float) -> list[tuple[str, Command]]:
        """Everything to send now: probes, opens, retries, new commands."""
        self._now = now
        out: list[tuple[str, Command]] = self.handshakes(
            [key for key, st in self._boards.items() if st.online and not st.spec.legacy], now
        )
        contested = self.contested(now)
        for key, st in self._boards.items():
            if st.online and not st.spec.legacy and not self._unknown_session(key):
                out.extend((key, c) for c in self._retries(st, now, contested))
            if st.spec.legacy:
                self._prune_schedule(st)
        for st in self._boards.values():
            if not st.spec.legacy:
                self._update_health(st, now)
        ranges = {key: self.range(key) for key in self._boards}
        for key in sorted(self._boards):
            if self._boards[key].spec.legacy:
                actions = self._next_legacy(key, now, ranges, contested)
                if actions:
                    st = self._boards[key]
                    st.health.sent += 1
                    st.health.last_send = actions[0].op
                out.extend((key, action) for action in actions)
                ranges[key] = self.range(key)
                continue
            command = self._next(key, now, ranges, contested)
            if command is not None:
                out.append((key, command))
                ranges[key] = self.range(key)
        return out

    def _unknown_session(self, key: str) -> bool:
        st = self._boards[key]
        owned = self._owned(key)
        return (
            owned is None
            or st.observed is None
            or (st.observed.boot, st.observed.session) != owned
            or self.reports.candidate(key) is not None
        )

    def _retries(self, st: _Board, now: float, contested: bool) -> list[Sequenced]:
        owned = self._owned(st.spec.key)
        assert owned is not None
        out: list[Sequenced] = []
        for o in st.outstanding:
            if o.retried or now < o.sent_at + RETRY_AFTER:
                continue
            remaining = 0.0
            if isinstance(o.command, Locate) and o.command.seconds > 0:
                remaining = o.command.seconds - (now - o.sent_at)
            found = retry_command(o.command, st.last_p, st.last_l, remaining, owned[1])
            again = found if isinstance(found, (Paint, Locate, SetLevels, Manual)) else None
            if again is not None and not self._retry_admitted(st.spec.key, again, contested):
                # A retry is a new decision: admitted like any command (only
                # decreases while contested or over budget). It stays
                # outstanding (reserved) and goes once it is admitted.
                continue
            o.retried = True
            if again is not None:
                self.retries += 1
                st.health.retried += 1
                o.enqueue(again, now)
                out.append(again)
        if now >= st.recovered_at + RECOVER_AFTER:
            late = [
                o
                for o in st.outstanding
                if o.retried and now >= o.sent_at + RETRY_AFTER + RECOVER_AFTER
            ]
            newest_p = any(getattr(o.command, "pseq", None) == st.last_p for o in late)
            newest_l = any(getattr(o.command, "lseq", None) == st.last_l for o in late)
            if newest_p or newest_l:
                # Lost twice: ask again, as a new request with new numbers.
                st.recovered_at = now
                if newest_p:
                    st.sent_picture = st.sent_locator = None
                    st.sent_manual = None
                if newest_l:
                    st.sent_levels = None
        return out

    def _retry_admitted(self, key: str, command: Sequenced, contested: bool) -> bool:
        ranges = {name: self.range(name) for name in self._boards}
        return self._admit(key, command, ranges, contested)

    def _send(
        self,
        st: _Board,
        command: Sequenced,
        now: float,
        picture: tuple[str, object, float | None] | None = None,
    ) -> Sequenced:
        """Take the numbers ``command`` was built with, and record it."""
        key = st.spec.key
        if hasattr(command, "pseq"):
            _, _, number = self.sessions.take(key, "p")
            assert number == command.pseq
            st.last_p = number
        if hasattr(command, "lseq"):
            _, _, number = self.sessions.take(key, "l")
            assert number == command.lseq
            st.last_l = number
        out = _Out(command, now)
        out.enqueue(command, now)
        st.outstanding.append(out)
        st.health.blocked = None
        if any(isinstance(o.command, Manual) and o.command.manual for o in st.outstanding):
            self._freeze(st)
        if isinstance(command, (Paint, Locate)):
            st.sent_picture = picture
            if isinstance(command, Locate):
                located = self._locator_key(st, command)
                self._learn(command.grid.upper(), located)
                st.sent_locator = located
            elif command.replace:
                st.sent_locator = None
            self._learn(command.grid.upper(), None)
            if isinstance(command, Paint) and not command.replace and self._held(st) is not None:
                states, _, _ = self._states(st, self.outstanding(key))
                for (grid, locator), _ in states:
                    self._learn(grid, locator)
            if _ends_manual(command):
                st.sent_manual = False
            st.sent_levels = command.levels
        if isinstance(command, SetLevels):
            st.sent_levels = command.levels
        if isinstance(command, Manual):
            st.sent_manual = command.manual
        return command

    def _next(
        self, key: str, now: float, ranges: dict[str, Range], contested: bool
    ) -> Sequenced | None:
        st = self._boards[key]
        want = self._wants.get(st.spec.rack.location)
        if want is None or not st.online or self._unknown_session(key):
            return None
        obs = st.observed
        assert obs is not None
        boot, session = obs.boot, obs.session
        p, lv = st.last_p + 1, st.last_l + 1

        if want.manual:
            if st.sent_manual is True:
                return None
            # Manual control lights nothing new: the rows keep what they
            # show (and what is set by hand), so it always goes.
            return self._send(st, Manual(boot, p, True, session=session), now)

        manual_on = st.sent_manual is True or (st.sent_manual is None and obs.manual)
        target = self._picture_key(want, now)
        picture_differs = self._sent_key(st, now) != target
        levels_differ = st.sent_levels != want.levels
        picture = self._picture_command(st, want, target, boot, session, p, lv, now)
        blocked: Sequenced | None = None
        if manual_on and not (picture_differs and _ends_manual(picture)):
            command: Sequenced = Manual(boot, p, False, session=session)
            if self._admit(key, command, ranges, contested):
                return self._send(st, command, now)
            blocked = command
        elif picture_differs:
            if self._admit(key, picture, ranges, contested):
                return self._send(st, picture, now, target)
            blocked = picture
            if levels_differ:
                dim = SetLevels(boot, lv, want.levels, session=session)
                if not self._unknown(key) and self._admit(key, dim, ranges, contested):
                    return self._send(st, dim, now)
        elif levels_differ:
            command = SetLevels(boot, lv, want.levels, session=session)
            if self._admit(key, command, ranges, contested):
                return self._send(st, command, now)
            blocked = command
        if blocked is None:
            st.health.blocked = None
            return None
        st.health.blocked = "contested" if contested else "power_budget"
        dark = "." * st.spec.rack.cells
        if self._sent_key(st, now) == (dark, None, None) and st.sent_levels is not None:
            return None  # already on its way through dark
        # While contested the picture cannot follow, so a known board is left
        # as it is rather than taken through dark for nothing.
        if self._unknown(key) or (not contested and self._fits_from_dark(key, picture, ranges)):
            self.dark_recoveries += 1
            command = Paint(boot, p, lv, dark, True, want.levels, session=session)
            return self._send(st, command, now, (dark, None, None))
        return None

    def _next_legacy(
        self, key: str, now: float, ranges: dict[str, Range], contested: bool
    ) -> list[Legacy]:
        """Older firmware: the 0.0.47 actions, admitted the same way and
        reserved on the 2 s schedule."""
        st = self._boards[key]
        want = self._wants.get(st.spec.rack.location)
        if want is None or not st.online:
            return []
        pending = self._unconfirmed(st)
        if not want.manual:
            # Left (or never asked): no Manual retry; the picture sent next
            # ends it on the boards (replace_rack_levels).
            st.manual_ops.clear()
            st.manual_since = None
            st.manual_wait = ACK_RESEND
            st.manual_done = False
        dark = "." * st.spec.rack.cells
        if want.manual:
            pass  # Manual control is delivered on its own schedule, below
        elif pending and st.schedule_sent is not None and st.schedule_sent[2]:
            # Manual control was sent after the unconfirmed send: its number
            # replaced the send's on the grid sensor, so the blueprint run
            # making it has stopped and will never confirm it. Leaving Manual
            # (Lights off or any picture) goes now, with a new number;
            # everything sent stays reserved until it settles (Gustav's
            # re-review of 7d0895e, P2).
            st.schedule_sent = None
        elif (
            pending
            and want.locator is None
            and want.grid == dark
            and (st.schedule_sent is None or st.schedule_sent[0] != (dark, None, None))
        ):
            # Lights off does not wait for an unconfirmed send's retry
            # (Gustav's re-review of 62c7916, P2): it goes now, with a new
            # number, so a blueprint run still making the older send's calls
            # stops at its next one. Everything the older send may light
            # stays reserved until the dark send has settled (FIFO for the
            # calls already made).
            st.schedule_sent = None
        elif pending and now >= pending[-1].sent + st.resend_wait:
            # Not confirmed: it may never have been sent (no automation, a
            # failed call). Sent again, with a new number; the unconfirmed
            # one stays reserved until a newer send has settled.
            st.schedule_sent = None
            st.resend_wait = min(st.resend_wait * 2, ACK_RESEND_MAX)
        elif pending:
            # One send at a time: the blueprint runs in parallel, and a
            # second send's calls could land between the first's.
            return []
        target = self._picture_key(want, now)
        sent = st.schedule_sent
        shown = sent[0] if sent is not None else None
        if shown and shown[1] is not None and shown[2] is not None and shown[2] <= now:
            sent = ((shown[0], None, None), *sent[1:])  # type: ignore[index]  # ended there
        if want.manual:
            if st.manual_done and sent is not None and sent[2]:
                return []  # confirmed: it reached every board
            if st.manual_ops and now < st.manual_last + st.manual_wait:
                return []  # waiting for its confirmation
            if st.manual_ops:
                # Not confirmed: perhaps no automation ran, or a call failed
                # after some boards took it (1A but not 1B). Again, with a
                # new number and a growing wait.
                st.manual_wait = min(st.manual_wait * 2, ACK_RESEND_MAX)
            if sent is None or not sent[2]:
                st.schedule_held = True
                # Manual control may freeze a located bin past its hold: no
                # hold sent so far ends it any more.
                st.schedule = [replace(op, hold=0.0) for op in st.schedule]
                st.schedule_sent = (sent[0] if sent else None, sent[1] if sent else None, True)
            # Numbered (never settled: Manual control keeps everything
            # reserved), so a blueprint run it supersedes stops calling.
            self._ops += 1
            st.superseded_below = max(st.superseded_below, self._ops)
            st.manual_ops.add(self._ops)
            if len(st.manual_ops) > MANUAL_NUMBERS_KEPT:
                st.manual_ops.discard(min(st.manual_ops))  # bounded
            st.manual_last = now
            if st.manual_since is None:
                st.manual_since = now
            return [Legacy("set_manual_control", manual=True, op=self._ops)]
        if not st.schedule:
            # Whatever it shows from before this run counts until the first
            # action has had its two seconds.
            self._schedule_op(st, [(UNKNOWN, None, want.levels)], -math.inf)
        grid = want.grid.upper()
        located = None
        if target[1] is not None and want.locator is not None:
            colour = locate_colour(want.locator.colour, st.spec.locate_default)
            located = (want.locator.bin, colour, 0, 0)
        states: list[tuple[str, Any, Levels]] = [(grid, None, want.levels)]
        if located is not None:
            states.append((grid, located, want.levels))
        picture_differs = sent is None or sent[0] != target or sent[2]
        levels_differ = sent is None or sent[1] != want.levels
        if not picture_differs and not levels_differ:
            return []
        if picture_differs:
            new_states = states
        else:
            last = st.schedule[-1]
            new_states = [(g, loc, want.levels) for g, loc, _ in self._op_states(last)]
        new = self._schedule_range(st, new_states)
        if not self._admit_legacy(key, new_states, ranges, contested):
            others = sum(r.high for name, r in ranges.items() if name != key)
            from_dark = self.standing_a() + self.external_a + others + new.high
            already = sent is not None and sent[0] == (dark, None, None) and not sent[2]
            if (
                picture_differs
                and not already
                and (
                    any(g == UNKNOWN for g, _, _ in self._schedule_states(st))
                    or (not contested and from_dark <= self.budget_a + 1e-9)
                )
            ):
                # Unknown since this run started, or the change cannot go
                # straight from what is shown: through dark first.
                self.dark_recoveries += 1
                op = self._schedule_op(st, [(dark, None, want.levels)], math.inf)
                st.schedule_held = False
                st.schedule_sent = ((dark, None, None), want.levels, False)
                return [Legacy("replace_rack_levels", grid=dark, levels=want.levels, op=op)]
            return []
        actions: list[Legacy] = []
        if picture_differs:
            actions.append(Legacy("replace_rack_levels", grid=grid, levels=want.levels))
            if located is not None and want.locator is not None:
                until = want.locator.until
                seconds = 0 if until is None else max(1, math.ceil(until - now))
                actions.append(
                    Legacy(
                        "light_bin",
                        bin=want.locator.bin,
                        colour=want.locator.colour,
                        seconds=seconds,
                    )
                )
            op = self._schedule_op(st, states, math.inf)
            if located is not None and want.locator is not None and want.locator.until is not None:
                hold = actions[-1].seconds
                st.schedule[-1] = replace(st.schedule[-1], hold=float(hold))
            st.schedule_held = False
        else:
            actions.append(Legacy("set_levels", levels=want.levels))
            # They land on whatever the newest op left (FIFO): each op holds
            # every state the board may be in once it has landed.
            last = st.schedule[-1]
            op = self._schedule_op(
                st, [(g, loc, want.levels) for g, loc, _ in self._op_states(last)], math.inf
            )
            # A hold still running ends no earlier counted from this send.
            st.schedule[-1] = replace(st.schedule[-1], hold=last.hold)
        st.schedule_sent = (target, want.levels, False)
        return [replace(action, op=op) for action in actions]

    def _admit_range(
        self, key: str, old: Range, new: Range, ranges: dict[str, Range], contested: bool
    ) -> bool:
        """Worst case within budget, or a provable decrease (nothing can
        rise whatever the board shows now); only the latter while contested."""
        if new.high <= old.low + 1e-9:
            return True
        if contested:
            return False
        others = sum(r.high for name, r in ranges.items() if name != key)
        total = self.standing_a() + self.external_a + others + max(old.high, new.high)
        return total <= self.budget_a + 1e-9

    def _picture_command(
        self,
        st: _Board,
        want: Want,
        target: tuple[str, object, float | None],
        boot: int,
        session: int,
        p: int,
        lv: int,
        now: float,
    ) -> Paint | Locate:
        grid = want.grid.upper()
        sent = self._sent_key(st, now)
        locator = want.locator
        if target[1] is not None and locator is not None and (sent is None or sent[1] != target[1]):
            seconds = 0 if locator.until is None else max(1, math.ceil(locator.until - now))
            command: Paint | Locate = Locate(
                boot,
                p,
                lv,
                grid,
                locator.bin,
                locator.colour,
                seconds,
                want.levels,
                session=session,
            )
        else:
            command = Paint(boot, p, lv, grid, target[1] is None, want.levels, session=session)
        return command


__all__ = [
    "RECOVER_AFTER",
    "RETRY_AFTER",
    "BoardPower",
    "BoardSpec",
    "Want",
    "WantLocator",
    "bin_led_counts",
    "board_bounds",
    "board_illumination_ma",
    "board_rows",
]
