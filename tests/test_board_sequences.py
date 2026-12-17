"""Sequence numbers that are never reused: allocation and recovery (0.0.48, phase 4).

Checkpoint 1 of phase 4. board_sequences keeps the numbering of every board
(board_protocol.SequenceAllocator) in its own VerifiedStore and decides, when
a board's boot is established, whether numbering may start or resume for it.
The rules (docs/board-protocol.md, 5.2):

* a number is handed out only from a block both copies read back;
* the board's own report is evidence no storage loss can erase: a boot that
  accepted numbers (c above 0) which the store has no record of, or above
  the saved top, was numbered by a history that is gone;
* evidence that a board was ever numbered is also kept apart from the
  allocator's files, in the board directory, written before its first
  number;
* missing, rolled back or lost allocator history taints the boot: no number
  is ever addressed to it; numbering resumes only on a verified new boot;
* a storage that cannot be read gives no numbers at all.

The store behaves as Home Assistant's does (see conftest.Store).
"""

from __future__ import annotations

import asyncio
import types

import pytest

from cellar_tracker.board_protocol import AllocationPending
from cellar_tracker.board_sequences import (
    MIRROR_KEY,
    NUMBERING,
    STORAGE_KEY,
    TAINTED,
    UNAVAILABLE,
    BoardTainted,
    async_setup_sequences,
)
from conftest import _UNRUN

BOOT, NEW_BOOT = 0x8FA21C04, 0x1234ABCD

#: One event loop, as in Home Assistant: the keeper's lock belongs to it.
_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


class History:
    """The board directory's side: was this board ever numbered?

    Like the real directory, ``sequenced`` answers from what both copies were
    verified to hold, never from a mark that is only in memory."""

    def __init__(self, sequenced=None, *, fails=False):
        self.flags = dict(sequenced or {})
        self.fails = fails
        self.marks = []
        self.wanted = set()  # marked in memory, maybe not durable

    def sequenced(self, key):
        return self.flags.get(key, False)

    async def mark_sequenced(self, key):
        self.marks.append(key)
        self.wanted.add(key)
        if self.fails:
            return False
        self.flags[key] = True
        return True


class Hass:
    def __init__(self):
        self.data = {}
        self.storage_backend = {}
        self.issue_registry = None
        self.tasks = []
        self.later = []

    def async_create_task(self, coro, *args, **kwargs):
        self.tasks.append(coro)
        _UNRUN.append(coro)

    def settle(self):
        while self.tasks:
            run(self.tasks.pop(0))

    def restart(self):
        """A new Home Assistant run: same files, nothing in memory."""
        for coro in self.tasks:
            coro.close()
        self.tasks, self.later, self.data = [], [], {}


def keeper(hass, history=None):
    return run(async_setup_sequences(hass, history or History()))


def begin(k, key="1a", boot=BOOT, p=0, lv=0):
    return run(k.begin(key, boot, p, lv))


def take(hass, k, key="1a", channel="p"):
    """A number, saving the block first if it is not durable yet."""
    try:
        return k.take(key, channel)
    except AllocationPending:
        run(k.save())
        hass.settle()
        return k.take(key, channel)


def stored(hass, key=STORAGE_KEY):
    return hass.storage_backend[key]


# --- ordinary numbering -----------------------------------------------------------


def test_a_new_board_is_numbered_from_1_once_its_block_is_durable():
    hass = Hass()
    k = keeper(hass)
    assert begin(k) == NUMBERING
    with pytest.raises(AllocationPending):
        k.take("1a", "p")
    assert run(k.save()) is True
    assert [k.take("1a", "p"), k.take("1a", "p"), k.take("1a", "l")] == [1, 2, 1]
    assert stored(hass)["boards"]["1a"] == {"boot": BOOT, "p": 64, "l": 64}
    assert stored(hass, MIRROR_KEY) == stored(hass)


