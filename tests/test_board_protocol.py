"""The sequenced board protocol (0.0.48), pinned before any firmware.

docs/board-protocol.md is the specification. These tests hold the reference
model in cellar_tracker.board_protocol to it:

1. the picture (pseq) and levels (lseq) channels are accepted independently,
   and the power controller can reserve every state a board can reach;
2. every sequenced command names the board boot it is meant for, sequence
   numbers survive a Home Assistant restart above anything outstanding, stale
   reports are ignored and nothing wraps;
3. a retry reuses its sequence number and changes nothing on a board that
   already took it: no hold restart, no breathing reset, never new content;
4. the unsequenced (legacy) actions still work, but a board that takes one can
   never look confirmed.

tests/board_protocol_vectors.txt holds command scenarios with the exact report
after each step. The model must reproduce them here; the boards' C++ must
reproduce the same file (tests/cpp, from phase 2).
"""

from __future__ import annotations

import itertools
from dataclasses import replace
from pathlib import Path

import pytest

from cellar_tracker.board_protocol import (
    MAX_COUNT,
    MAX_SEQ,
    BoardModel,
    BoardMustReboot,
    Confirmation,
    Expected,
    Legacy,
    Levels,
    Locate,
    Manual,
    Paint,
    ReportTracker,
    SequenceAllocator,
    SequenceExhausted,
    SetLevels,
    Verdict,
    confirm,
    reachable_levels,
    reachable_pictures,
    run_scenarios,
)
from cellar_tracker.board_report import fingerprint, parse_report

BOOT = 0x8FA21C04
OTHER_BOOT = 0x0BADF00D
AMBIENT = (255, 140, 40)
LOCATE_DEFAULT = (150, 120, 0)
GRID = "RUUPANW" * 7
DARK = "." * 49
L25 = Levels(25, 100, AMBIENT)
L100 = Levels(100, 100, AMBIENT)
L50 = Levels(50, 70, AMBIENT)

VECTORS = Path(__file__).with_name("board_protocol_vectors.txt")


def rack2(boot: int = BOOT) -> BoardModel:
    return BoardModel(
        location="Rack 2",
        first_row=0,
        row_count=7,
        rack_rows=7,
        cols=7,
        boot=boot,
        ambient=AMBIENT,
        locate_default=LOCATE_DEFAULT,
    )


def paint(pseq, lseq, grid=GRID, levels=L50, replace_=True, boot=BOOT):
    return Paint(boot=boot, pseq=pseq, lseq=lseq, grid=grid, replace=replace_, levels=levels)


def locate(pseq, lseq, bin_id="C5", seconds=120, grid=GRID, levels=L50, boot=BOOT):
    return Locate(
        boot=boot,
        pseq=pseq,
        lseq=lseq,
        grid=grid,
        bin=bin_id,
        colour=(0, 0, 0),
        seconds=seconds,
        levels=levels,
    )


# --- 0. The board model's own report -------------------------------------


def test_a_board_reports_the_boot_picture_once_at_boot():
    board = rack2()
    assert board.reports == [
        "v1|Rack 2|0.7.7.7|b8fa21c04|s0|c0.0|p"
        f"{fingerprint('-', None):08x}|l100.100.255.140.40|m0|x0.0"
    ]


def test_the_report_carries_what_the_board_holds():
    board = rack2()
    board.accept(locate(3, 2, levels=L25))
    report = parse_report(board.reports[-1])
    assert (report.pseq, report.lseq, report.counter) == (3, 2, 1)
    assert report.picture == fingerprint(GRID, ("C5", LOCATE_DEFAULT, 3))
    assert (report.level, report.locate, report.ambient) == (25, 100, AMBIENT)


# --- 1. Independent sequence acceptance ----------------------------------

ACCEPTANCE = [
    # board at c5.5 holding GRID/L50; the command carries (pseq, lseq) and DARK/L100
    pytest.param(6, 6, DARK, L100, Verdict.APPLIED, id="newer picture, newer levels: both at once"),
    pytest.param(6, 4, DARK, L50, Verdict.APPLIED, id="newer picture, older levels"),
    pytest.param(6, 5, DARK, L50, Verdict.APPLIED, id="newer picture, equal levels"),
    pytest.param(4, 6, GRID, L100, Verdict.APPLIED, id="older picture, newer levels: levels only"),
    pytest.param(5, 6, GRID, L100, Verdict.APPLIED, id="equal picture, newer levels: levels only"),
    pytest.param(4, 4, GRID, L50, Verdict.IGNORED, id="older, older: ignored"),
    pytest.param(5, 4, GRID, L50, Verdict.IGNORED, id="equal, older: ignored"),
    pytest.param(4, 5, GRID, L50, Verdict.IGNORED, id="older, equal: ignored"),
    pytest.param(5, 5, GRID, L50, Verdict.IDEMPOTENT, id="equal, equal: idempotent ack"),
]


