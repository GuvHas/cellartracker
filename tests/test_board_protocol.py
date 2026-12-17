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
    AllocationPending,
    BoardModel,
    BoardMustReboot,
    Confirmation,
    Expected,
    Legacy,
    Levels,
    Locate,
    Manual,
    Open,
    Paint,
    Probe,
    Range,
    ReportTracker,
    SequenceAllocator,
    SequenceExhausted,
    SetLevels,
    Verdict,
    admissible,
    confirm,
    parse_bin,
    reachable_levels,
    reachable_pictures,
    reserved_total,
    retry_command,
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


def rack2(boot: int = BOOT, *, opened: bool = True) -> BoardModel:
    """Rack 2's board, with session 1 open unless ``opened`` is False."""
    board = BoardModel(
        location="Rack 2",
        first_row=0,
        row_count=7,
        rack_rows=7,
        cols=7,
        boot=boot,
        ambient=AMBIENT,
        locate_default=LOCATE_DEFAULT,
    )
    if opened:
        assert board.accept(Open(boot=boot, nonce=7001)) == Verdict.APPLIED
    return board


def paint(pseq, lseq, grid=GRID, levels=L50, replace_=True, boot=BOOT, session=1):
    return Paint(
        boot=boot, pseq=pseq, lseq=lseq, grid=grid, replace=replace_, levels=levels, session=session
    )


def locate(pseq, lseq, bin_id="C5", seconds=120, grid=GRID, levels=L50, boot=BOOT, session=1):
    return Locate(
        session=session,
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
    board = rack2(opened=False)
    assert board.reports == [
        "v1|Rack 2|0.7.7.7|b8fa21c04|s0|c0.0|p"
        f"{fingerprint('-', None):08x}|l100.100.255.140.40|m0|x0.0|q0|e0.0"
    ]


def test_the_report_carries_what_the_board_holds():
    board = rack2()
    board.accept(locate(3, 2, levels=L25))
    report = parse_report(board.reports[-1])
    assert (report.pseq, report.lseq, report.counter) == (3, 2, 2)  # s1 was the open
    assert report.picture == fingerprint(GRID, ("C5", LOCATE_DEFAULT, 1, 3))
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
    assert board.accept(SetLevels(boot=BOOT, session=1, lseq=6, levels=L25)) == Verdict.APPLIED
    assert board.locator is not None and board.locator.pseq == 5
    assert board.hold_left == 90
    assert board.accept(SetLevels(boot=BOOT, session=1, lseq=6, levels=L100)) == Verdict.IDEMPOTENT
    assert board.levels == L25


def test_a_late_brightness_never_throws_away_a_newer_picture():
    """25 % -> 100 % -> 25 %, run in any order: the board ends at the newest."""
    commands = [
        SetLevels(boot=BOOT, session=1, lseq=8, levels=L25),
        SetLevels(boot=BOOT, session=1, lseq=9, levels=L100),
        SetLevels(boot=BOOT, session=1, lseq=10, levels=L25),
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
    board.accept(Manual(boot=BOOT, session=1, pseq=2, manual=True))
    board.accept(paint(3, 2, DARK, L25, replace_=False))
    assert board.manual and not board.drawing
    assert (board.grid, board.levels) == (DARK, L25)
    board.accept(Manual(boot=BOOT, session=1, pseq=4, manual=False))
    assert board.drawing and (board.grid, board.levels) == (DARK, L25)


def test_a_picture_asked_for_on_purpose_ends_manual_and_the_locator():
    board = rack2()
    board.accept(locate(1, 1))
    board.accept(Manual(boot=BOOT, session=1, pseq=2, manual=True))
    board.accept(paint(3, 1, DARK, replace_=True))
    assert not board.manual and board.locator is None and board.hold_left is None


def test_a_background_picture_keeps_the_locator_under_it():
    board = rack2()
    board.accept(locate(1, 1, seconds=60))
    board.accept(paint(2, 1, DARK, replace_=False))
    assert board.locator is not None and board.locator.pseq == 1
    report = parse_report(board.reports[-1])
    assert report.picture == fingerprint(DARK, ("C5", LOCATE_DEFAULT, 1, 1))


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
        SetLevels(boot=BOOT, session=1, lseq=0, levels=L50),
        Manual(boot=BOOT, session=1, pseq=0, manual=True),
    ],
)
def test_a_bad_command_is_refused_whole_and_uses_no_sequence_number(command):
    board = rack2()
    board.accept(paint(1, 1))
    held = (board.grid, board.levels, board.pseq, board.lseq, board.locator)
    assert board.accept(command) == Verdict.REFUSED
    assert (board.grid, board.levels, board.pseq, board.lseq, board.locator) == held
    assert parse_report(board.reports[-1]).refused == 1


