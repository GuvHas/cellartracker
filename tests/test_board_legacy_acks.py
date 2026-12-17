"""Older firmware: the two seconds start when the blueprint says it sent.

Stage 4B (docs/board-protocol.md 8.6, Gustav 2026-12-17 17:51Z item 5): the
controller hands an older board's actions to the paint blueprint as one
numbered send. A send settles two seconds after the blueprint confirms it
made every call; a queued event, a missing automation or a failed call
confirms nothing, so what it may have left on the board stays reserved.
"""

from __future__ import annotations

import pytest

from cellar_tracker.board_power import ACK_RESEND, BoardPower, BoardSpec, Want
from cellar_tracker.board_protocol import Legacy, Levels
from cellar_tracker.racks import Rack

RACK2 = Rack("Rack 2", 7, 7)
SPEC = BoardSpec("rack:Rack 2", RACK2, 0, 7, 750.0, (150, 120, 0), legacy=True, din_column=7)
WHITE = (255, 255, 255)
DARK = "." * 49
ONE_ROW = "W" * 7 + "." * 42
ALL = "W" * 49
FULL = Levels(100, 100, WHITE)


def ctrl() -> BoardPower:
    return BoardPower([SPEC], 14.0)


def legacy(sent) -> list[Legacy]:
    return [a for _, a in sent if isinstance(a, Legacy)]


def settle_on(c: BoardPower, grid: str, t: float) -> float:
    """Ask for ``grid``, confirm every send at once, return the time it settled."""
    c.want("Rack 2", Want(grid, None, FULL))
    for _ in range(3):
        for action in legacy(c.step(t)):
            if action.op:
                c.dispatched(SPEC.key, action.op, t)
        t += 3.0
    c.step(t)
    return t


def test_every_send_carries_its_number():
    c = ctrl()
    c.want("Rack 2", Want(DARK, None, FULL))
    actions = legacy(c.step(0.0))
    assert actions and all(a.op > 0 for a in actions)
    assert len({a.op for a in actions}) == 1, "one send, one number"


def test_an_unconfirmed_send_never_settles():
    c = ctrl()
    t = settle_on(c, ONE_ROW, 0.0)
    low = c.range(SPEC.key).high
    c.want("Rack 2", Want(ALL, None, FULL))
    sent = legacy(c.step(t))
    assert [a.grid for a in sent] == [ALL]
    high = c.range(SPEC.key).high
    assert high > low
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    # Never confirmed: whatever came after, the brighter picture may be shown.
    for later in range(1, 9):
        c.step(t + later)
    assert c.range(SPEC.key).high == pytest.approx(high)


def test_the_two_seconds_run_from_the_confirmation_not_the_send():
    c = ctrl()
    t = settle_on(c, ALL, 0.0)
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    (action,) = legacy(c.step(t))
    high = c.range(SPEC.key).high
    c.step(t + 5.0)
    assert c.range(SPEC.key).high == pytest.approx(high), "sent, not confirmed"
    c.dispatched(SPEC.key, action.op, t + 5.0)
    c.step(t + 6.5)
    assert c.range(SPEC.key).high == pytest.approx(high), "1.5 s after the confirmation"
    c.step(t + 7.0)
    assert c.range(SPEC.key).high < high


def test_a_confirmation_for_an_unknown_number_changes_nothing():
    c = ctrl()
    t = settle_on(c, ALL, 0.0)
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    (action,) = legacy(c.step(t))
    high = c.range(SPEC.key).high
    c.dispatched(SPEC.key, action.op + 7, t)
    c.dispatched("rack:Nowhere", action.op, t)
    c.step(t + 5.0)
    assert c.range(SPEC.key).high == pytest.approx(high)