@pytest.mark.parametrize(("pseq", "lseq", "grid", "levels", "verdict"), ACCEPTANCE)
def test_each_channel_is_accepted_on_its_own(pseq, lseq, grid, levels, verdict):
    board = rack2()
    board.accept(paint(5, 5, GRID, L50))
    before = len(board.reports)
    assert board.accept(paint(pseq, lseq, DARK, L100)) == verdict
    assert board.grid == grid
    assert board.levels == levels
    assert board.pseq == max(5, pseq)
    assert board.lseq == max(5, lseq)
    # every command for this boot is answered with a report, applied or not
    assert len(board.reports) == before + 1


def test_levels_alone_never_touch_the_picture_or_its_locator():
    board = rack2()
    board.accept(locate(5, 5, seconds=120))
    board.tick(30)
    assert board.accept(SetLevels(boot=BOOT, lseq=6, levels=L25)) == Verdict.APPLIED
    assert board.locator is not None and board.locator.pseq == 5
    assert board.hold_left == 90
    assert board.accept(SetLevels(boot=BOOT, lseq=6, levels=L100)) == Verdict.IDEMPOTENT
    assert board.levels == L25


def test_a_late_brightness_never_throws_away_a_newer_picture():
    """25 % -> 100 % -> 25 %, run in any order: the board ends at the newest."""
    commands = [
        SetLevels(boot=BOOT, lseq=8, levels=L25),
        SetLevels(boot=BOOT, lseq=9, levels=L100),
        SetLevels(boot=BOOT, lseq=10, levels=L25),
        paint(7, 10, DARK, L25),
    ]
    for order in itertools.permutations(commands):
        board = rack2()
        for command in order:
            board.accept(command)
        assert (board.grid, board.levels, board.pseq, board.lseq) == (DARK, L25, 7, 10)


def test_under_manual_control_pictures_and_levels_are_kept_not_shown():
    board = rack2()
    board.accept(paint(1, 1))
    board.accept(Manual(boot=BOOT, pseq=2, manual=True))
    board.accept(paint(3, 2, DARK, L25, replace_=False))
    assert board.manual and not board.drawing
    assert (board.grid, board.levels) == (DARK, L25)
    board.accept(Manual(boot=BOOT, pseq=4, manual=False))
    assert board.drawing and (board.grid, board.levels) == (DARK, L25)


def test_a_picture_asked_for_on_purpose_ends_manual_and_the_locator():
    board = rack2()
    board.accept(locate(1, 1))
    board.accept(Manual(boot=BOOT, pseq=2, manual=True))
    board.accept(paint(3, 1, DARK, replace_=True))
    assert not board.manual and board.locator is None and board.hold_left is None


def test_a_background_picture_keeps_the_locator_under_it():
    board = rack2()
    board.accept(locate(1, 1, seconds=60))
    board.accept(paint(2, 1, DARK, replace_=False))
    assert board.locator is not None and board.locator.pseq == 1
    report = parse_report(board.reports[-1])
    assert report.picture == fingerprint(DARK, ("C5", LOCATE_DEFAULT, 1))


def test_a_locator_that_runs_out_changes_the_fingerprint_once():
    board = rack2()
    board.accept(locate(1, 1, seconds=10))
    count = len(board.reports)
    board.tick(9)
    assert len(board.reports) == count
    board.tick(1)
    assert board.locator is None and len(board.reports) == count + 1
    assert parse_report(board.reports[-1]).picture == fingerprint(GRID, None)
    board.tick(100)
    assert len(board.reports) == count + 1


def test_a_hold_longer_than_an_hour_is_clamped_like_the_boards():
    board = rack2()
    board.accept(locate(1, 1, seconds=7200))
    assert board.hold_left == 3600


def test_a_locator_with_no_hold_stays():
    board = rack2()
    board.accept(locate(1, 1, seconds=0))
    board.tick(10_000)
    assert board.locator is not None and board.hold_left is None


