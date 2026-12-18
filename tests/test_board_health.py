"""Stage 5: why a board is not confirmed, and since when it is failing.

docs/board-protocol.md 8.7, with Gustav's amendments of 2026-12-17 22:42Z:
``pending_reason`` comes from the controller's own decision - a board
waiting for power is not failing, however long - and ``failing_since``
counts from the original failure, which no retry restarts. Confirmation
timing is measured from a command's first actual call.
"""

from __future__ import annotations

import pytest
from test_board_link import SPEC_1A, SPEC_R2, model, own

from cellar_tracker.board_power import BoardPower, Want
from cellar_tracker.board_protocol import Levels, Open, Paint, Probe
from cellar_tracker.board_report import parse_report

AMBER = (255, 140, 40)
WHITE = (255, 255, 255)
LV = Levels(50, 100, AMBER)
ROW = "U" * 7 + "." * 42
ALL_WHITE = "W" * 49


class Bench:
    """One board, the controller, and what reaches the board."""

    def __init__(self, spec=SPEC_R2, budget=14.0, others=()):
        self.spec = spec
        self.ctrl = BoardPower([spec, *others], budget)
        self.board = model(spec)
        self.now = 0.0
        own(self.ctrl, spec.key, self.board)
        self.lose = False
        #: Nothing arrives, probes and opens included.
        self.deaf = False

    def ask(self, grid, levels=LV):
        self.ctrl.want(self.spec.rack.location, Want(grid, None, levels))

    def step(self, seconds=1.0):
        self.now += seconds
        for key, command in self.ctrl.step(self.now):
            if key != self.spec.key:
                continue
            self.ctrl.called(key, command, self.now)
            if self.deaf:
                continue
            if not self.lose or isinstance(command, (Probe, Open)):
                self.board.accept(command)
        self.ctrl.report(self.spec.key, parse_report(self.board.reports[-1]), self.now)

    def health(self):
        return self.ctrl.health(self.spec.key, self.now)


def test_a_confirmed_board_has_no_reason_and_its_timing():
    b = Bench()
    b.ask(ROW)
    for _ in range(3):
        b.step()
    h = b.health()
    assert h["delivery"] == "confirmed"
    assert h["pending_reason"] is None
    assert h["failing_since"] is None
    assert h["last_confirmed_at"] is not None and h["last_confirmed_at"] <= b.now
    assert h["last_confirmation_ms"] is not None and h["last_confirmation_ms"] < 5000
    assert h["slow_confirmations"] == 0
    assert h["sent"] >= 1
    assert h["behind"] is False


def test_nothing_asked_is_awaiting_a_request():
    b = Bench()
    b.step()
    assert b.health()["pending_reason"] == "awaiting_request"
    assert b.health()["failing_since"] is None


def test_a_board_waiting_for_power_is_not_failing_however_long():
    """1A offline holding a bright picture; rack 2 asks for more than is
    left. Everything sent was confirmed: rack 2 waits for power."""
    b = Bench(budget=4.0, others=(SPEC_1A,))
    b.ctrl.online(SPEC_1A.key, False, 0.0)  # unknown: held at its maximum
    b.ask(ALL_WHITE, Levels(100, 100, WHITE))
    for _ in range(600):
        b.step()
    h = b.health()
    assert h["delivery"] == "pending"
    assert h["pending_reason"] == "power_budget"
    assert h["failing_since"] is None
    assert b.ctrl.outstanding(SPEC_R2.key) == []


def test_lost_commands_fail_from_the_original_call_and_retries_do_not_restart_it():
    b = Bench()
    b.lose = True
    b.ask(ROW)
    b.step()
    first = b.now
    for _ in range(4):
        b.step()
    assert b.health()["pending_reason"] == "awaiting_report"
    assert b.health()["failing_since"] is None, "not yet past the 5 s retry"
    for _ in range(70):
        b.step()
    h = b.health()
    assert h["failing_since"] == pytest.approx(first)
    assert h["retried"] >= 1
    assert h["last_failure_reason"] == "missed_report"
    b.lose = False
    for _ in range(5):
        b.step()
    h = b.health()
    assert h["delivery"] == "confirmed"
    assert h["failing_since"] is None
    assert h["slow_confirmations"] >= 1
    assert h["slowest_confirmation_ms"] >= 60_000, "from the first call, not the retry"