def _explore(board: BoardModel, remaining: list, seen: set) -> None:
    """Every state from here: stop at any point, let a running hold run out
    before any next command (or never), and take any remaining command next."""
    seen.add(board.state_key())
    if board.hold_left:
        expired = board.copy()
        expired.tick(board.hold_left)
        _explore(expired, remaining, seen)
    for i, command in enumerate(remaining):
        nxt = board.copy()
        nxt.accept(command)
        _explore(nxt, remaining[:i] + remaining[i + 1 :], seen)


def _reachable_by_brute_force(start: BoardModel, outstanding) -> set:
    """Every state a board can show while any subset of the outstanding
    commands arrives in any order, a running hold expiring at any boundary
    between them, or not at all."""
    seen: set = set()
    _explore(start.copy(), list(outstanding), seen)
    return seen


OUTSTANDING_SETS = [
    [paint(2, 2, DARK, L100), SetLevels(boot=BOOT, session=1, lseq=3, levels=L25)],
    [
        SetLevels(boot=BOOT, session=1, lseq=2, levels=L100),
        paint(2, 2, DARK, L100),
        paint(3, 2, GRID, L100),
    ],
    [locate(2, 2, seconds=5, levels=L100), paint(3, 1, DARK, replace_=False)],
    [paint(2, 1, DARK, replace_=False), SetLevels(boot=BOOT, session=1, lseq=2, levels=L100)],
    [
        locate(2, 3, "A1", 5, DARK, L25),
        SetLevels(boot=BOOT, session=1, lseq=2, levels=L100),
        paint(3, 3, GRID, L25),
    ],
    # a finite locator that stays across several later commands, Manual between
    [
        locate(2, 2, "B2", 60, GRID, L50),
        paint(3, 2, DARK, replace_=False),
        Manual(boot=BOOT, session=1, pseq=4, manual=True),
        SetLevels(boot=BOOT, session=1, lseq=3, levels=L100),
    ],
    [
        Manual(boot=BOOT, session=1, pseq=2, manual=True),
        paint(3, 1, DARK, replace_=False),
        locate(4, 2),
    ],
]


def test_the_brute_force_keeps_a_locator_across_later_commands():
    start = rack2()
    start.accept(paint(1, 1))
    seen = _reachable_by_brute_force(start, OUTSTANDING_SETS[5])
    held = ("C5", LOCATE_DEFAULT, 1, 2)
    assert any(pic == (DARK, ("B2", LOCATE_DEFAULT, 1, 2)) and lv == L100 for pic, lv, _ in seen)
    assert held not in seen  # (sanity: the tuple shape is (picture, levels, manual))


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
    assert board.accept(paint(1, 1, boot=OTHER_BOOT)) == Verdict.REFUSED, "no session yet"
    assert board.accept(Open(boot=OTHER_BOOT, nonce=5)) == Verdict.APPLIED
    assert board.accept(paint(1, 1, boot=OTHER_BOOT)) == Verdict.APPLIED


def test_the_report_counter_never_wraps_the_board_reboots():
    board = rack2()
    board.counter = MAX_COUNT
    with pytest.raises(BoardMustReboot):
        board.accept(paint(1, 1))


def durable(alloc: SequenceAllocator) -> dict:
    """What the integration does before sending: save the pending blocks."""
    snapshot = alloc.begin_save()
    assert snapshot is not None
    alloc.saved(snapshot)
    return snapshot


def take(alloc: SequenceAllocator, board: str, channel: str) -> int:
    try:
        return alloc.take(board, channel)
    except AllocationPending:
        durable(alloc)
        return alloc.take(board, channel)