@pytest.mark.parametrize(
    "command",
    [
        paint(1, 1, grid="X" * 49),
        paint(1, 1, grid=GRID[:-1]),
        paint(1, 1, levels=Levels(0, 100, AMBIENT)),
        paint(1, 1, levels=Levels(50, 50, (0, 0, 0))),
        locate(1, 1, bin_id="H1"),
        locate(1, 1, bin_id="C8"),
        locate(1, 1, seconds=-1),
        paint(0, 1),
        paint(1, 0),
        paint(MAX_SEQ + 1, 1),
        SetLevels(boot=BOOT, lseq=0, levels=L50),
        Manual(boot=BOOT, pseq=0, manual=True),
    ],
)
def test_a_bad_command_is_refused_whole_and_uses_no_sequence_number(command):
    board = rack2()
    board.accept(paint(1, 1))
    held = (board.grid, board.levels, board.pseq, board.lseq, board.locator)
    assert board.accept(command) == Verdict.REFUSED
    assert (board.grid, board.levels, board.pseq, board.lseq, board.locator) == held
    assert parse_report(board.reports[-1]).refused == 1


def _apply(board: BoardModel, commands) -> set:
    seen = set()
    for command in commands:
        board.accept(command)
        seen.add(board.state_key())
        if board.hold_left:
            board.tick(board.hold_left)
            seen.add(board.state_key())
    return seen


def _reachable_by_brute_force(start: BoardModel, outstanding) -> set:
    """Every state a board can show while any subset of the outstanding
    commands arrives in any order, a locator running out at any point."""
    seen = {start.state_key()}
    for size in range(1, len(outstanding) + 1):
        for subset in itertools.permutations(outstanding, size):
            board = start.copy()
            seen |= _apply(board, subset)
    if start.hold_left:
        board = start.copy()
        board.tick(start.hold_left)
        seen.add(board.state_key())
    return seen


OUTSTANDING_SETS = [
    [paint(2, 2, DARK, L100), SetLevels(boot=BOOT, lseq=3, levels=L25)],
    [SetLevels(boot=BOOT, lseq=2, levels=L100), paint(2, 2, DARK, L100), paint(3, 2, GRID, L100)],
    [locate(2, 2, seconds=5, levels=L100), paint(3, 1, DARK, replace_=False)],
    [paint(2, 1, DARK, replace_=False), SetLevels(boot=BOOT, lseq=2, levels=L100)],
    [
        locate(2, 3, "A1", 5, DARK, L25),
        SetLevels(boot=BOOT, lseq=2, levels=L100),
        paint(3, 3, GRID, L25),
    ],
]


@pytest.mark.parametrize("outstanding", OUTSTANDING_SETS)
@pytest.mark.parametrize("start_with_locator", [False, True])
def test_the_reservation_covers_every_state_a_board_can_reach(outstanding, start_with_locator):
    """The power controller reserves pictures x levels: the observed state's
    and every outstanding command's, a kept locator under any picture. Brute
    force over every subset and order must find nothing outside it - so a new
    picture that arrives before the dimming it needs is already reserved."""
    start = rack2()
    start.accept(locate(1, 1, seconds=7) if start_with_locator else paint(1, 1))
    pictures = reachable_pictures(start.held_picture(), outstanding, LOCATE_DEFAULT)
    levels = reachable_levels(start.levels, outstanding)
    for grid_locator, lv, _manual in _reachable_by_brute_force(start, outstanding):
        assert grid_locator in pictures
        assert lv in levels


# --- 2. Boot sessions, allocation across restarts, stale reports ----------


def test_a_command_for_another_boot_is_refused():
    board = rack2()
    assert board.accept(paint(1, 1, boot=OTHER_BOOT)) == Verdict.REFUSED
    assert board.grid == "-" and board.pseq == 0
    assert parse_report(board.reports[-1]).refused == 1


def test_a_rebooted_board_starts_dark_at_zero_and_rejects_the_old_boot():
    board = rack2()
    board.accept(paint(9, 9))
    board.reboot(OTHER_BOOT)
    assert (board.grid, board.pseq, board.lseq, board.locator) == ("-", 0, 0, None)
    assert board.accept(paint(10, 10)) == Verdict.REFUSED
    assert board.accept(paint(1, 1, boot=OTHER_BOOT)) == Verdict.APPLIED


def test_the_report_counter_never_wraps_the_board_reboots():
    board = rack2()
    board.counter = MAX_COUNT
    with pytest.raises(BoardMustReboot):
        board.accept(paint(1, 1))


def test_sequence_numbers_start_at_one_for_each_boot():
    alloc = SequenceAllocator({})
    alloc.start("rack2", BOOT, reported_pseq=0, reported_lseq=0)
    assert alloc.take("rack2", "p") == 1
    assert alloc.take("rack2", "l") == 1
    assert alloc.take("rack2", "p") == 2
    alloc.start("rack2", OTHER_BOOT, reported_pseq=0, reported_lseq=0)
    assert alloc.take("rack2", "p") == 1


