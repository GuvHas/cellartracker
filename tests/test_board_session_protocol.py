"""Board-enforced sessions (0.0.48, docs/board-protocol.md 5.5).

A board takes a sequenced command only in its current session. The board
raises its own session counter on every open_v2, so a late open can never
bring an older session back, and the integration owns a session only when a
fresh report shows its outstanding nonce with a session above the highest it
saw before the open (amendment 1). Every acknowledgement is scoped to (board,
boot, session, channel, number) (amendment 2); sessions opened by someone
else are counted and a board taken repeatedly is contested (amendment 3).

The deterministic tests follow the review's table; the randomized ones run
Home Assistant restarts, a stopped run's late commands and opens, lost,
duplicated and reordered messages, reboots, nonce collisions and two live
controllers against the board model.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import replace

import pytest

from cellar_tracker.board_protocol import (
    CONTEST_BACKOFF_MAX,
    MAX_COUNT,
    OPEN_BACKOFF_MAX,
    BoardModel,
    BoardMustReboot,
    Confirmation,
    Expected,
    Levels,
    Locate,
    Manual,
    NotOwned,
    Open,
    Paint,
    Probe,
    ReportTracker,
    SequenceExhausted,
    SessionTracker,
    SetLevels,
    Verdict,
    confirm,
    reachable_pictures,
    retry_command,
)
from cellar_tracker.board_report import fingerprint, parse_report

BOOT, OTHER_BOOT = 0x8FA21C04, 0x0BADF00D
AMBIENT = (255, 140, 40)
DEFAULT = (150, 120, 0)
GRID = "RUUPANW" * 7
DARK = "." * 49
L50 = Levels(50, 70, AMBIENT)
L100 = Levels(100, 100, AMBIENT)


def board(boot=BOOT) -> BoardModel:
    return BoardModel("Rack 2", 0, 7, 7, 7, boot, AMBIENT, DEFAULT, 750, 7)


def report(b: BoardModel):
    return parse_report(b.reports[-1])


def paint(session, pseq, lseq, grid=GRID, levels=L50, boot=BOOT, replace_=True):
    return Paint(boot, pseq, lseq, grid, replace_, levels, session=session)


def locate(session, pseq, lseq, seconds=120, bin_id="C5", boot=BOOT):
    return Locate(boot, pseq, lseq, GRID, bin_id, (0, 0, 0), seconds, L50, session=session)


class Nonces:
    """Deterministic nonces for a SessionTracker."""

    def __init__(self, *values):
        self.values = list(values)

    def __call__(self):
        return self.values.pop(0)


def own(tracker: SessionTracker, b: BoardModel, name="rack2", now=0.0) -> int:
    """Establish the board's boot and open a session, as the integration does."""
    tracker.established(name, report(b), now)
    ((boot, nonce),) = tracker.opens_due(name, now)
    assert b.accept(Open(boot, nonce)) == Verdict.APPLIED
    assert tracker.observe(name, report(b), now) == "owned"
    owned = tracker.owned(name)
    assert owned is not None
    return owned[1]


# --- the board ------------------------------------------------------------------


def test_a_board_takes_no_sequenced_command_before_a_session_is_open():
    b = board()
    assert b.accept(paint(0, 1, 1)) == Verdict.REFUSED
    assert b.accept(paint(1, 1, 1)) == Verdict.REFUSED
    assert report(b).session == 0
    assert b.accept(Probe(BOOT, 5)) == Verdict.APPLIED, "probes need no session"


def test_an_open_starts_both_channels_again_and_keeps_everything_drawn():
    b = board()
    b.accept(Open(BOOT, 11))
    b.accept(locate(1, 7, 3, seconds=120))
    b.tick(30)
    before = (b.grid, b.locator_key(), b.levels, b.manual, b.hold_left, b.locate_started)
    assert b.accept(Open(BOOT, 12)) == Verdict.APPLIED
    assert (b.pseq, b.lseq, b.session, b.session_nonce) == (0, 0, 2, 12)
    after = (b.grid, b.locator_key(), b.levels, b.manual, b.hold_left, b.locate_started)
    assert after == before, "hold, breathing phase, picture, levels, Manual all kept"


def test_an_open_for_another_boot_or_with_a_bad_nonce_is_refused():
    b = board()
    for bad in (Open(OTHER_BOOT, 5), Open(BOOT, 0), Open(BOOT, 2**31)):
        assert b.accept(bad) == Verdict.REFUSED
    assert report(b).session == 0 and report(b).refused == 3


