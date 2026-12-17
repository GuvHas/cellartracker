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


class History:
    """The board directory's side: was this board ever numbered?"""

    def __init__(self, sequenced=None, *, fails=False):
        self.flags = dict(sequenced or {})
        self.fails = fails
        self.marks = []

    def sequenced(self, key):
        return self.flags.get(key, False)

    async def mark_sequenced(self, key):
        self.marks.append(key)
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
            asyncio.run(self.tasks.pop(0))

    def restart(self):
        """A new Home Assistant run: same files, nothing in memory."""
        for coro in self.tasks:
            coro.close()
        self.tasks, self.later, self.data = [], [], {}


def keeper(hass, history=None):
    return asyncio.run(async_setup_sequences(hass, history or History()))


def begin(k, key="1a", boot=BOOT, p=0, lv=0):
    return asyncio.run(k.begin(key, boot, p, lv))


def take(hass, k, key="1a", channel="p"):
    """A number, saving the block first if it is not durable yet."""
    try:
        return k.take(key, channel)
    except AllocationPending:
        asyncio.run(k.save())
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
    assert asyncio.run(k.save()) is True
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
    assert asyncio.run(k.save()) is False
    with pytest.raises(AllocationPending):
        k.take("1a", "p")


def test_no_block_is_acknowledged_while_home_assistant_stops():
    from homeassistant.core import CoreState

    hass = Hass()
    k = keeper(hass)
    begin(k)
    hass.state = CoreState.stopping
    assert asyncio.run(k.save()) is False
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


def test_a_rollback_the_board_cannot_show_resumes_above_the_restored_block():
    """c 40 is under the restored top: commands numbered after the backup and
    never accepted were sent by a Home Assistant process that has since
    stopped, so none can still arrive (5.2, assumption A)."""
    hass, history, accepted = _rolled_back(accepted=40)
    k = keeper(hass, history)
    assert begin(k, p=accepted) == NUMBERING
    assert take(hass, k) == 65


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
    asyncio.run(k.reload())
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


@pytest.mark.parametrize("seed", range(20))
def test_no_number_is_ever_handed_out_twice_for_a_boot(seed):
    """Random restarts, failing writes, shutdowns and boot changes."""
    import random

    from homeassistant.core import CoreState

    rng = random.Random(seed)
    hass = Hass()
    history = History()
    k = keeper(hass, history)
    boots = [BOOT]
    accepted: dict[tuple[int, str], int] = {}
    issued: dict[tuple[int, str], set[int]] = {}
    status = begin(k, boot=boots[-1])
    for _ in range(300):
        action = rng.random()
        boot = boots[-1]
        if action < 0.6 and status == NUMBERING:
            channel = rng.choice("pl")
            try:
                n = k.take("1a", channel)
            except AllocationPending:
                asyncio.run(k.save())
                hass.settle()
                continue
            got = issued.setdefault((boot, channel), set())
            assert n not in got, f"{n} reused on {channel}"
            got.add(n)
            if rng.random() < 0.7:
                accepted[(boot, channel)] = max(accepted.get((boot, channel), 0), n)
        elif action < 0.7:
            hass.storage_write_fails = rng.random() < 0.5 or None
        elif action < 0.75:
            hass.state = CoreState.stopping if rng.random() < 0.5 else None
        elif action < 0.9:
            hass.restart()
            hass.state = None
            k = keeper(hass, history)
            status = begin(
                k,
                boot=boot,
                p=accepted.get((boot, "p"), 0),
                lv=accepted.get((boot, "l"), 0),
            )
        else:
            boots.append(rng.getrandbits(31) | 1)
            status = begin(k, boot=boots[-1])


def test_the_restart_issue_has_text():
    import json
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "cellar_tracker"
    for name in ("strings.json", "translations/en.json"):
        issue = json.loads((root / name).read_text())["issues"]["board_numbering_lost"]
        assert "{board}" in issue["title"] and issue["description"]