def test_allocation_is_saved_before_a_number_is_used():
    alloc = SequenceAllocator({}, block=4)
    alloc.start("rack2", BOOT, 0, 0)
    assert alloc.needs_save
    saved = alloc.snapshot()
    alloc.saved()
    for _ in range(4):
        alloc.take("rack2", "p")
    assert not alloc.needs_save
    alloc.take("rack2", "p")
    assert alloc.needs_save, "number 5 lies above the saved block"
    assert saved["rack2"]["p"] == 4


def test_after_a_restart_numbers_start_above_anything_possibly_outstanding():
    """The board reports pseq 3, but HA had numbered up to 7 before it
    restarted (4-7 may still be in flight). The saved block says 8."""
    alloc = SequenceAllocator({}, block=8)
    alloc.start("rack2", BOOT, 0, 0)
    for _ in range(7):
        alloc.take("rack2", "p")
    saved = alloc.snapshot()
    restarted = SequenceAllocator(saved, block=8)
    restarted.start("rack2", BOOT, reported_pseq=3, reported_lseq=0)
    assert restarted.take("rack2", "p") > 7
    assert restarted.possibly_outstanding("rack2", "p") == (4, 8)


def test_after_a_restart_a_board_ahead_of_the_saved_numbers_wins():
    restarted = SequenceAllocator({"rack2": {"boot": BOOT, "p": 4, "l": 4}})
    restarted.start("rack2", BOOT, reported_pseq=40, reported_lseq=2)
    assert restarted.take("rack2", "p") == 41
    assert restarted.take("rack2", "l") == 5


def test_a_saved_block_for_an_older_boot_is_dropped():
    restarted = SequenceAllocator({"rack2": {"boot": OTHER_BOOT, "p": 90, "l": 90}})
    restarted.start("rack2", BOOT, reported_pseq=0, reported_lseq=0)
    assert restarted.take("rack2", "p") == 1
    assert restarted.possibly_outstanding("rack2", "p") is None


def test_sequence_numbers_never_wrap():
    alloc = SequenceAllocator({"rack2": {"boot": BOOT, "p": MAX_SEQ, "l": 0}})
    alloc.start("rack2", BOOT, reported_pseq=MAX_SEQ, reported_lseq=0)
    with pytest.raises(SequenceExhausted):
        alloc.take("rack2", "p")


def _report(board: BoardModel):
    return parse_report(board.reports[-1])


def test_reports_from_the_same_boot_must_move_forward():
    board = rack2()
    tracker = ReportTracker()
    first = _report(board)
    board.accept(paint(1, 1))
    second = _report(board)
    assert tracker.observe("rack2", first) == "accepted"
    assert tracker.observe("rack2", second) == "accepted"
    assert tracker.observe("rack2", first) == "stale"
    assert tracker.observe("rack2", second) == "stale"


def test_a_new_boot_is_adopted_and_the_old_one_retired():
    board = rack2()
    tracker = ReportTracker()
    old = _report(board)
    board.accept(paint(1, 1))
    old_later = _report(board)
    tracker.observe("rack2", old)
    board.reboot(OTHER_BOOT)
    assert tracker.observe("rack2", _report(board)) == "new_boot"
    assert tracker.observe("rack2", old_later) == "retired"
    assert tracker.current("rack2").boot == OTHER_BOOT


# --- Confirmation ---------------------------------------------------------


def expect_for(board: BoardModel, pseq, lseq, legacy=0) -> Expected:
    return Expected(
        boot=board.boot,
        pseq=pseq,
        lseq=lseq,
        pictures=frozenset({fingerprint(board.grid, board.locator_key())}),
        levels=board.levels,
        manual=board.manual,
        legacy=legacy,
    )


def test_a_report_confirms_only_at_or_above_both_numbers_with_matching_content():
    board = rack2()
    board.accept(paint(1, 1))
    want = expect_for(board, 1, 1)
    assert confirm(want, _report(board)) == Confirmation.CONFIRMED
    assert confirm(replace(want, pseq=2), _report(board)) == Confirmation.PENDING
    assert confirm(replace(want, lseq=2), _report(board)) == Confirmation.PENDING
    assert confirm(replace(want, levels=L100), _report(board)) == Confirmation.DIVERGED
    assert confirm(replace(want, pictures=frozenset({1})), _report(board)) == Confirmation.DIVERGED
    assert confirm(replace(want, boot=OTHER_BOOT), _report(board)) == Confirmation.STALE