def test_the_directory_learns_a_board_is_numbered_before_its_first_number():
    history = History()
    hass = Hass()
    k = keeper(hass, history)
    assert begin(k) == NUMBERING
    assert history.marks == ["1a"]


def test_no_number_while_the_directory_cannot_record_it():
    hass = Hass()
    k = keeper(hass, History(fails=True))
    assert begin(k) == UNAVAILABLE


@pytest.mark.parametrize("error", ["WriteError", "SerializationError"])
def test_a_block_home_assistant_failed_to_write_gives_no_number(error):
    hass = Hass()
    k = keeper(hass)
    begin(k)
    hass.storage_write_fails = True  # logged and swallowed, as Home Assistant does
    assert run(k.save()) is False
    with pytest.raises(AllocationPending):
        k.take("1a", "p")


def test_no_block_is_acknowledged_while_home_assistant_stops():
    from homeassistant.core import CoreState

    hass = Hass()
    k = keeper(hass)
    begin(k)
    hass.state = CoreState.stopping
    assert run(k.save()) is False
    with pytest.raises(AllocationPending):
        k.take("1a", "p")


def test_a_restart_resumes_above_the_saved_block():
    hass = Hass()
    history = History()
    k = keeper(hass, history)
    begin(k)
    numbers = [take(hass, k) for _ in range(3)]
    hass.restart()
    k = keeper(hass, history)
    assert begin(k, p=2) == NUMBERING  # the board accepted 2; 3 may be in flight
    assert k.possibly_outstanding("1a", "p") == (3, 64)
    assert take(hass, k) == 65
    assert 65 not in numbers


def test_a_new_boot_starts_again_from_1():
    hass = Hass()
    history = History()
    k = keeper(hass, history)
    begin(k)
    take(hass, k)
    assert begin(k, boot=NEW_BOOT) == NUMBERING
    assert take(hass, k) == 1
    assert stored(hass)["boards"]["1a"]["boot"] == NEW_BOOT


# --- allocator files missing ----------------------------------------------------------


def _numbered_then_files_deleted(p=0):
    hass = Hass()
    history = History()
    k = keeper(hass, history)
    begin(k)
    for _ in range(3):
        take(hass, k)
    hass.restart()
    del hass.storage_backend[STORAGE_KEY], hass.storage_backend[MIRROR_KEY]
    return hass, history


def test_missing_files_for_a_board_numbered_before_taint_its_boot():
    hass, history = _numbered_then_files_deleted()
    k = keeper(hass, history)
    assert begin(k, p=0) == TAINTED, "the directory says it was numbered"
    with pytest.raises(BoardTainted):
        k.take("1a", "p")


def test_the_board_itself_shows_numbers_nobody_remembers():
    hass = Hass()
    k = keeper(hass, History())  # no files and a directory that never heard of it
    assert begin(k, p=20) == TAINTED, "c 20: this boot was numbered by a lost history"


def test_a_tainted_boot_stays_tainted_across_restarts():
    hass, history = _numbered_then_files_deleted()
    k = keeper(hass, history)
    begin(k)
    hass.settle()
    hass.restart()
    k = keeper(hass, history)
    assert begin(k, p=0) == TAINTED


def test_numbering_resumes_on_a_verified_new_boot():
    hass, history = _numbered_then_files_deleted()
    k = keeper(hass, history)
    assert begin(k) == TAINTED
    assert begin(k, boot=NEW_BOOT) == NUMBERING
    assert take(hass, k) == 1
    assert begin(k, boot=BOOT) == TAINTED, "the old boot never comes back"


def test_an_unknown_directory_answer_is_treated_as_numbered():
    hass = Hass()
    history = types.SimpleNamespace(
        sequenced=lambda key: None, mark_sequenced=History().mark_sequenced
    )
    k = keeper(hass, history)
    assert begin(k) == TAINTED


# --- backup rollback ------------------------------------------------------------------