def test_sequence_numbers_start_at_one_for_each_boot():
    alloc = SequenceAllocator({})
    alloc.start("rack2", BOOT, reported_pseq=0, reported_lseq=0)
    assert take(alloc, "rack2", "p") == 1
    assert take(alloc, "rack2", "l") == 1
    assert take(alloc, "rack2", "p") == 2
    alloc.start("rack2", OTHER_BOOT, reported_pseq=0, reported_lseq=0)
    assert take(alloc, "rack2", "p") == 1


def test_no_number_is_handed_out_before_its_block_is_saved():
    alloc = SequenceAllocator({}, block=4)
    alloc.start("rack2", BOOT, 0, 0)
    assert alloc.needs_save
    with pytest.raises(AllocationPending):
        alloc.take("rack2", "p")
    saved = durable(alloc)
    assert saved["rack2"]["p"] == 4
    assert not alloc.needs_save
    assert [alloc.take("rack2", "p") for _ in range(4)] == [1, 2, 3, 4]
    with pytest.raises(AllocationPending):
        alloc.take("rack2", "p")  # number 5 lies above the saved block
    assert alloc.needs_save
    assert take(alloc, "rack2", "p") == 5


def test_a_save_acknowledges_exactly_the_snapshot_written():
    """1A's block is being written when 1B starts: the write completing must
    not mark 1B's block saved."""
    alloc = SequenceAllocator({})
    alloc.start("1a", BOOT, 0, 0)
    snapshot = alloc.begin_save()
    alloc.start("1b", OTHER_BOOT, 0, 0)
    assert alloc.begin_save() is None, "one save at a time"
    alloc.saved(snapshot)
    assert alloc.needs_save
    assert alloc.take("1a", "p") == 1
    with pytest.raises(AllocationPending):
        alloc.take("1b", "p")
    durable(alloc)
    assert alloc.take("1b", "p") == 1


def test_a_failed_save_keeps_the_block_pending():
    alloc = SequenceAllocator({})
    alloc.start("rack2", BOOT, 0, 0)
    alloc.begin_save()
    alloc.save_failed()
    assert alloc.needs_save
    with pytest.raises(AllocationPending):
        alloc.take("rack2", "p")
    assert take(alloc, "rack2", "p") == 1


def test_after_a_restart_numbers_start_above_anything_possibly_outstanding():
    """The board reports pseq 3, but HA had numbered up to 7 before it
    restarted (4-7 may still be in flight). The saved block says 8."""
    alloc = SequenceAllocator({}, block=8)
    alloc.start("rack2", BOOT, 0, 0)
    for _ in range(7):
        take(alloc, "rack2", "p")
    assert not alloc.needs_save
    saved = alloc.snapshot()
    restarted = SequenceAllocator(saved, block=8)
    restarted.start("rack2", BOOT, reported_pseq=3, reported_lseq=0)
    assert take(restarted, "rack2", "p") > 8
    assert restarted.possibly_outstanding("rack2", "p") == (4, 8)


def test_after_a_restart_a_board_ahead_of_the_saved_numbers_wins():
    restarted = SequenceAllocator({"rack2": {"boot": BOOT, "p": 4, "l": 4}})
    restarted.start("rack2", BOOT, reported_pseq=40, reported_lseq=2)
    assert take(restarted, "rack2", "p") == 41
    assert take(restarted, "rack2", "l") == 5


def test_a_saved_block_for_an_older_boot_is_dropped():
    restarted = SequenceAllocator({"rack2": {"boot": OTHER_BOOT, "p": 90, "l": 90}})
    restarted.start("rack2", BOOT, reported_pseq=0, reported_lseq=0)
    assert take(restarted, "rack2", "p") == 1
    assert restarted.possibly_outstanding("rack2", "p") is None


def test_sequence_numbers_never_wrap():
    alloc = SequenceAllocator({"rack2": {"boot": BOOT, "p": MAX_SEQ, "l": 0}})
    alloc.start("rack2", BOOT, reported_pseq=MAX_SEQ, reported_lseq=0)
    with pytest.raises(SequenceExhausted):
        alloc.take("rack2", "p")


def _report(board: BoardModel):
    return parse_report(board.reports[-1])