def test_a_failed_call_is_a_dispatch_failure_from_that_call():
    b = Bench()
    b.ask(ROW)
    b.now += 1.0
    sent = [(k, c) for k, c in b.ctrl.step(b.now) if k == SPEC_R2.key]
    assert sent
    for key, command in sent:
        b.ctrl.call_failed(key, command, b.now, "call_failed")
    failed_at = b.now
    h = b.health()
    assert h["pending_reason"] == "dispatch_failed"
    assert h["last_failure_reason"] == "call_failed"
    assert h["last_failure_at"] == pytest.approx(failed_at)
    assert h["failing_since"] == pytest.approx(failed_at)
    assert h["failed"] == len(sent)
    for _ in range(20):
        b.step()  # retried, delivered
    h = b.health()
    assert h["delivery"] == "confirmed"
    assert h["failing_since"] is None
    assert h["last_failure_reason"] == "call_failed", "kept for diagnostics"


def test_a_board_whose_session_never_opens_fails_from_when_it_was_first_unowned():
    ctrl = BoardPower([SPEC_R2], 14.0)
    board = model(SPEC_R2)
    ctrl.report(SPEC_R2.key, parse_report(board.reports[-1]), 0.0)
    for t in range(1, 40):
        ctrl.step(float(t))  # probes and opens never answered
    h = ctrl.health(SPEC_R2.key, 39.0)
    assert h["delivery"] == "unknown"
    assert h["pending_reason"] == "awaiting_session"
    assert h["failing_since"] is not None and h["failing_since"] <= 1.0


def test_a_distrusted_board_is_topology_incomplete():
    b = Bench()
    b.ctrl.trusted(SPEC_R2.key, False)
    b.step()
    assert b.health()["pending_reason"] == "topology_incomplete"
    assert b.health()["failing_since"] is None


def test_an_offline_board_has_no_reason():
    b = Bench()
    b.ctrl.online(SPEC_R2.key, False, b.now)
    assert b.health()["delivery"] == "offline"
    assert b.health()["pending_reason"] is None
    assert b.health()["failing_since"] is None


def test_health_reports_reservation_boot_session_and_report_time():
    b = Bench()
    b.ask(ROW)
    for _ in range(3):
        b.step()
    h = b.health()
    assert h["reserved_a"] == pytest.approx(
        SPEC_R2.standing_ma / 1000 + b.ctrl.range(SPEC_R2.key).high
    )
    assert h["boot"] == b.board.boot
    assert h["session"] > 0
    assert h["last_report_at"] is not None and h["last_report_at"] <= b.now
    assert h["confirmed_levels"] == [LV.level, LV.locate, *LV.ambient]


def test_an_older_rack_reports_its_sends_and_confirmations():
    from cellar_tracker.board_power import BoardSpec
    from cellar_tracker.racks import Rack

    spec = BoardSpec("rack:rack 2", Rack("Rack 2", 7, 7), 0, 7, 750.0, legacy=True, din_column=7)
    c = BoardPower([spec], 14.0)
    c.want("Rack 2", Want(ROW, None, LV))
    (action,) = [a for _, a in c.step(1.0)]
    h = c.health(spec.key, 1.0)
    assert h["delivery"] == "unconfirmed"
    assert h["pending_reason"] == "awaiting_confirmation"
    assert h["awaiting_since"] == 1.0
    assert h["last_send"] == action.op and h["last_confirmed"] is None
    assert h["next_resend_at"] == pytest.approx(11.0)
    c.dispatched(spec.key, action.op, 2.0)
    h = c.health(spec.key, 2.0)
    assert h["last_confirmed"] == action.op and h["last_confirmed_at"] == 2.0
    assert h["awaiting_since"] is None and h["next_resend_at"] is None
    assert h["pending_reason"] is None
    c.want("Rack 2", Want(ROW, None, LV, manual=True))
    (manual,) = [a for _, a in c.step(3.0)]
    assert c.health(spec.key, 3.0)["manual_delivery"] == "waiting"
    c.dispatched(spec.key, manual.op, 4.0)
    assert c.health(spec.key, 4.0)["manual_delivery"] == "confirmed"


# --- Gustav's review of 09d111f, P2-1: an unresolved boot challenge fails