def _rolled_back(accepted):
    """Back up after the first block, number into the second, restore."""
    hass = Hass()
    history = History()
    k = keeper(hass, history)
    begin(k)
    take(hass, k)
    backup = {key: dict(value) for key, value in hass.storage_backend.items()}
    for _ in range(70):  # into a second block, saved after the backup
        take(hass, k)
    assert stored(hass)["boards"]["1a"]["p"] == 128
    hass.restart()
    hass.storage_backend = backup
    return hass, History(dict(history.flags)), accepted


def test_a_rollback_below_what_the_board_accepted_taints_the_boot():
    hass, history, accepted = _rolled_back(accepted=70)
    k = keeper(hass, history)
    assert begin(k, p=accepted) == TAINTED, "c 70 is above the restored top 64"


@pytest.mark.xfail(
    strict=True,
    reason="An undetectable backup rollback reuses numbers no board ever took; "
    "only board-enforced sessions (docs/board-protocol.md 5.5, proposed) close it",
)
def test_a_rollback_the_board_cannot_show_reuses_no_number():
    """c 40 is under the restored top 64: numbers 65-71 were handed out after
    the backup and never taken. Nothing in the store or the report shows
    them, and a command carrying one may still be delivered (assumption A is
    not a guarantee), so handing 65 out again is a reuse."""
    hass, history, accepted = _rolled_back(accepted=40)
    k = keeper(hass, history)
    assert begin(k, p=accepted) == NUMBERING
    assert take(hass, k) > 71


# --- lost or unreadable allocator history ---------------------------------------------


def test_a_corrupt_allocator_store_taints_every_boards_first_boot():
    hass = Hass()
    history = History()
    k = keeper(hass, history)
    begin(k)
    begin(k, "r2")
    take(hass, k)
    hass.restart()
    hass.storage_corrupt = {STORAGE_KEY, MIRROR_KEY}
    k = keeper(hass, history)
    assert begin(k, p=1) == TAINTED
    assert begin(k, "r2", p=0) == TAINTED
    assert begin(k, "new", p=0) == TAINTED, "nothing says it was never numbered"
    hass.settle()
    assert stored(hass)["lost"] is True
    assert begin(k, boot=NEW_BOOT) == NUMBERING


def _recovered_after_loss(hass, history):
    """Boot BOOT numbered, the store corrupted, BOOT tainted, NEW_BOOT recovered."""
    k = keeper(hass, history)
    begin(k)
    take(hass, k)
    hass.restart()
    hass.storage_corrupt = {STORAGE_KEY, MIRROR_KEY}
    k = keeper(hass, history)
    assert begin(k, p=1) == TAINTED
    assert begin(k, boot=NEW_BOOT) == NUMBERING
    return k


@pytest.mark.parametrize("channel", ["p", "l"])
@pytest.mark.parametrize("accepted", [False, True])
def test_a_recovered_board_keeps_its_block_across_restarts(channel, accepted):
    """Gustav's reproduction: boot A tainted, boot B recovered, number 1 issued
    (accepted or not), Home Assistant restarts, the board is still on boot B.
    The store still says lost (the loss is history), but B's block is not."""
    hass = Hass()
    history = History()
    k = _recovered_after_loss(hass, history)
    issued = {take(hass, k, channel=channel)}
    assert issued == {1}
    for _ in range(3):
        hass.settle()
        hass.restart()
        k = keeper(hass, history)
        c = max(issued) if accepted else 0
        args = {"p": c} if channel == "p" else {"lv": c}
        assert begin(k, boot=NEW_BOOT, **args) == NUMBERING
        n = take(hass, k, channel=channel)
        assert n not in issued, f"{n} handed out twice on boot B"
        issued.add(n)
    assert stored(hass)["lost"] is True, "the loss itself is never forgotten"


def test_a_new_loss_after_recovery_taints_the_recovered_boot_again():
    hass = Hass()
    history = History()
    k = _recovered_after_loss(hass, history)
    take(hass, k)
    hass.settle()
    hass.restart()
    hass.storage_corrupt = {STORAGE_KEY, MIRROR_KEY}
    k = keeper(hass, history)
    assert begin(k, boot=NEW_BOOT) == TAINTED, "its block was lost again"