def test_an_unconfirmed_send_is_sent_again_with_a_growing_wait():
    c = ctrl()
    t = settle_on(c, ALL, 0.0)
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    first = legacy(c.step(t))
    assert first
    times = []
    for tick in range(1, 200):
        again = legacy(c.step(t + tick))
        if again:
            assert [a.grid for a in again] == [ONE_ROW], "the same picture again"
            assert again[0].op != first[0].op, "a new send, a new number"
            times.append(tick)
    gaps = [b - a for a, b in zip([0, *times], times, strict=False)]
    assert gaps[0] >= ACK_RESEND
    assert gaps == sorted(gaps), "never more often"
    assert max(gaps) <= 60


def test_a_confirmed_send_stops_the_resends():
    c = ctrl()
    t = settle_on(c, ALL, 0.0)
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    c.step(t)
    again = []
    for tick in range(1, 100):
        for action in legacy(c.step(t + tick)):
            again.append(action)
            c.dispatched(SPEC.key, action.op, t + tick)
    assert len(again) == 1


def test_awaiting_says_since_when_a_send_is_unconfirmed():
    c = ctrl()
    assert c.awaiting(SPEC.key) is None
    t = settle_on(c, ALL, 0.0)
    assert c.awaiting(SPEC.key) is None
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    (action,) = legacy(c.step(t))
    assert c.awaiting(SPEC.key) == t
    c.dispatched(SPEC.key, action.op, t + 1)
    assert c.awaiting(SPEC.key) is None


def test_manual_control_needs_no_confirmation_and_holds_everything():
    c = ctrl()
    t = settle_on(c, ALL, 0.0)
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    c.step(t)
    c.want("Rack 2", Want(ONE_ROW, None, FULL, manual=True))
    (manual,) = legacy(c.step(t + 1))
    assert manual.action == "set_manual_control" and manual.op > 0
    high = c.range(SPEC.key).high
    for later in range(2, 40):
        c.step(t + later)
    assert c.range(SPEC.key).high == pytest.approx(high)


def test_one_send_at_a_time_so_the_board_takes_them_in_order():
    """The blueprint runs in parallel: a second send could interleave with
    the first's calls. The next send waits for the confirmation."""
    c = ctrl()
    t = settle_on(c, ALL, 0.0)
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    (first,) = legacy(c.step(t))
    c.want("Rack 2", Want(DARK, None, FULL))
    assert legacy(c.step(t + 0.5)) == [], "waits for the first to be confirmed"
    c.dispatched(SPEC.key, first.op, t + 0.6)
    assert [a.grid for a in legacy(c.step(t + 1.0))] == [DARK]


def test_a_finished_locator_hold_is_no_longer_reserved():
    """The board ends a timed locator itself: once the hold has run out
    (counted from the confirmation, plus the two seconds it may take to
    land) the located bin is no longer reserved, with no new send."""
    from cellar_tracker.board_power import WantLocator

    c = ctrl()
    t = settle_on(c, DARK, 0.0)
    plain = c.range(SPEC.key).high
    c.want("Rack 2", Want(DARK, WantLocator("A1", WHITE, t + 10.0, 1), FULL))
    sent = legacy(c.step(t))
    assert [a.action for a in sent] == ["replace_rack_levels", "light_bin"]
    assert sent[1].seconds == 10
    c.dispatched(SPEC.key, sent[0].op, t + 1.0)
    c.step(t + 4.0)
    assert c.range(SPEC.key).high > plain
    c.step(t + 12.5)
    assert c.range(SPEC.key).high > plain, "1 + 2 + 10 s have not passed"
    assert legacy(c.step(t + 13.0)) == []
    assert c.range(SPEC.key).high == pytest.approx(plain)