def rebooted(b):
    """Rack 2 confirmed its picture, then rebooted: its report shows a new
    boot, and nothing it is sent arrives (probes included)."""
    b.ask(ROW)
    for _ in range(3):
        b.step()
    assert b.health()["delivery"] == "confirmed"
    b.board = model(b.spec, b.board.boot + 0x101)
    b.deaf = True


def test_a_rebooted_board_whose_probes_go_unanswered_fails_from_the_reboot():
    b = Bench()
    rebooted(b)
    b.step()
    reboot_seen = b.now
    for _ in range(90):
        b.step()
    h = b.health()
    assert h["delivery"] == "unknown"
    assert h["pending_reason"] == "awaiting_session"
    assert h["reserved_a"] > 5.0, "the reservation stays conservative"
    assert h["failing_since"] == pytest.approx(reboot_seen)
    b.deaf = False
    for _ in range(120):  # the next probe, after its backoff
        b.step()
    assert b.ctrl.session_owned(b.spec.key)
    assert b.health()["failing_since"] is None, "established again"


def test_a_delayed_report_of_an_obsolete_boot_is_no_failure():
    b = Bench()
    old = b.board.reports[-1]
    b.board = model(b.spec, b.board.boot + 0x101)
    own(b.ctrl, b.spec.key, b.board, b.now)  # the board rebooted and was owned again
    b.ask(ROW)
    for _ in range(3):
        b.step()
    b.ctrl.report(b.spec.key, parse_report(old), b.now)  # late, from the old boot
    for _ in range(90):
        b.step()
    h = b.health()
    assert h["delivery"] == "confirmed"
    assert h["failing_since"] is None


def test_a_rebooted_board_that_goes_offline_is_not_failing():
    b = Bench()
    rebooted(b)
    for _ in range(10):
        b.step()
    b.ctrl.online(b.spec.key, False, b.now)
    assert b.health()["failing_since"] is None


# --- review of 09d111f, P2-2: settlement is not delivery


def test_a_command_dropped_before_dispatch_is_never_a_slow_confirmation():
    """Gustav's repro: A queued at 2 s, B supersedes it at 3 s, A dropped at
    9 s never sent, B sent at 9 s and confirmed at once. B's report settles
    A's reservation, but A was never delivered: no latency for it."""
    b = Bench()
    key = b.spec.key
    b.now = 2.0
    b.ask(ROW)
    a = [c for k, c in b.ctrl.step(b.now) if k == key]
    b.now = 3.0
    b.ask("W" * 7 + "." * 42)
    later = [c for k, c in b.ctrl.step(b.now) if k == key]
    assert a and later
    b.now = 9.0
    for command in a:
        b.ctrl.call_failed(key, command, b.now, "superseded")
    for command in later:
        b.ctrl.called(key, command, b.now)
        b.board.accept(command)
    b.ctrl.report(key, parse_report(b.board.reports[-1]), b.now)
    h = b.health()
    assert h["delivery"] == "confirmed"
    assert h["dropped"] == len(a)
    assert h["slow_confirmations"] == 0
    assert h["slowest_confirmation_ms"] == 0
    assert h["last_confirmation_ms"] == 0
    assert h["last_failure_reason"] is None, "superseded work is no failure"


def test_queued_commands_are_told_apart_from_those_awaiting_a_report():
    b = Bench()
    key = b.spec.key
    b.ask(ROW)
    b.now += 1.0
    sent = [c for k, c in b.ctrl.step(b.now) if k == key]
    h = b.health()
    assert h["queued"] == len(sent) and h["unanswered"] == 0
    assert h["pending_reason"] == "awaiting_dispatch"
    for command in sent:
        b.ctrl.called(key, command, b.now)
    h = b.health()
    assert h["queued"] == 0 and h["unanswered"] == len(sent)
    assert h["pending_reason"] == "awaiting_report"


def test_a_retry_keeps_the_original_dispatch_time():
    b = Bench()
    b.lose = True
    b.ask(ROW)
    b.step()
    first = b.now
    for _ in range(7):  # past the same-number retry
        b.step()
    assert b.health()["retried"] >= 1
    b.lose = False
    for _ in range(60):
        b.step()
        if b.health()["delivery"] == "confirmed":
            break
    h = b.health()
    assert h["delivery"] == "confirmed"
    assert h["slowest_confirmation_ms"] >= round((b.now - first) * 1000), "from the first call"