def test_a_matching_fingerprint_alone_confirms_nothing():
    board = rack2()
    board.accept(paint(1, 1, DARK))
    board.accept(paint(2, 1, GRID))
    board.accept(paint(3, 1, DARK))
    # expecting pseq 4 (not yet arrived) whose picture is DARK too
    want = replace(expect_for(board, 4, 1))
    assert confirm(want, _report(board)) == Confirmation.PENDING


def test_a_board_ahead_of_what_the_integration_numbered_is_ambiguous():
    board = rack2()
    board.accept(paint(5, 1))
    assert confirm(expect_for(board, 3, 1), _report(board)) == Confirmation.AMBIGUOUS


# --- 3. Idempotent retries --------------------------------------------------


def test_a_retry_of_a_locate_the_board_took_restarts_nothing():
    board = rack2()
    first = locate(4, 1, seconds=120)
    board.accept(first)
    board.tick(5)
    retry = replace(first, seconds=115)  # the remaining hold
    assert board.accept(retry) == Verdict.IDEMPOTENT
    assert board.hold_left == 115
    assert board.locate_started == 0, "the breathing keeps its phase"
    report = _report(board)
    assert report.counter == 2, "the board answers again"


def test_a_retry_of_a_lost_locate_holds_only_what_is_left():
    board = rack2()
    board.accept(locate(4, 1, seconds=115))
    assert board.hold_left == 115


def test_a_retry_with_different_content_under_the_same_number_is_ignored():
    board = rack2()
    board.accept(paint(4, 4, GRID, L50))
    assert board.accept(paint(4, 4, DARK, L100)) == Verdict.IDEMPOTENT
    assert (board.grid, board.levels) == (GRID, L50)


def test_the_allocator_hands_out_each_number_once():
    alloc = SequenceAllocator({})
    alloc.start("rack2", BOOT, 0, 0)
    numbers = [alloc.take("rack2", "p") for _ in range(100)]
    assert numbers == sorted(set(numbers))


# --- 4. Legacy actions ------------------------------------------------------


@pytest.mark.parametrize(
    "legacy",
    [
        Legacy("replace_rack", grid=DARK),
        Legacy("light_rack", grid=DARK),
        Legacy("replace_rack_levels", grid=DARK, levels=L100),
        Legacy("light_rack_levels", grid=GRID, levels=L100),
        Legacy("set_levels", levels=L100),
        Legacy("light_bin", bin="A1", colour=(0, 0, 0), seconds=5),
        Legacy("set_manual_control", manual=True),
        Legacy("clear_all"),
        Legacy("light_row", row="A", states="RRR"),
    ],
)
def test_a_legacy_action_works_but_leaves_the_board_unconfirmed(legacy):
    board = rack2()
    board.accept(paint(1, 1))
    want = expect_for(board, 1, 1)
    assert board.accept(legacy) == Verdict.APPLIED
    report = _report(board)
    assert (report.pseq, report.lseq) == (1, 1), "legacy actions are not numbered"
    assert report.legacy == 1
    assert confirm(want, report) == Confirmation.DIVERGED


def test_a_legacy_action_that_changed_nothing_still_counts():
    board = rack2()
    board.accept(paint(1, 1, GRID))
    want = expect_for(board, 1, 1)
    board.accept(Legacy("light_rack", grid=GRID))
    assert confirm(want, _report(board)) == Confirmation.DIVERGED


def test_a_newer_sequenced_picture_after_legacy_confirms_again():
    board = rack2()
    board.accept(paint(1, 1))
    board.accept(Legacy("replace_rack", grid=DARK))
    board.accept(paint(2, 1, GRID))
    report = _report(board)
    assert confirm(expect_for(board, 2, 1, legacy=report.legacy), report) == Confirmation.CONFIRMED


def test_a_legacy_row_on_a_board_that_was_sent_nothing_ends_the_boot_picture():
    board = rack2()
    board.accept(Legacy("light_row", row="B", states="R"))
    assert board.grid == "." * 7 + "R" + "." * 41


def test_a_bad_legacy_action_changes_nothing_and_counts_nothing():
    board = rack2()
    board.accept(paint(1, 1))
    count = len(board.reports)
    assert board.accept(Legacy("replace_rack", grid="short")) == Verdict.REFUSED
    assert len(board.reports) == count


# --- The shared scenarios ---------------------------------------------------


def test_the_scenarios_file_runs_exactly():
    results = run_scenarios(VECTORS.read_text())
    assert len(results) >= 8
    for name, step, want, got in results:
        assert got == want, f"{name} step {step}"