def test_manual_control_keeps_a_located_bin_past_its_hold():
    """Manual control freezes what the board shows, a located bin included
    (it blanks the rest): the hold no longer ends it, until a picture sent
    after Manual has settled."""
    from cellar_tracker.board_power import WantLocator

    c = ctrl()
    t = settle_on(c, ONE_ROW, 0.0)
    row_low = c.range(SPEC.key).low
    located = Want(ONE_ROW, WantLocator("G7", WHITE, t + 3.0, 1), FULL)
    c.want("Rack 2", located)
    sent = legacy(c.step(t))
    c.dispatched(SPEC.key, sent[0].op, t)
    c.want("Rack 2", Want(ONE_ROW, located.locator, FULL, manual=True))
    c.step(t + 1.0)
    c.want("Rack 2", Want(ALL, None, FULL))
    (paint,) = legacy(c.step(t + 30.0))
    assert paint.grid == ALL
    c.step(t + 31.0)
    assert c.range(SPEC.key).low < row_low - 1e-9, "the frozen bin alone may be lit"


def test_manual_control_is_sent_once_while_a_send_waits():
    c = ctrl()
    t = settle_on(c, ALL, 0.0)
    c.want("Rack 2", Want(ONE_ROW, None, FULL))
    c.step(t)
    c.want("Rack 2", Want(ONE_ROW, None, FULL, manual=True))
    sent = [a for k in range(1, 200) for a in legacy(c.step(t + k * 0.5))]
    assert [a.action for a in sent] == ["set_manual_control"]


# --- a rack of older boards is several boards (Gustav, 19:39Z P1-1) -------------

RACK1 = Rack("Rack 1", 14, 13)
LEGACY_RACK1 = BoardSpec(
    "rack:rack 1", RACK1, 0, 14, 1300.0, (150, 120, 0), legacy=True, din_column=1
)
WHITE25 = Levels(25, 100, WHITE)
LOWER = "." * 91 + "W" * 91  # 1B's rows lit
UPPER = "W" * 91 + "." * 91  # 1A's rows lit


def standing_a(spec: BoardSpec) -> float:
    return spec.standing_ma / 1000


def confirm_all(c: BoardPower, sent, t: float) -> None:
    for key, action in sent:
        if isinstance(action, Legacy) and action.op:
            c.dispatched(key, action.op, t)


def test_moving_the_light_from_one_half_to_the_other_never_reserves_past_the_budget():
    """Both pictures cost 9.1 A; with 1A taking the new one before 1B drops
    the old one, the rack draws 16.9 A. Admission costs every row at its
    worst over both pictures - here that does not fit, so it goes through
    dark first."""
    c = BoardPower([LEGACY_RACK1], 14.0)
    c.want("Rack 1", Want(LOWER, None, WHITE25))
    t = 0.0
    for _ in range(4):
        confirm_all(c, c.step(t), t)
        t += 3.0
    assert standing_a(LEGACY_RACK1) + c.range(LEGACY_RACK1.key).high <= 14.0
    c.want("Rack 1", Want(UPPER, None, WHITE25))
    grids = []
    for _ in range(8):
        sent = c.step(t)
        grids += [a.grid for _, a in sent if isinstance(a, Legacy) and a.grid]
        reserved = standing_a(LEGACY_RACK1) + c.range(LEGACY_RACK1.key).high
        assert reserved <= 14.0 + 1e-9, (t, reserved)
        confirm_all(c, sent, t)
        t += 3.0
    assert grids == ["." * 182, UPPER], "through dark, then the new half"


def test_a_change_within_every_rows_least_is_admitted_whatever_the_budget():
    """Lights off, or a dimmer picture on the same rows: no row can draw more
    than it may draw now, whichever board takes it first."""
    c = BoardPower([LEGACY_RACK1], 14.0)
    c.want("Rack 1", Want(LOWER, None, WHITE25))
    t = 0.0
    for _ in range(4):
        confirm_all(c, c.step(t), t)
        t += 3.0
    c.budget_a = 0.5  # far over budget now
    c.want("Rack 1", Want(LOWER, None, Levels(10, 100, WHITE)))
    sent = c.step(t)
    assert [a.action for _, a in sent] == ["set_levels"]
    confirm_all(c, sent, t)
    c.want("Rack 1", Want("." * 182, None, WHITE25))
    assert [a.grid for _, a in c.step(t + 3.0)] == ["." * 182]