def test_the_session_counter_never_wraps_the_board_reboots():
    b = board()
    b.session, b.session_nonce = MAX_COUNT, 9
    with pytest.raises(BoardMustReboot):
        b.accept(Open(BOOT, 10))


# --- the review's scenarios -----------------------------------------------------------


def test_ha_restart_with_an_old_command_in_flight():
    """The old run's command, delayed, arrives after the new run's open: refused."""
    b = board()
    old = SessionTracker(Nonces(101))
    own(old, b)
    _, session, n = old.take("rack2", "p")
    in_flight = paint(session, n, 1)
    new = SessionTracker(Nonces(202))  # Home Assistant restarted: nothing kept
    own(new, b)
    assert b.accept(in_flight) == Verdict.REFUSED
    assert report(b).pseq == 0, "the old command changed nothing"


def test_a_complete_backup_rollback_cannot_bring_a_stale_command_back():
    """Was the strict expected-failure test of the persistent allocator: a
    restored backup made it hand out numbers again that a late command still
    carried. Sessions keep nothing on disk, and the board refuses the late
    command whatever the new run numbers."""
    b = board()
    run1 = SessionTracker(Nonces(101))
    own(run1, b)
    taken = [run1.take("rack2", "p") for _ in range(70)]
    for _, session, n in taken[:40]:
        b.accept(paint(session, n, n, DARK))
    late = [paint(s, n, n, GRID) for _, s, n in taken[40:]]  # never delivered yet
    run2 = SessionTracker(Nonces(202))  # restored from any backup: nothing to restore
    own(run2, b)
    reused = [run2.take("rack2", "p") for _ in range(70)]
    assert {n for *_, n in reused} & {n for *_, n in taken}, "numbers are reused..."
    for command in late:
        assert b.accept(command) == Verdict.REFUSED, "...but never under the same session"
    assert b.grid == DARK


def test_a_delayed_open_from_a_previous_run_never_restores_its_session():
    b = board()
    old = SessionTracker(Nonces(101))
    own(old, b)  # session 1
    new = SessionTracker(Nonces(202, 203))
    mine = own(new, b)  # session 2
    assert b.accept(Open(BOOT, 101)) == Verdict.APPLIED  # the old run's late repeat
    assert b.session == 3 and b.session_nonce == 101
    assert b.accept(paint(1, 5, 5)) == Verdict.REFUSED, "session 1 stays gone"
    assert new.observe("rack2", report(b), 1.0) == "lost"
    assert b.accept(paint(mine, 1, 1)) == Verdict.REFUSED


def test_a_nonce_equal_to_the_current_sessions_owns_nothing_before_the_session_advances():
    """Amendment 1's counterexample: the board serves session 7, nonce 12345.
    Home Assistant restarts and happens to draw 12345. A locator expiring
    publishes a newer report showing e7.12345 before the open arrives: not
    owned. Only the session the open makes is."""
    b = board()
    for nonce in range(12339, 12346):
        b.accept(Open(BOOT, nonce))
    b.accept(locate(7, 1, 1, seconds=10))
    assert (b.session, b.session_nonce) == (7, 12345)
    tracker = SessionTracker(Nonces(12345))
    tracker.established("rack2", report(b), 0.0)
    assert tracker.opening("rack2") == (BOOT, 12345, 7)
    tracker.opens_due("rack2", 0.0)  # the open is sent but delayed
    b.tick(10)  # the hold runs out: a newer report, e7.12345
    assert report(b).session == 7 and report(b).session_nonce == 12345
    assert tracker.observe("rack2", report(b), 1.0) == "waiting"
    with pytest.raises(NotOwned):
        tracker.take("rack2", "p")
    b.accept(Open(BOOT, 12345))  # the open arrives
    assert tracker.observe("rack2", report(b), 2.0) == "owned"
    assert tracker.owned("rack2") == (BOOT, 8)


def test_a_stale_report_with_the_nonce_owns_nothing():
    b = board()
    tracker = SessionTracker(Nonces(55))
    tracker.established("rack2", report(b), 0.0)
    tracker.opens_due("rack2", 0.0)
    b.accept(Open(BOOT, 55))
    echo = report(b)
    b.accept(Probe(BOOT, 3))
    assert tracker.observe("rack2", report(b), 0.5) == "owned"
    other = SessionTracker(Nonces(55))
    other.established("rack2", replace(echo, counter=echo.counter - 1, session=0), 0.0)
    other.opens_due("rack2", 0.0)
    assert other.observe("rack2", replace(echo, counter=echo.counter - 1), 0.1) == "ignored"