class Nonces:
    def __init__(self) -> None:
        self.n = 1000

    def __call__(self) -> int:
        self.n += 1
        return self.n


def _adopt(tracker: ReportTracker, board: BoardModel, name: str = "rack2") -> None:
    """Probe the board's boot as the integration would, until adopted."""
    assert tracker.observe(name, _report(board)) == "candidate"
    boot, nonce = tracker.candidate(name)
    assert boot == board.boot
    board.accept(Probe(boot=boot, nonce=nonce))
    assert tracker.observe(name, _report(board)) == "adopted"


def test_reports_from_the_same_boot_must_move_forward():
    board = rack2()
    tracker = ReportTracker(nonce=Nonces())
    _adopt(tracker, board)
    first = _report(board)
    board.accept(paint(1, 1))
    second = _report(board)
    assert tracker.observe("rack2", second) == "accepted"
    assert tracker.observe("rack2", first) == "stale"
    assert tracker.observe("rack2", second) == "stale"


def test_a_board_is_believed_only_once_it_echoes_a_fresh_challenge():
    """Even the first report after a Home Assistant restart: a delayed report
    from an earlier boot must not be taken for the running one."""
    board = rack2()
    tracker = ReportTracker(nonce=Nonces())
    assert tracker.observe("rack2", _report(board)) == "candidate"
    assert tracker.current("rack2") is None
    assert tracker.observe("rack2", _report(board)) == "candidate"
    boot, nonce = tracker.candidate("rack2")
    board.accept(Probe(boot=boot, nonce=nonce + 1))  # a stale or foreign echo
    assert tracker.observe("rack2", _report(board)) == "candidate"
    board.accept(Probe(boot=boot, nonce=nonce))
    assert tracker.observe("rack2", _report(board)) == "adopted"
    assert tracker.current("rack2").boot == BOOT


def test_an_unseen_old_boot_cannot_replace_the_running_one():
    """Current boot 3 accepted; a delayed report from a boot 2 never seen
    arrives; then boot 3 again. Boot 3 stays current throughout."""
    old = rack2(boot=OTHER_BOOT)
    old.accept(paint(1, 1, boot=OTHER_BOOT))
    delayed = _report(old)
    board = rack2()
    tracker = ReportTracker(nonce=Nonces())
    _adopt(tracker, board)
    assert tracker.observe("rack2", delayed) == "candidate"
    assert tracker.current("rack2").boot == BOOT, "the running boot stays current"
    board.accept(paint(1, 1))
    assert tracker.observe("rack2", _report(board)) == "accepted"
    # the probe goes to the candidate boot; the running board refuses it
    boot, nonce = tracker.candidate("rack2")
    assert board.accept(Probe(boot=boot, nonce=nonce)) == Verdict.REFUSED
    assert tracker.observe("rack2", _report(board)) == "accepted"
    assert tracker.current("rack2").boot == BOOT


def test_a_real_reboot_is_adopted_after_its_probe():
    board = rack2()
    tracker = ReportTracker(nonce=Nonces())
    _adopt(tracker, board)
    board.accept(paint(1, 1))
    old_later = _report(board)
    board.reboot(OTHER_BOOT)
    _adopt(tracker, board)
    assert tracker.current("rack2").boot == OTHER_BOOT
    assert tracker.observe("rack2", old_later) == "retired"


def test_each_candidate_gets_its_own_challenge():
    tracker = ReportTracker(nonce=Nonces())
    tracker.observe("rack2", _report(rack2(boot=BOOT)))
    first = tracker.candidate("rack2")
    tracker.observe("rack2", _report(rack2(boot=OTHER_BOOT)))
    second = tracker.candidate("rack2")
    assert first[0] != second[0] and first[1] != second[1]


def test_a_probe_echo_from_another_boot_adopts_nothing():
    board = rack2()
    tracker = ReportTracker(nonce=Nonces())
    tracker.observe("rack2", _report(board))
    _boot, nonce = tracker.candidate("rack2")
    other = rack2(boot=OTHER_BOOT)
    other.accept(Probe(boot=OTHER_BOOT, nonce=nonce))
    assert tracker.observe("rack2", _report(other)) == "candidate"
    assert tracker.current("rack2") is None