def test_a_damaged_copy_after_recovery_taints_the_recovered_boot_again():
    hass = Hass()
    history = History()
    k = _recovered_after_loss(hass, history)
    take(hass, k)
    hass.settle()
    hass.restart()
    for key in (STORAGE_KEY, MIRROR_KEY):
        hass.storage_backend[key]["recovered"] = "1a"  # not a list: damaged
    k = keeper(hass, history)
    assert begin(k, boot=NEW_BOOT) == TAINTED


def test_accepting_lost_board_records_never_releases_a_tainted_boot():
    hass = Hass()
    history = History()
    k = keeper(hass, history)
    begin(k)
    take(hass, k)
    hass.restart()
    hass.storage_corrupt = {STORAGE_KEY, MIRROR_KEY}
    k = keeper(hass, history)
    begin(k, p=1)
    assert not hasattr(k, "accept"), "no user action can set a bound"


def test_an_unreadable_store_gives_no_numbers_until_it_is_read():
    hass = Hass()
    hass.storage_load_error = OSError("transient")
    k = keeper(hass)
    assert begin(k) == UNAVAILABLE
    hass.storage_load_error = None
    run(k.reload())
    assert begin(k) == NUMBERING


def test_a_store_that_becomes_unreadable_withdraws_numbering_at_once():
    hass = Hass()
    history = History()
    k = keeper(hass, history)
    begin(k)
    take(hass, k)
    hass.storage_load_error = OSError("transient")
    assert run(k.reload()) is False
    with pytest.raises(BoardTainted):
        k.take("1a", "p")
    assert begin(k) == UNAVAILABLE
    assert k.possibly_outstanding("1a", "p") is None
    hass.storage_load_error = None
    assert run(k.reload()) is True
    assert begin(k, p=1) == NUMBERING
    assert take(hass, k) == 65


def test_a_begin_overtaken_by_a_reload_numbers_nothing():
    """The directory mark is awaited; a reload in between replaces the
    allocator, so the begin that started before it must not number."""
    hass = Hass()
    history = History()
    k = keeper(hass, history)

    async def both():
        started = asyncio.ensure_future(k.begin("1a", BOOT, 0, 0))
        await asyncio.sleep(0)
        hass.storage_load_error = OSError("transient")
        await k.reload()
        return await started

    original = history.mark_sequenced

    async def slow_mark(key):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return await original(key)

    history.mark_sequenced = slow_mark
    assert run(both()) == UNAVAILABLE
    with pytest.raises(BoardTainted):
        k.take("1a", "p")


# --- the directory's mark must be durable before the first number ---------------------


def test_repeated_attempts_while_the_mark_cannot_be_saved_number_nothing():
    hass = Hass()
    history = History(fails=True)
    k = keeper(hass, history)
    for _ in range(3):
        assert begin(k) == UNAVAILABLE
        with pytest.raises(BoardTainted):
            k.take("1a", "p")
    assert history.marks == ["1a"] * 3, "asked again each time"


def test_a_board_rebooting_while_the_mark_cannot_be_saved_is_not_tainted():
    """No number went out, so its next boot is not suspect; it simply waits."""
    hass = Hass()
    history = History(fails=True)
    k = keeper(hass, history)
    assert begin(k) == UNAVAILABLE
    assert begin(k, boot=NEW_BOOT) == UNAVAILABLE
    history.fails = False
    assert begin(k, boot=NEW_BOOT) == NUMBERING
    assert take(hass, k) == 1


def test_a_restart_while_the_mark_cannot_be_saved_numbers_nothing():
    hass = Hass()
    history = History(fails=True)
    k = keeper(hass, history)
    assert begin(k) == UNAVAILABLE
    hass.restart()
    k = keeper(hass, history)
    assert begin(k) == UNAVAILABLE
    history.fails = False
    assert begin(k) == NUMBERING