def test_an_open_not_yet_sent_owns_nothing():
    b = board()
    tracker = SessionTracker(Nonces(55))
    tracker.established("rack2", report(b), 0.0)
    b.accept(Open(BOOT, 55))  # someone else, by chance with the same nonce
    assert tracker.observe("rack2", report(b), 0.0) == "waiting"


def test_a_duplicate_open_after_ownership_invalidates_the_session():
    """Our own repeat arrives after we owned the session: a new session. What
    was outstanding in the old one is dropped and the board is reconciled;
    it is not counted as contention."""
    b = board()
    tracker = SessionTracker(Nonces(77, 78))
    tracker.established("rack2", report(b), 0.0)
    tracker.opens_due("rack2", 0.0)
    tracker.opens_due("rack2", 5.0)  # repeated before the answer was seen
    b.accept(Open(BOOT, 77))
    assert tracker.observe("rack2", report(b), 6.0) == "owned"
    _, session, n = tracker.take("rack2", "p")
    outstanding = paint(session, n, 1)
    b.accept(Open(BOOT, 77))  # the repeat, late
    assert tracker.observe("rack2", report(b), 7.0) == "lost"
    assert b.accept(outstanding) == Verdict.REFUSED
    assert not tracker.contested("rack2", 7.0)
    assert tracker.opening("rack2") is not None, "a new open goes out"


def test_an_old_session_acknowledgement_never_releases_a_current_reservation():
    b = board()
    b.accept(Open(BOOT, 11))
    b.accept(paint(1, 1, 1, GRID, L50))
    old_ack = report(b)  # c1.1 in session 1
    b.accept(Open(BOOT, 12))
    expected = Expected(
        boot=BOOT, pseq=1, lseq=1, pictures=frozenset({old_ack.picture}), levels=L50,
        manual=False, legacy=0, session=2,
    )  # fmt: skip
    assert confirm(expected, old_ack) == Confirmation.STALE
    newer_other_session = replace(old_ack, session=3, counter=old_ack.counter + 5)
    assert confirm(expected, newer_other_session) == Confirmation.STALE
    b.accept(paint(2, 1, 1, GRID, L50))
    assert confirm(expected, report(b)) == Confirmation.CONFIRMED


def test_a_locator_survives_a_session_change_with_its_hold_and_breathing():
    b = board()
    b.accept(Open(BOOT, 11))
    b.accept(locate(1, 1, 1, seconds=120))
    lit = report(b).picture
    b.tick(30)
    b.accept(Open(BOOT, 12))
    assert report(b).picture == lit and b.hold_left == 90 and b.locate_started == 0
    b.tick(89)
    assert b.locator is not None
    b.tick(1)
    assert b.locator is None


def test_the_same_locator_number_in_another_session_is_unambiguous():
    b = board()
    b.accept(Open(BOOT, 11))
    b.accept(locate(1, 1, 1, seconds=0))
    first = (report(b).picture, b.locator_key())
    b.accept(Open(BOOT, 12))
    b.accept(locate(2, 1, 1, seconds=0))
    second = (report(b).picture, b.locator_key())
    assert first[0] != second[0] and first[1] != second[1]
    assert second[0] == fingerprint(GRID, ("C5", DEFAULT, 2, 1))
    reach = reachable_pictures((GRID, first[1]), [locate(2, 1, 1)], DEFAULT)
    assert (GRID, ("C5", DEFAULT, 2, 1)) in reach and (GRID, first[1]) in reach


def test_a_retry_never_crosses_a_session():
    lost = locate(1, 4, 4)
    assert retry_command(lost, 4, 4, remaining=60, session=2) is None
    assert retry_command(lost, 4, 4, remaining=60, session=1) == replace(lost, seconds=60)
    levels = SetLevels(BOOT, 4, L50, session=1)
    assert retry_command(levels, 4, 4, 0, session=2) is None