def test_a_delayed_matching_echo_never_rolls_back_what_was_seen():
    """Boot 4 answers challenge 111 at s1, but that report is delayed past
    a newer one (s3, a picture taken, echo 110). The late s1 establishes
    nothing; a fresh challenge goes out and the board stays at maximum."""
    tracker = ReportTracker(nonce=Nonces())
    board = rack2()
    assert tracker.observe("rack2", _report(board)) == "candidate"
    _boot, nonce = tracker.candidate("rack2")
    board.accept(Probe(boot=BOOT, nonce=nonce))
    late = _report(board)  # s1, echoes the challenge: delayed
    board.accept(Probe(boot=BOOT, nonce=nonce - 1))
    board.accept(paint(1, 1))
    assert tracker.observe("rack2", _report(board)) == "candidate"  # s3 first
    assert tracker.observe("rack2", late) == "candidate"
    assert tracker.current("rack2") is None
    _boot, fresh = tracker.candidate("rack2")
    assert fresh != nonce, "a fresh challenge replaces the overtaken one"
    board.accept(Probe(boot=BOOT, nonce=fresh))
    assert tracker.observe("rack2", _report(board)) == "adopted"
    assert (tracker.current("rack2").counter, tracker.current("rack2").pseq) == (5, 1)


def test_a_stale_candidate_is_cleared_once_the_running_boot_answers():
    """A delayed report from boot 2 must not hold boot 3 at maximum for
    ever: boot 3 is challenged too, and its fresh answer clears boot 2."""
    stale = _report(rack2(boot=OTHER_BOOT))
    board = rack2()
    tracker = ReportTracker(nonce=Nonces())
    _adopt(tracker, board)
    assert tracker.observe("rack2", stale) == "candidate"
    challenge = tracker.recheck("rack2")
    assert challenge is not None and challenge[0] == BOOT
    board.accept(paint(1, 1))
    assert tracker.observe("rack2", _report(board)) == "accepted"
    assert tracker.candidate("rack2") is not None, "a plain report proves nothing"
    board.accept(Probe(boot=OTHER_BOOT, nonce=tracker.candidate("rack2")[1]))
    assert tracker.observe("rack2", _report(board)) == "accepted"
    assert tracker.candidate("rack2") is not None, "a refusal proves nothing"
    board.accept(Probe(boot=BOOT, nonce=challenge[1]))
    assert tracker.observe("rack2", _report(board)) == "confirmed"
    assert tracker.candidate("rack2") is None and tracker.recheck("rack2") is None
    assert tracker.current("rack2").boot == BOOT
    # boot 2 was not retired: if it really comes up later, it can be adopted
    assert tracker.observe("rack2", stale) == "candidate"


def test_a_new_candidate_during_a_recheck_needs_a_newer_answer():
    """The running boot answering a challenge sent before another candidate
    appeared says nothing about that candidate."""
    board = rack2()
    tracker = ReportTracker(nonce=Nonces())
    _adopt(tracker, board)
    tracker.observe("rack2", _report(rack2(boot=OTHER_BOOT)))
    first = tracker.recheck("rack2")
    third_boot = 0x00C0FFEE
    tracker.observe("rack2", _report(rack2(boot=third_boot)))
    second = tracker.recheck("rack2")
    assert second[1] != first[1]
    board.accept(Probe(boot=BOOT, nonce=first[1]))
    assert tracker.observe("rack2", _report(board)) == "accepted"
    assert tracker.candidate("rack2")[0] == third_boot
    board.accept(Probe(boot=BOOT, nonce=second[1]))
    assert tracker.observe("rack2", _report(board)) == "confirmed"
    assert tracker.candidate("rack2") is None