def test_a_tainted_board_raises_a_repairs_issue_asking_for_a_restart():
    from homeassistant.helpers import issue_registry as ir

    hass = Hass()
    k = keeper(hass, History())
    begin(k, p=20)
    issues = {i for (d, i) in ir.async_get(hass).issues}
    assert "board_numbering_lost_1a" in issues
    begin(k, boot=NEW_BOOT)
    issues = {i for (d, i) in ir.async_get(hass).issues}
    assert "board_numbering_lost_1a" not in issues


# --- no number twice ------------------------------------------------------------------


BOARDS = ("1a", "1b", "r2")


class World:
    """Three boards, the allocator's two files, the directory, and everything
    that can go wrong with them, for the randomized tests below."""

    def __init__(self, seed):
        import random

        self.rng = random.Random(seed)
        self.hass = Hass()
        self.history = History()
        self.k = keeper(self.hass, self.history)
        self.boot = {b: self.rng.getrandbits(32) | 1 for b in BOARDS}
        self.status = {}
        #: (board, boot, channel) -> numbers handed out, and the highest taken.
        self.issued: dict[tuple[str, int, str], set[int]] = {}
        self.accepted: dict[tuple[str, int, str], int] = {}
        self.backup = None
        #: Numbers handed out before the last undetectable rollback.
        self.before_rollback: dict[tuple[str, int, str], set[int]] = {}
        self.reuses_after_rollback = 0

    def c(self, board, channel):
        return self.accepted.get((board, self.boot[board], channel), 0)

    def begin(self, board):
        self.status[board] = begin(
            self.k, board, self.boot[board], self.c(board, "p"), self.c(board, "l")
        )

    def take(self, board):
        channel = self.rng.choice("pl")
        try:
            n = self.k.take(board, channel)
        except AllocationPending:
            run(self.k.save())
            return
        except BoardTainted:
            assert self.status.get(board) != NUMBERING
            return
        assert self.status.get(board) == NUMBERING, "a number without permission"
        key = (board, self.boot[board], channel)
        got = self.issued.setdefault(key, set())
        if n in got:
            assert n in self.before_rollback.get(key, set()), f"{key}: {n} handed out twice"
            assert n > self.accepted.get(key, 0), f"{key}: {n} reused after the board took it"
            self.reuses_after_rollback += 1
        got.add(n)
        if self.rng.random() < 0.6:
            self.accepted[key] = max(self.accepted.get(key, 0), n)

    def restart(self):
        from homeassistant.core import CoreState

        self.hass.settle()
        self.hass.restart()
        self.hass.state = None
        if self.rng.random() < 0.2:
            self.hass.state = CoreState.not_running
        self.k = keeper(self.hass, self.history)
        self.status = {}
        for board in BOARDS:
            self.begin(board)

    def step(self, allow_rollback):
        from homeassistant.core import CoreState

        rng, hass = self.rng, self.hass
        board = rng.choice(BOARDS)
        action = rng.random()
        if action < 0.45:
            self.take(board)
        elif action < 0.5:
            run(self.k.save())
        elif action < 0.54:

            async def together():
                # A save, a begin and another save at once, interleaved by the
                # store's own awaits.
                other = rng.choice(BOARDS)
                c = self.c(other, "p"), self.c(other, "l")
                results = await asyncio.gather(
                    self.k.save(),
                    self.k.begin(other, self.boot[other], *c),
                    self.k.save(),
                )
                self.status[other] = results[1]

            run(together())
        elif action < 0.6:
            hass.storage_write_fails = rng.choice([None, None, True, {STORAGE_KEY}, {MIRROR_KEY}])
        elif action < 0.62:
            hass.state = CoreState.stopping if rng.random() < 0.5 else None
        elif action < 0.65:
            self.history.fails = rng.random() < 0.3
        elif action < 0.75:
            self.restart()
        elif action < 0.79:
            self.boot[board] = rng.getrandbits(32) | 1  # the board restarted
            self.begin(board)
        elif action < 0.81:
            self.begin(board)  # established again (a reconnect)
        elif action < 0.83:
            hass.storage_corrupt = set(rng.sample([STORAGE_KEY, MIRROR_KEY], rng.randint(1, 2)))
        elif action < 0.85:
            key = rng.choice([STORAGE_KEY, MIRROR_KEY])
            if key in hass.storage_backend:
                hass.storage_backend[key]["boards"] = "damaged"
        elif action < 0.87:
            for key in rng.sample([STORAGE_KEY, MIRROR_KEY], rng.randint(1, 2)):
                hass.storage_backend.pop(key, None)
        elif action < 0.9:
            hass.storage_load_error = OSError("transient")
            run(self.k.reload())
            for b in BOARDS:
                self.status[b] = UNAVAILABLE
            hass.storage_load_error = None
            if rng.random() < 0.5:
                run(self.k.reload())
                for b in BOARDS:
                    self.begin(b)
        elif action < 0.93:
            self.backup = {
                key: json_copy(value)
                for key, value in hass.storage_backend.items()
                if key in (STORAGE_KEY, MIRROR_KEY)
            }
        elif action < 0.96 and self.backup is not None:
            # One copy put back from the backup: the other is newer.
            key = rng.choice([STORAGE_KEY, MIRROR_KEY])
            if key in self.backup:
                hass.storage_backend[key] = json_copy(self.backup[key])
        elif allow_rollback and self.backup is not None:
            # Both copies put back from the backup: undetectable by the store.
            self.hass.settle()
            self.hass.restart()
            for key in (STORAGE_KEY, MIRROR_KEY):
                hass.storage_backend.pop(key, None)
                if key in self.backup:
                    hass.storage_backend[key] = json_copy(self.backup[key])
            self.before_rollback = {key: set(v) for key, v in self.issued.items()}
            self.restart()