def test_numbers_restart_at_1_in_every_owned_session():
    b = board()
    tracker = SessionTracker(Nonces(1, 2))
    own(tracker, b)
    assert [tracker.take("rack2", "p")[2] for _ in range(3)] == [1, 2, 3]
    assert tracker.take("rack2", "l") == (BOOT, 1, 1)
    b.accept(Open(BOOT, 999))  # someone else
    assert tracker.observe("rack2", report(b), 1.0) == "lost"
    with pytest.raises(NotOwned):
        tracker.take("rack2", "p")
    ((boot, nonce),) = tracker.opens_due("rack2", 1.0)
    b.accept(Open(boot, nonce))
    assert tracker.observe("rack2", report(b), 2.0) == "owned"
    assert tracker.take("rack2", "p") == (BOOT, 3, 1)


def test_numbers_never_wrap_in_a_session():
    b = board()
    tracker = SessionTracker(Nonces(1))
    own(tracker, b)
    tracker._boards["rack2"].next_p = 2**31 - 1
    assert tracker.take("rack2", "p")[2] == 2**31 - 1
    with pytest.raises(SequenceExhausted):
        tracker.take("rack2", "p")
    assert tracker.take("rack2", "l")[2] == 1, "the other channel goes on"


def test_a_new_boot_needs_a_new_session():
    b = board()
    tracker = SessionTracker(Nonces(1, 2))
    own(tracker, b)
    b.reboot(OTHER_BOOT)
    tracker.established("rack2", report(b), 5.0)
    assert tracker.owned("rack2") is None
    with pytest.raises(NotOwned):
        tracker.take("rack2", "p")
    ((boot, _),) = tracker.opens_due("rack2", 5.0)
    assert boot == OTHER_BOOT


def test_opens_are_repeated_at_a_bounded_rate_with_fresh_nonces():
    b = board()
    tracker = SessionTracker()
    tracker.established("rack2", report(b), 0.0)
    sent, now = [], 0.0
    while now < 3600:
        sent += [(now, n) for _, n in tracker.opens_due("rack2", now)]
        now += 1
    nonces = [n for _, n in sent]
    assert len(sent) <= 3 * (3600 / OPEN_BACKOFF_MAX + 4)
    assert len(set(nonces)) == len(nonces) / 3, "three sends per nonce, then a fresh one"


# --- contention (amendment 3) -----------------------------------------------------------


def _steal(b: BoardModel, nonce: int) -> None:
    assert b.accept(Open(BOOT, nonce)) == Verdict.APPLIED


def test_repeated_sessions_opened_by_someone_else_make_the_board_contested():
    b = board()
    tracker = SessionTracker()
    own(tracker, b)
    now = 0.0
    for i in range(3):
        now += 60
        _steal(b, 900 + i)
        assert tracker.observe("rack2", report(b), now) == "lost"
        assert tracker.contested("rack2", now) == (i == 2)
        for _, nonce in tracker.opens_due("rack2", now + 1):
            b.accept(Open(BOOT, nonce))
        tracker.observe("rack2", report(b), now + 1)
    assert tracker.contested("rack2", now)


def test_one_late_open_from_a_restarted_run_is_not_contention():
    b = board()
    old = SessionTracker(Nonces(101))
    own(old, b)
    new = SessionTracker()
    own(new, b)
    _steal(b, 101)
    assert new.observe("rack2", report(b), 1.0) == "lost"
    assert not new.contested("rack2", 1.0)


def test_while_contested_reopening_backs_off_further_and_stays_bounded():
    b = board()
    tracker = SessionTracker()
    own(tracker, b)
    now = 0.0
    for i in range(3):  # three takeovers within a minute
        now += 10
        _steal(b, 900 + i)
        tracker.observe("rack2", report(b), now)
    assert tracker.contested("rack2", now)
    assert tracker.opens_due("rack2", now) == [], "a contested board is not retaken at once"
    sends = []
    end = now + 3600
    while now < end:
        sends += tracker.opens_due("rack2", now)
        now += 1
    assert 1 <= len(sends) <= 3 * (3600 / CONTEST_BACKOFF_MAX + 3)


def _taken_and_retaken(tracker, b, now):
    """Another controller takes the board at once; this run retakes it as
    soon as its open is due. Returns the delay before its open and the time."""
    _steal(b, 5000 + int(now))
    assert tracker.observe("rack2", report(b), now) == "lost"
    due = now
    while not tracker.opens_due("rack2", due):
        due += 1
    delay = due - now
    _, nonce = tracker.opening("rack2")[:2]
    b.accept(Open(BOOT, nonce))
    assert tracker.observe("rack2", report(b), due) == "owned"
    return delay, due