def test_lost_probes_are_resent_at_a_bounded_rate():
    """A challenge is resent every 5 s, three sends per nonce, then a fresh
    nonce after a back-off doubling to at most 60 s, for as long as the
    question stands. The candidate never simply times out."""
    tracker = ReportTracker(nonce=Nonces())
    tracker.observe("rack2", _report(rack2()), now=0.0)
    sent = []
    t = 0.0
    while t <= 600:
        sent += [(t, *probe) for probe in tracker.probes_due("rack2", t)]
        t += 1.0
    times = [x[0] for x in sent]
    assert times[:3] == [0.0, 5.0, 10.0]
    assert all(b - a >= 5.0 for a, b in zip(times, times[1:], strict=False))
    assert max(b - a for a, b in zip(times, times[1:], strict=False)) <= 60.0
    nonces = [x[2] for x in sent]
    assert len(set(nonces[:3])) == 1 and nonces[3] != nonces[0]
    assert all(nonces.count(n) <= 3 for n in set(nonces))
    assert tracker.candidate("rack2") is not None
    # the newest challenge is what an echo must carry
    assert tracker.candidate("rack2")[1] == nonces[-1]


def test_challenges_never_repeat_and_memory_stays_bounded():
    """The default challenges count up from a random start: none is issued
    twice in 2^31 challenges, and nothing is remembered to ensure it."""
    tracker = ReportTracker()
    tracker.observe("rack2", _report(rack2()), now=0.0)
    seen = []
    t = 0.0
    while t < 2_000_000:
        seen += [nonce for _boot, nonce in tracker.probes_due("rack2", t)]
        t += 5.0
    issued = {n for n in seen}
    assert len(issued) > 10_000
    assert all(seen.count(n) <= 3 for n in list(issued)[:200])
    for value in vars(tracker).values():
        if isinstance(value, (dict, set, list)):
            assert len(value) <= 1, "per-board state only"


def test_a_delayed_echo_of_a_long_retired_challenge_satisfies_nothing():
    tracker = ReportTracker()
    board = rack2()
    tracker.observe("rack2", _report(board), now=0.0)
    _boot, first = tracker.candidate("rack2")
    board.accept(Probe(boot=BOOT, nonce=first))
    delayed = _report(board)  # answers the first challenge, held up
    t = 0.0
    while t < 100_000:  # hundreds of fresh challenges later
        tracker.probes_due("rack2", t)
        t += 5.0
    assert tracker.candidate("rack2")[1] != first
    assert tracker.observe("rack2", delayed, now=t) == "candidate"
    assert tracker.current("rack2") is None


def test_an_outstanding_challenge_is_never_reissued():
    values = iter([10, 10, 10, 11])
    tracker = ReportTracker(nonce=lambda: next(values))
    tracker.observe("rack2", _report(rack2()), now=0.0)
    assert tracker.candidate("rack2")[1] == 10
    for t in (0.0, 5.0, 10.0, 20.0):  # the fourth send rotates the nonce
        tracker.probes_due("rack2", t)
    assert tracker.candidate("rack2")[1] == 11


def test_candidate_and_recheck_challenges_are_distinct():
    values = iter([1, 20, 20, 21])
    tracker = ReportTracker(nonce=lambda: next(values))
    board = rack2()
    tracker.observe("rack2", _report(board))
    board.accept(Probe(boot=BOOT, nonce=1))
    assert tracker.observe("rack2", _report(board)) == "adopted"
    tracker.observe("rack2", _report(rack2(boot=OTHER_BOOT)))
    assert tracker.candidate("rack2")[1] == 20
    assert tracker.recheck("rack2")[1] == 21


def test_no_probe_is_due_once_answered():
    tracker = ReportTracker(nonce=Nonces())
    board = rack2()
    tracker.observe("rack2", _report(board), now=0.0)
    ((boot, nonce),) = tracker.probes_due("rack2", 0.0)
    board.accept(Probe(boot=boot, nonce=nonce))
    assert tracker.observe("rack2", _report(board), now=1.0) == "adopted"
    assert tracker.probes_due("rack2", 100.0) == []


def test_a_probe_changes_nothing_but_the_echo():
    board = rack2()
    board.accept(locate(1, 1, seconds=60))
    board.tick(10)
    held = board.state_key()
    assert board.accept(Probe(boot=BOOT, nonce=77)) == Verdict.APPLIED
    assert board.state_key() == held and board.hold_left == 50
    assert _report(board).probe == 77
    assert board.accept(Probe(boot=BOOT, nonce=77)) == Verdict.IDEMPOTENT
    assert board.accept(Probe(boot=BOOT, nonce=0)) == Verdict.REFUSED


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
        session=board.session,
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
    assert report.counter == 3, "the board answers again"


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
    numbers = [take(alloc, "rack2", "p") for _ in range(200)]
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