# --- re-review of 58e9c4d: queue membership and failure timing apart from
# --- the reservations


def same(x, y):
    return type(x) is type(y) and (getattr(x, "pseq", None), getattr(x, "lseq", None)) == (
        getattr(y, "pseq", None),
        getattr(y, "lseq", None),
    )


def gustavs_repro(confirm_at):
    """A queued at 2 s, B supersedes it at 3 s, neither dispatched by 8 s,
    A dropped and B called at 9 s; the board takes everything from then on,
    but its report reaches Home Assistant only at ``confirm_at``. The
    dispatcher's outcome is told for every copy it was handed."""
    b = Bench()
    key = b.spec.key
    seen = {}
    b.now = 2.0
    b.ask(ROW)
    a = [c for k, c in b.ctrl.step(b.now) if k == key]
    b.now = 3.0
    b.ask("W" * 7 + "." * 42)
    held = [c for k, c in b.ctrl.step(b.now) if k == key]
    for t in range(4, 9):
        b.now = float(t)
        held += [c for k, c in b.ctrl.step(b.now) if k == key]  # still held
    seen[8] = b.health()
    b.now = 9.0
    for command in [*a, *held]:
        if any(same(command, x) for x in a):
            b.ctrl.call_failed(key, command, b.now, "superseded")
        else:
            b.ctrl.called(key, command, b.now)
            b.board.accept(command)
    seen[9] = b.health()
    while b.now < confirm_at:
        b.now += 1.0
        for k, command in b.ctrl.step(b.now):
            if k == key:
                b.ctrl.called(key, command, b.now)
                b.board.accept(command)
        seen[int(b.now)] = b.health()
    b.ctrl.report(key, parse_report(b.board.reports[-1]), b.now)
    seen["confirmed"] = b.health()
    return seen


def test_queued_commands_are_no_failure_and_the_timer_starts_at_the_first_call():
    seen = gustavs_repro(confirm_at=75.0)
    assert seen[8]["failing_since"] is None, "nothing reached the board yet"
    assert seen[8]["queued"] >= 1 and seen[8]["unanswered"] == 0
    assert seen[8]["pending_reason"] == "awaiting_dispatch"
    assert seen[9]["queued"] == 0, "A left the queue, B was called"
    assert seen[9]["unanswered"] >= 1
    assert seen[62]["failing_since"] == 9.0, "from B's first call: Repairs at 69 s"
    assert seen[69]["failing_since"] == 9.0
    assert seen["confirmed"]["failing_since"] is None
    assert seen["confirmed"]["slowest_confirmation_ms"] == 66_000


def test_a_queue_that_stalls_is_observable_apart_from_failures():
    seen = gustavs_repro(confirm_at=10.0)
    assert seen[8]["queued_since"] == 2.0, "the oldest command still queued"
    assert seen[9]["queued_since"] is None


# --- re-review of c9600dc: a resolved dispatch failure stays resolved


def test_a_failed_retry_resolved_by_a_late_confirmation_is_not_inherited():
    """1 s A called and taken, its report delayed; 6 s the retry fails (no
    ESPHome action); 7 s A's report arrives: confirmed; 90 s B is queued."""
    b = Bench()
    key = b.spec.key
    b.now = 1.0
    b.ask(ROW)
    for command in [c for k, c in b.ctrl.step(b.now) if k == key]:
        b.ctrl.called(key, command, b.now)
        b.board.accept(command)
    held = b.board.reports[-1]
    for t in range(2, 7):
        b.now = float(t)
        for command in [c for k, c in b.ctrl.step(b.now) if k == key]:
            b.ctrl.call_failed(key, command, b.now, "no_action")
    assert b.health()["failed"] >= 1
    assert b.health()["pending_reason"] == "dispatch_failed"
    b.now = 7.0
    b.ctrl.report(key, parse_report(held), b.now)
    h = b.health()
    assert h["delivery"] == "confirmed"
    assert h["pending_reason"] is None and h["failing_since"] is None
    b.now = 90.0
    b.ask("W" * 7 + "." * 42)
    queued = [c for k, c in b.ctrl.step(b.now) if k == key]
    assert queued
    h = b.health()
    assert h["queued"] == len(queued) and h["unanswered"] == 0
    assert h["pending_reason"] == "awaiting_dispatch"
    assert h["failing_since"] is None, "nothing inherited from 6 s"
    assert h["failed"] >= 1, "history kept"
    assert h["last_failure_at"] is not None and h["last_failure_reason"] is not None