def test_the_contention_back_off_grows_across_successful_takeovers():
    """Review of aea3fa5: two responsive controllers taking a board from each
    other. The back-off belongs to the board, not to one opening attempt."""
    b = board()
    tracker = SessionTracker()
    own(tracker, b)
    now, delays = 0.0, []
    for _ in range(8):
        delay, now = _taken_and_retaken(tracker, b, now)
        delays.append(delay)
    assert delays == [0, 0, 60, 120, 240, 480, 900, 900]


def test_the_back_off_starts_again_only_after_ten_quiet_minutes_holding_the_board():
    b = board()
    tracker = SessionTracker()
    own(tracker, b)
    now = 0.0
    for _ in range(5):
        _, now = _taken_and_retaken(tracker, b, now)
    assert tracker.contested("rack2", now + 599)
    now += 600
    assert not tracker.contested("rack2", now)
    delays = []
    for _ in range(3):
        delay, now = _taken_and_retaken(tracker, b, now)
        delays.append(delay)
    assert delays == [0, 0, 60], "a fresh contest starts over"


def test_two_responsive_controllers_trade_a_board_a_few_times_an_hour_at_most():
    """Reliable, immediate delivery for one simulated hour: each controller
    opens as soon as it is due and sees every report."""
    b = board()
    a, c = SessionTracker(), SessionTracker()
    for t in (a, c):
        t.established("rack2", report(b), 0.0)
    # Every successful open counts, as it happens: sampling who owns the
    # board once a second would miss two takeovers within one second.
    opens, now, both_contested = 0, 0.0, False
    while now < 3600:
        for t in (a, c):
            for boot, nonce in t.opens_due("rack2", now):
                b.accept(Open(boot, nonce))
                for watcher in (a, c):
                    if watcher.observe("rack2", report(b), now) == "owned":
                        opens += 1
                assert not (a.owned("rack2") and c.owned("rack2"))
        both_contested |= a.contested("rack2", now) and c.contested("rack2", now)
        now += 1
    assert both_contested
    # The first acquisition and quick trades within the first seconds (until
    # three foreign sessions make the board contested), then takeovers after
    # the back-off, 60 s doubling to 15 minutes. Deterministic, so exact (an
    # independent timing simulation of the review counted 15 too).
    assert opens == 15, f"{opens} successful opens in an hour"
    # The waits reached the cap: a holder keeps the board 15 minutes, and its
    # own contest clears after 10 of them (the rule), the other's does not.
    assert 900 in (a._contest_delay.get("rack2"), c._contest_delay.get("rack2"))


def test_contention_clears_after_a_quiet_spell_holding_the_session():
    b = board()
    tracker = SessionTracker()
    own(tracker, b)
    now = 0.0
    for i in range(3):
        now += 10
        _steal(b, 900 + i)
        tracker.observe("rack2", report(b), now)
    while tracker.owned("rack2") is None:
        now += 1
        for _, nonce in tracker.opens_due("rack2", now):
            b.accept(Open(BOOT, nonce))
            tracker.observe("rack2", report(b), now)
    assert tracker.contested("rack2", now)
    assert not tracker.contested("rack2", now + 700)


def test_two_live_controllers_with_the_same_nonce_both_claim_the_session():
    """The limit of the design (review of aea3fa5, P3): two live controllers
    that draw the same nonce with the same baseline both own the session one
    of their opens made, and number the same identities. A second live
    controller is unsupported (single-controller assumption, 5.2); with
    independent random 31-bit nonces this needs a 1 in 2^31 draw at the same
    moment, and sessions are not claimed to exclude it."""
    b = board()
    a, c = SessionTracker(Nonces(4242)), SessionTracker(Nonces(4242))
    for t in (a, c):
        t.established("rack2", report(b), 0.0)
        t.opens_due("rack2", 0.0)
    b.accept(Open(BOOT, 4242))  # one of the two opens arrives
    assert a.observe("rack2", report(b), 1.0) == "owned"
    assert c.observe("rack2", report(b), 1.0) == "owned"
    assert a.take("rack2", "p") == c.take("rack2", "p") == (BOOT, 1, 1)


# --- randomized: restarts, late messages, collisions, two controllers -------------------