def test_after_legacy_both_channels_must_be_fresh_to_confirm():
    board = rack2()
    board.accept(paint(1, 1))
    board.accept(Legacy("replace_rack", grid=DARK))
    legacy = _report(board).legacy
    # the integration saw the legacy count change with p1/l1 the newest sent
    board.accept(paint(2, 1, GRID))
    only_picture = replace(expect_for(board, 2, 1, legacy), baseline_pseq=1, baseline_lseq=1)
    assert confirm(only_picture, _report(board)) == Confirmation.DIVERGED
    board.accept(paint(3, 2, GRID))
    both = replace(expect_for(board, 3, 2, legacy), baseline_pseq=1, baseline_lseq=1)
    assert confirm(both, _report(board)) == Confirmation.CONFIRMED


def test_a_legacy_action_during_an_outstanding_command_diverges_at_once():
    board = rack2()
    board.accept(paint(1, 1))
    want = expect_for(board, 2, 1)  # p2 still outstanding
    board.accept(Legacy("replace_rack", grid=DARK))
    assert confirm(want, _report(board)) == Confirmation.DIVERGED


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


# --- Recovery from over budget ----------------------------------------------


STANDING = {"1a": 0.518, "1b": 0.518, "rack2": 0.280}  # 1 mA per LED, always


def test_an_unknown_board_may_not_be_lit_while_others_could_use_the_budget():
    """Ranges are illumination current; every board's standing current is
    always counted on top. 1A and 1B may light 6 A each; rack 2 is unknown.
    Its 4 A picture could take the cellar over 14 A: refused, although its
    reservation would fall. All dark lights nothing and is admitted."""
    prior = {"1a": Range(6.0, 6.0), "1b": Range(6.0, 6.0), "rack2": Range(0.0, 4.97)}
    assert not admissible(14.0, prior, "rack2", Range(4.0, 4.0), STANDING)
    assert admissible(14.0, prior, "rack2", Range(0.0, 0.0), STANDING)
    dark = {**prior, "rack2": Range(0.0, 0.0)}
    assert not admissible(14.0, dark, "rack2", Range(4.0, 4.0), STANDING), "1.316 + 12 + 4"
    assert not admissible(14.0, {**dark, "1a": Range(4.0, 4.0)}, "rack2", Range(4.0, 4.0), STANDING)
    assert admissible(14.0, {**dark, "1a": Range(2.0, 2.0)}, "rack2", Range(4.0, 4.0), STANDING)


@pytest.mark.parametrize("relay_fitted", [True, False])
def test_a_confirmed_dark_board_keeps_its_standing_current(relay_fitted):
    """A Display state report of an all-dark picture does not show the rail
    is off (the relay stays on 2 s after dark, and may not be fitted at all),
    so 0.0.48 always reserves the 1 mA per LED."""
    dark = {"1a": Range(0.0, 0.0), "1b": Range(0.0, 0.0), "rack2": Range(0.0, 0.0)}
    assert reserved_total(dark, STANDING) == pytest.approx(1.316)


def test_standing_current_counts_against_the_budget():
    prior = {"1a": Range(6.0, 6.0), "1b": Range(6.0, 6.0), "rack2": Range(0.0, 0.0)}
    assert admissible(14.0, prior, "rack2", Range(0.6, 0.6), STANDING)  # 13.916
    assert not admissible(14.0, prior, "rack2", Range(0.8, 0.8), STANDING)  # 14.116


def test_within_budget_a_command_is_admitted_on_its_worst_case():
    prior = {"1a": Range(1.0, 2.0), "rack2": Range(0.0, 4.97)}
    assert admissible(14.0, prior, "rack2", Range(3.0, 3.0), STANDING)


def test_over_budget_only_a_provable_decrease_is_admitted():
    prior = {"1a": Range(8.58, 8.58), "1b": Range(8.58, 8.58), "rack2": Range(2.0, 4.97)}
    assert admissible(14.0, prior, "1a", Range(0.0, 0.0), STANDING)
    assert admissible(14.0, prior, "rack2", Range(1.0, 2.0), STANDING)
    assert not admissible(14.0, prior, "rack2", Range(1.0, 2.5), STANDING)