def json_copy(value):
    import json

    return json.loads(json.dumps(value))


@pytest.mark.parametrize("seed", range(40))
def test_no_number_is_ever_handed_out_twice_for_a_boot(seed):
    """Restarts, failing and partial writes, shutdowns, corrupt, damaged,
    missing and one-sided restored copies, unreadable reads, board reboots,
    directory failures and concurrent saves, on three boards. No number is
    ever handed out twice for a board boot and channel."""
    world = World(seed)
    for board in BOARDS:
        world.begin(board)
    for _ in range(400):
        world.step(allow_rollback=False)
    assert world.reuses_after_rollback == 0


@pytest.mark.parametrize("seed", range(40))
def test_only_an_undetectable_rollback_reuses_numbers_and_never_taken_ones(seed):
    """With whole backups restored too, a number is handed out again only if
    both copies were rolled back past it and the board never took it: the gap
    board-enforced sessions close (5.5). Nothing the board took is reused."""
    world = World(seed)
    for board in BOARDS:
        world.begin(board)
    for _ in range(400):
        world.step(allow_rollback=True)


def test_the_randomized_runs_reach_every_state():
    """The runs above are only as good as what they reach; the rollback runs
    must actually show the gap they document."""
    statuses, taken, reuses = set(), 0, 0
    for seed in range(40):
        world = World(seed)
        for board in BOARDS:
            world.begin(board)
        for _ in range(400):
            world.step(allow_rollback=True)
            statuses |= set(world.status.values())
        taken += sum(len(v) for v in world.issued.values())
        reuses += world.reuses_after_rollback
    assert statuses == {NUMBERING, TAINTED, UNAVAILABLE}
    assert taken > 800
    assert reuses > 0, "no run reached an undetectable rollback reuse"


def test_the_restart_issue_has_text():
    import json
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "cellar_tracker"
    for name in ("strings.json", "translations/en.json"):
        issue = json.loads((root / name).read_text())["issues"]["board_numbering_lost"]
        assert "{board}" in issue["title"] and issue["description"]