class Run:
    """One Home Assistant process: its trackers, and whether it is alive."""

    def __init__(self, rid, nonce=None):
        self.rid = rid
        self.reports = ReportTracker()
        self.sessions = SessionTracker(nonce)
        self.alive = True
        self.claimed: set[tuple[int, int]] = set()


class Network:
    """Commands and reports in flight: delayed, reordered, lost, duplicated.
    A stopped run's commands may still arrive (no assumption that they don't)."""

    def __init__(self, seed, controllers=1, collide=False, restarts=0.02, reboots=0.01):
        self.rng = random.Random(seed)
        self.now = 0.0
        self.board = board()
        self.runs: list[Run] = []
        self.collide = collide
        self.controllers = controllers
        self.restarts = restarts  # chance per step that a run stops and a new one starts
        self.reboots = reboots  # chance per step that the board restarts
        self.commands: list[tuple[int, object]] = []
        self.inbox: dict[int, list] = {}
        self.sent: dict[tuple, object] = {}  # (boot, session, channel, n) -> content
        self.opened_by: dict[tuple[int, int], int] = {}  # (boot, session) -> run id
        self.contested_seen = False
        self.stopped_refused = 0  # a stopped run's late commands the board refused
        self.verdicts: Counter = Counter()  # (command kind, verdict) delivered
        for _ in range(controllers):
            self.start_run()

    def start_run(self):
        previous = self.board.session_nonce
        nonce = None
        if self.collide and previous and self.rng.random() < 0.5:
            # Deliberately draw the nonce the board's current session carries.
            first = [previous]

            def nonce():
                return first.pop() if first else self.rng.randint(1, 2**31 - 1)

        run = Run(len(self.runs), nonce)
        self.runs.append(run)
        self.inbox[run.rid] = []

    def live(self):
        return [r for r in self.runs if r.alive]

    def publish(self):
        text = self.board.reports[-1]
        for run in self.live():
            if self.rng.random() < 0.9:
                self.inbox[run.rid].append(text)

    def deliver_command(self):
        if not self.commands:
            return
        index = self.rng.randrange(len(self.commands))
        rid, command = self.commands[index]
        if self.rng.random() < 0.8:
            self.commands.pop(index)  # else it stays: delivered twice
        before = (self.board.boot, self.board.session)
        try:
            verdict = self.board.accept(command)
        except BoardMustReboot:
            return
        if isinstance(command, Open):
            if verdict == Verdict.APPLIED:
                self.opened_by[(self.board.boot, self.board.session)] = (rid, command.nonce)
        elif not isinstance(command, Probe):
            key = (command.boot, command.session)
            kind = type(command).__name__
            if verdict == Verdict.REFUSED:
                # The harness only builds valid commands: a refusal must be
                # for the boot or session, never for the content.
                assert key != before, f"{command} refused in its own session"
                cause = "stopped" if not self.runs[rid].alive else "live"
                self.verdicts[(kind, f"refused-{cause}")] += 1
                self.stopped_refused += cause == "stopped"
            else:
                # Taken: only ever in the board's current session, one the
                # sender itself claimed.
                assert key == before
                assert key in self.runs[rid].claimed, f"run {rid} never owned {key}"
                self.verdicts[(kind, verdict.value)] += 1
        self.publish()

    def deliver_report(self, run: Run):
        box = self.inbox[run.rid]
        if not box:
            return
        text = box.pop(self.rng.randrange(len(box)))  # reordered
        r = parse_report(text)
        verdict = run.reports.observe("rack2", r, self.now)
        if verdict == "adopted":
            run.sessions.established("rack2", r, self.now)
        elif verdict in ("accepted", "confirmed"):
            result = run.sessions.observe("rack2", r, self.now)
            if result == "owned":
                owned = run.sessions.owned("rack2")
                # Amendment 1: only a session an open with this run's nonce
                # made, never one that existed before its open round. If a
                # stopped run's late open with the same nonce made it (a
                # deliberate collision), nobody else can hold it: that run
                # is gone and never learned the number.
                opener, nonce = self.opened_by[owned]
                assert nonce in run.sessions._ours["rack2"]
                assert opener == run.rid or not self.runs[opener].alive, (owned, opener)
                # Exclusive while the live runs' nonces differ, as random
                # 31-bit nonces do here; two live controllers drawing the
                # same one is unsupported (see the deterministic test).
                for other in self.runs:
                    assert other is run or owned not in other.claimed
                run.claimed.add(owned)

    def act(self, run: Run):
        for boot, nonce in run.reports.probes_due("rack2", self.now):
            self.commands.append((run.rid, Probe(boot, nonce)))
        for boot, nonce in run.sessions.opens_due("rack2", self.now):
            self.commands.append((run.rid, Open(boot, nonce)))
        if run.sessions.owned("rack2") and self.rng.random() < 0.5:
            rng = self.rng
            kind = rng.choice(["paint", "paint", "locate", "levels", "manual"])
            channels = {"paint": "pl", "locate": "pl", "levels": "l", "manual": "p"}[kind]
            numbers = {}
            for channel in channels:
                boot, session, numbers[channel] = run.sessions.take("rack2", channel)
            grid = rng.choice([GRID, DARK])
            levels = rng.choice([L50, L100])
            p, lv = numbers.get("p", 0), numbers.get("l", 0)
            if kind == "paint":
                command = Paint(boot, p, lv, grid, rng.random() < 0.7, levels, session=session)
            elif kind == "locate":
                bin_id = rng.choice(["A1", "C5", "g7"])
                seconds = rng.choice([0, 5, 120])
                command = Locate(
                    boot, p, lv, grid, bin_id, (0, 0, 0), seconds, levels, session=session
                )
            elif kind == "levels":
                command = SetLevels(boot, lv, levels, session=session)
            else:
                command = Manual(boot, p, rng.random() < 0.5, session=session)
            self.commands.append((run.rid, command))
            for channel, n in numbers.items():
                key = (boot, session, channel, n)
                assert key not in self.sent, f"{key} numbered twice"
                self.sent[key] = command
        self.contested_seen |= run.sessions.contested("rack2", self.now)

    def step(self):
        rng = self.rng
        self.now += rng.choice([0.2, 1.0, 3.0, 7.0])
        roll = rng.random()
        if roll < 0.35:
            self.deliver_command()
        elif roll < 0.4 and self.commands:
            self.commands.pop(rng.randrange(len(self.commands)))  # lost
        elif roll < 0.42:
            if rng.random() < self.restarts / 0.02:
                # Home Assistant restarts: the old run stops, its messages stay.
                victim = rng.choice(self.live())
                victim.alive = False
                self.start_run()
        elif roll < 0.43:
            if rng.random() < self.reboots / 0.01:
                self.board.reboot(rng.getrandbits(32) | 1)
                self.publish()
        elif roll < 0.45:
            self.board.tick(rng.choice([1, 30, 200]))
            if self.board.reports:
                self.publish()
        else:
            for run in self.live():
                self.deliver_report(run)
                self.act(run)