# --- One bin grammar --------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("A1", (0, 0)),
        ("a1", (0, 0)),
        ("A01", (0, 0)),
        ("A-1", (0, 0)),
        ("A_1", (0, 0)),
        ("A 1", (0, 0)),
        ("  b-0-2_", (1, 1)),
        ("\tC5", (2, 4)),
        ("N 1 3", (13, 12)),
        ("Z999", (25, 998)),
    ],
)
def test_the_bin_grammar_matches_the_boards_parse_bin_id(text, want):
    assert parse_bin(text) == want


@pytest.mark.parametrize(
    "text",
    [
        "",
        "A",
        "1A",
        "A0",
        "A000",
        "A1000",
        "A1x",
        "A+1",
        "A.1",
        "AA1",
        "A²",
        "A١",
        "Å1",
        "-A1",
        "A\x001",
    ],
)
def test_a_malformed_bin_is_refused_never_raised(text):
    assert parse_bin(text) is None
    board = rack2()
    assert board.accept(locate(1, 1, bin_id=text)) == Verdict.REFUSED


def test_the_reservation_canonicalises_bins_like_the_board():
    start = rack2()
    start.accept(paint(1, 1))
    pictures = reachable_pictures(
        start.held_picture(), [locate(2, 1, bin_id=" c-0-5")], LOCATE_DEFAULT
    )
    board = start.copy()
    board.accept(locate(2, 1, bin_id=" c-0-5"))
    assert board.held_picture() in pictures


# --- Retries per channel ----------------------------------------------------


def test_a_lost_locator_still_recovers_after_a_brightness_change():
    lost = locate(41, 9, seconds=120)
    again = retry_command(lost, newest_pseq=41, newest_lseq=10, remaining=115, session=1)
    assert again == replace(lost, seconds=115)
    board = rack2()
    board.accept(paint(40, 9))
    board.accept(SetLevels(boot=BOOT, session=1, lseq=10, levels=L25))
    board.accept(again)
    assert board.locator is not None and board.locator.pseq == 41
    assert board.levels == L25 and board.lseq == 10


def test_a_superseded_picture_retries_only_its_levels():
    lost = locate(41, 9, seconds=120)
    assert retry_command(
        lost, newest_pseq=42, newest_lseq=9, remaining=115, session=1
    ) == SetLevels(boot=BOOT, session=1, lseq=9, levels=L50)


def test_nothing_is_retried_once_both_channels_moved_on():
    assert retry_command(paint(5, 5), newest_pseq=6, newest_lseq=6, remaining=0, session=1) is None
    assert retry_command(SetLevels(boot=BOOT, session=1, lseq=5, levels=L50), 9, 6, 0, 1) is None
    assert retry_command(Manual(boot=BOOT, session=1, pseq=5, manual=True), 6, 1, 0, 1) is None


def test_a_locator_whose_hold_ended_is_never_resent():
    lost = locate(41, 9, seconds=120)
    assert retry_command(lost, 41, 9, remaining=0, session=1) == SetLevels(
        boot=BOOT, session=1, lseq=9, levels=L50
    )
    assert retry_command(lost, 41, 10, remaining=0, session=1) is None
    endless = locate(41, 9, seconds=0)
    assert retry_command(endless, 41, 9, remaining=0, session=1) == endless


# --- The shared scenarios ---------------------------------------------------


def test_the_scenarios_cover_every_board_geometry():
    boards = [line.split("\t")[1:3] for line in VECTORS.read_text().splitlines()
              if line.startswith("board\t")]  # fmt: skip
    assert boards.count(["Rack 1", "0.7.14.13"]) >= 16
    assert boards.count(["Rack 1", "7.7.14.13"]) >= 16
    assert boards.count(["Rack 2", "0.7.7.7"]) >= 16


def test_the_scenarios_file_runs_exactly():
    results = run_scenarios(VECTORS.read_text())
    assert len(results) >= 8
    for name, step, want, got in results:
        assert got == want, f"{name} step {step}"