# --- re-review of c9600dc: each queued copy leaves the queue exactly once


def test_a_timeout_after_the_call_never_takes_a_waiting_retry_off_the_queue():
    """1 s paint called and stalls; 3 s brightness queued; 6 s the paint's
    retry queued; 11 s the paint times out and the brightness call starts.
    The retry still waits: one queued, since 6 s."""
    b = Bench()
    key = b.spec.key
    b.now = 1.0
    b.ask(ROW)
    first = [c for k, c in b.ctrl.step(b.now) if k == key]
    (paint,) = [c for c in first if isinstance(c, Paint)]
    b.ctrl.called(key, paint, b.now)
    queue = [(c, b.now) for c in first if c is not paint]
    b.now = 3.0
    b.ask(ROW, Levels(20, 100, AMBER))
    queue += [(c, b.now) for k, c in b.ctrl.step(b.now) if k == key]
    for t in (4.0, 5.0, 6.0):
        b.now = t
        queue += [(c, b.now) for k, c in b.ctrl.step(b.now) if k == key]
    retries = [(c, t) for c, t in queue if isinstance(c, Paint)]
    assert retries and retries[0][1] == 6.0, queue
    b.now = 11.0
    b.ctrl.call_failed(key, paint, b.now, "timed_out")
    for command, _ in [q for q in queue if not isinstance(q[0], Paint)]:
        b.ctrl.called(key, command, b.now)
    h = b.health()
    assert h["queued"] == len(retries)
    assert h["queued_since"] == 6.0


def test_the_oldest_remaining_copy_sets_queued_since():
    b = Bench()
    key = b.spec.key
    b.now = 1.0
    b.ask(ROW)
    first = [c for k, c in b.ctrl.step(b.now) if k == key]
    for t in range(2, 7):
        b.now = float(t)
        retries = [c for k, c in b.ctrl.step(b.now) if k == key]
        if retries:
            break
    assert retries
    assert b.health()["queued_since"] == 1.0
    for command in first:
        b.ctrl.call_failed(key, command, b.now, "superseded")  # the originals leave
    assert b.health()["queued_since"] == b.now, "the retry's own enqueue time"


# --- review of 9f46d6c, P3: a retry sent as another command keeps its
# --- original through its call


@pytest.mark.parametrize("reason", ["call_failed", "timed_out"])
def test_a_levels_only_retry_that_fails_after_its_call_is_a_dispatch_failure(reason):
    """1 s the paint finds no action; 2 s Manual control is sent and
    confirmed; 6 s the paint is retried as levels only (Manual superseded
    its picture) and the call starts; 6.1 s that call fails."""
    from cellar_tracker.board_protocol import Manual, SetLevels

    b = Bench()
    key = b.spec.key
    b.now = 1.0
    b.ask(ROW)
    for command in [c for k, c in b.ctrl.step(b.now) if k == key]:
        b.ctrl.call_failed(key, command, b.now, "no_action")
    b.now = 2.0
    b.ctrl.want(b.spec.rack.location, Want(ROW, None, LV, True))
    for command in [c for k, c in b.ctrl.step(b.now) if k == key]:
        assert isinstance(command, Manual)
        b.ctrl.called(key, command, b.now)
        b.board.accept(command)
    b.ctrl.report(key, parse_report(b.board.reports[-1]), b.now)
    retried = []
    for t in (3.0, 4.0, 5.0, 6.0):
        b.now = t
        retried += [c for k, c in b.ctrl.step(b.now) if k == key]
    levels = [c for c in retried if isinstance(c, SetLevels)]
    assert levels, retried
    for command in levels:
        b.ctrl.called(key, command, b.now)
    b.now = 6.1
    for command in levels:
        b.ctrl.call_failed(key, command, b.now, reason)
    b.now = 6.2
    h = b.health()
    assert h["queued"] == 0
    assert h["last_failure_reason"] == reason
    assert h["pending_reason"] == "dispatch_failed"
    assert h["failing_since"] is not None and h["failing_since"] <= 6.1