@pytest.mark.parametrize("seed", range(30))
def test_a_board_takes_commands_only_from_the_run_that_owns_its_session(seed):
    net = Network(seed)
    for _ in range(1500):
        net.step()
    assert any(r.claimed for r in net.runs), "some run owned a session"


@pytest.mark.parametrize("seed", range(20))
def test_deliberate_nonce_collisions_never_claim_another_runs_session(seed):
    net = Network(1000 + seed, collide=True)
    for _ in range(1500):
        net.step()


@pytest.mark.parametrize("seed", range(10))
def test_two_live_controllers_are_safe_and_detected(seed):
    net = Network(2000 + seed, controllers=2, restarts=0.0005, reboots=0.0005)
    for _ in range(3000):
        net.step()
    assert net.contested_seen, "two controllers taking one board must show"


def test_the_randomized_runs_reach_what_they_claim_to_test():
    """Every kind of command is applied, taken again (idempotent), overtaken
    (ignored) and refused for a gone session, from live and stopped runs."""
    claims, verdicts = 0, Counter()
    for seed in range(30):
        net = Network(seed)
        for _ in range(1500):
            net.step()
        claims += sum(len(r.claimed) for r in net.runs)
        verdicts += net.verdicts
    assert claims > 300
    for kind in ("Paint", "Locate", "SetLevels", "Manual"):
        for verdict in ("applied", "idempotent", "refused-live", "refused-stopped"):
            assert verdicts[(kind, verdict)] > 5, (kind, verdict, verdicts)
    for kind in ("Paint", "Locate", "SetLevels", "Manual"):
        assert verdicts[(kind, "ignored")] > 5, (kind, verdicts)
