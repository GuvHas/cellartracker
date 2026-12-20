"""A rack whose boards are not installed yet (0.0.49).

The integration cannot tell an unpowered board from one that dropped off
Wi-Fi with its LEDs lit, so a rack of boards that are not there was reserved
at its maximum (rack 1, 63 A on Gustav's cellar, 2026-12-18) and every
increase on every rack waited for ever. The person says so instead: a rack
marked "boards not installed" reserves nothing and is sent nothing - unless a
reporting board places itself on it, which is proof it is there.
"""

from __future__ import annotations

import asyncio

import pytest
from test_board_directory import RACKS
from test_board_link import Cellar, add_older

from cellar_tracker import rack_installed
from cellar_tracker.board_link import board_accounting
from cellar_tracker.board_topology import Directory, RackStatus
from cellar_tracker.rack_installed import absent, set_installed


def cellar_without_rack_1():
    """Gustav's cellar: rack 2 on 0.0.48, 1A and 1B older and not connected."""
    cellar = Cellar(boards=("r2",))
    add_older(cellar, "1a", "unavailable")
    add_older(cellar, "1b", "unavailable", mac="AA:00:00:00:00:B2")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()
    return cellar


def test_boards_not_there_block_everything_until_marked():
    cellar = cellar_without_rack_1()
    reserved, _, _ = cellar.link.estimate()
    assert reserved > 14.0, "rack 1 held at its maximum"
    assert cellar.link.driver("Rack 1") == "events"


def test_a_rack_marked_not_installed_reserves_nothing_and_is_not_driven():
    cellar = cellar_without_rack_1()
    set_installed(cellar.hass, "Rack 1", False)
    cellar.hass.settle()
    link = cellar.link
    assert absent(cellar.hass) == frozenset({"rack 1"})
    assert "rack:rack 1" not in link.ctrl.board_keys()
    reserved, uncertain, unseen = link.estimate()
    assert reserved < 14.0 and unseen == 0.0
    assert "Rack 1" not in uncertain
    assert link.driver("Rack 1") == "not_installed"
    assert link.driver("Rack 2") == "boards"
    # Installed again: held at its maximum until its boards are heard from.
    set_installed(cellar.hass, "rack 1", True)
    cellar.hass.settle()
    assert "rack:rack 1" in link.ctrl.board_keys()
    assert link.estimate()[0] > 14.0


def test_uncovered_rows_of_a_rack_marked_not_installed_reserve_nothing():
    result = Directory(
        racks={"rack 1": RackStatus("rack 1", "unknown", frozenset(), frozenset(range(14)), ())}
    )
    both = board_accounting(result, RACKS)
    found = board_accounting(result, RACKS, frozenset({"rack 1"}))
    assert both.uncovered["rack 1"][1] == pytest.approx(14 * 74 * 61 / 1000)
    assert "rack 1" not in found.uncovered
    assert found.external_a == pytest.approx(both.external_a - 14 * 74 * 61 / 1000)


def test_a_reporting_board_on_a_rack_marked_not_installed_still_counts():
    """The switch stands in only for boards that are not there: a board that
    reports from the rack is, and draws what it draws."""
    cellar = Cellar(boards=("1a", "1b", "r2"))
    cellar.owned_all()
    set_installed(cellar.hass, "Rack 1", False)
    cellar.hass.settle()
    link = cellar.link
    assert link.driver("Rack 1") == "boards"
    assert sorted(link.ctrl.board_keys()) == sorted(
        k for k in link.ctrl.board_keys() if k.startswith("mac:")
    )
    assert len(link.ctrl.board_keys()) == 3


@pytest.mark.parametrize("location", ["Rack 1", "rack  1", "RACK 1"])
def test_marks_follow_the_location_key(location):
    cellar = cellar_without_rack_1()
    set_installed(cellar.hass, location, False)
    assert absent(cellar.hass) == frozenset({"rack 1"})


# --- the switch -------------------------------------------------------------


def switches():
    import asyncio

    from cellar_tracker.switch import RackBoardsInstalledSwitch, async_setup_entry
    from conftest import ConfigEntry, FakeCoordinator, ViewHass

    hass = ViewHass({})
    coordinator = FakeCoordinator(racks="Rack 1: 14x13\nRack 2: 7x7")
    entry = ConfigEntry(entry_id="e1", data={})
    entry.runtime_data = coordinator
    added: list = []
    asyncio.run(rack_installed.async_setup_installed(hass))
    asyncio.run(async_setup_entry(hass, entry, added.extend))
    found = [s for s in added if isinstance(s, RackBoardsInstalledSwitch)]
    for switch in found:
        switch.hass = hass
    return hass, found


def test_one_boards_installed_switch_per_rack_on_by_default():
    _, found = switches()
    assert [s.translation_placeholders for s in found] == [{"rack": "Rack 1"}, {"rack": "Rack 2"}]
    assert all(s.translation_key == "rack_boards_installed" for s in found)
    assert all(s.unique_id.startswith("e1_rack_boards_installed_rack_") for s in found)
    assert len({s.unique_id for s in found}) == 2
    assert all(s.is_on for s in found)
    assert all(s.entity_category == "config" for s in found)


def restart(hass):
    """Home Assistant restarts: memory gone, .storage kept."""
    for key in [k for k in hass.data if k.startswith("cellar_tracker_racks_not_installed")]:
        del hass.data[key]
    hass.later.clear()
    assert absent(hass) == frozenset()
    asyncio.run(rack_installed.async_setup_installed(hass))


def backend(hass):
    return hass.__dict__.setdefault("storage_backend", {})


def issues(hass):
    registry = getattr(hass, "issue_registry", None)
    return {} if registry is None else {i for d, i in registry.issues if d == "cellar_tracker"}


def retries(hass):
    return [t for t in hass.later if not t[2]]


def fire(timer):
    timer[2] = True
    asyncio.run(timer[1](None))


def test_turning_it_off_is_saved_to_both_copies_and_read_back_after_a_restart():
    hass, (rack1, rack2) = switches()
    asyncio.run(rack1.async_turn_off())
    assert not rack1.is_on and rack2.is_on
    assert absent(hass) == frozenset({"rack 1"})
    stored = backend(hass)
    primary = stored[rack_installed.STORAGE_KEY]
    assert primary["not_installed"] == ["rack 1"]
    assert stored[rack_installed.MIRROR_KEY] == primary
    restart(hass)
    assert absent(hass) == frozenset({"rack 1"})
    asyncio.run(rack1.async_turn_on())
    assert absent(hass) == frozenset() and rack1.is_on
    assert backend(hass)[rack_installed.STORAGE_KEY]["generation"] > primary["generation"]


def test_a_save_that_did_not_take_is_raised_in_repairs_and_retried():
    """Gustav, 2026-12-19: rack marked not installed, turned back on, the
    save fails silently, a restart brings back "not installed" and 0 A. Now
    the failure is seen (read back), shown in Repairs and retried."""
    hass, (rack1, _) = switches()
    asyncio.run(rack1.async_turn_off())
    hass.storage_write_fails = True
    asyncio.run(rack1.async_turn_on())
    assert rack1.is_on, "memory follows the switch at once"
    assert "rack_boards_not_saved" in issues(hass)
    (timer,) = retries(hass)
    assert timer[0] == rack_installed.SAVE_RETRY
    fire(timer)  # still failing: the wait doubles
    (timer,) = retries(hass)
    assert timer[0] == 2 * rack_installed.SAVE_RETRY
    assert "rack_boards_not_saved" in issues(hass)
    hass.storage_write_fails = False
    fire(timer)
    assert retries(hass) == []
    assert "rack_boards_not_saved" not in issues(hass)
    restart(hass)
    assert absent(hass) == frozenset(), "installed again after the restart"


def test_the_retry_wait_is_capped_and_resets_after_a_save():
    hass, (rack1, _) = switches()
    hass.storage_write_fails = True
    asyncio.run(rack1.async_turn_off())
    waits = []
    for _ in range(8):
        (timer,) = retries(hass)
        waits.append(timer[0])
        fire(timer)
    assert waits[:6] == [10, 20, 40, 80, 160, 300] and set(waits[6:]) == {300}
    hass.storage_write_fails = False
    fire(retries(hass)[0])
    hass.storage_write_fails = True
    asyncio.run(rack1.async_turn_on())
    assert retries(hass)[0][0] == rack_installed.SAVE_RETRY


def test_one_copy_failing_is_not_saved():
    hass, (rack1, _) = switches()
    hass.storage_write_fails = {rack_installed.MIRROR_KEY}
    asyncio.run(rack1.async_turn_off())
    assert "rack_boards_not_saved" in issues(hass)
    assert len(retries(hass)) == 1


def test_a_save_while_home_assistant_stops_is_not_called_saved():
    from homeassistant.core import CoreState

    hass, (rack1, _) = switches()
    hass.state = CoreState.stopping
    asyncio.run(rack1.async_turn_off())
    assert "rack_boards_not_saved" in issues(hass)


def test_quick_changes_end_with_the_last_one_saved():
    hass, (rack1, rack2) = switches()

    async def flip():
        await asyncio.gather(rack1.async_turn_off(), rack2.async_turn_off(), rack1.async_turn_on())

    asyncio.run(flip())
    assert absent(hass) == frozenset({"rack 2"})
    restart(hass)
    assert absent(hass) == frozenset({"rack 2"})


def test_unload_stops_the_retry_and_the_next_setup_saves():
    hass, (rack1, _) = switches()
    hass.storage_write_fails = True
    asyncio.run(rack1.async_turn_off())
    (timer,) = retries(hass)
    stop = asyncio.run(rack_installed.async_setup_installed(hass))
    stop()
    assert timer[2], "a reload or removal leaves no timer behind"
    hass.storage_write_fails = False
    asyncio.run(rack_installed.async_setup_installed(hass))
    assert "rack_boards_not_saved" not in issues(hass)
    restart(hass)
    assert absent(hass) == frozenset({"rack 1"})


@pytest.mark.parametrize(
    "stored",
    [
        {"generation": 1, "not_installed": "rack 1"},
        {"generation": 1, "not_installed": ["rack 1", 7]},
        {"not_installed": ["rack 1"]},
    ],
)
def test_a_damaged_file_marks_nothing_and_says_so(stored):
    from conftest import ViewHass

    hass = ViewHass({})
    backend(hass)[rack_installed.STORAGE_KEY] = stored
    asyncio.run(rack_installed.async_setup_installed(hass))
    assert absent(hass) == frozenset(), "every rack installed: reserved at its maximum"
    assert "rack_boards_lost" in issues(hass)


def test_a_corrupt_file_marks_nothing_and_says_so_until_the_next_save():
    hass, (rack1, _) = switches()
    asyncio.run(rack1.async_turn_off())
    hass.storage_corrupt = {rack_installed.STORAGE_KEY, rack_installed.MIRROR_KEY}
    restart(hass)
    assert absent(hass) == frozenset()
    assert "rack_boards_lost" in issues(hass)
    asyncio.run(rack1.async_turn_off())
    assert "rack_boards_lost" not in issues(hass)
    restart(hass)
    assert absent(hass) == frozenset({"rack 1"})


def test_a_good_mirror_survives_a_corrupt_primary():
    hass, (rack1, _) = switches()
    asyncio.run(rack1.async_turn_off())
    hass.storage_corrupt = {rack_installed.STORAGE_KEY}
    restart(hass)
    assert absent(hass) == frozenset({"rack 1"})
    assert "rack_boards_lost" not in issues(hass)


def test_an_unreadable_file_marks_nothing():
    from conftest import ViewHass

    hass = ViewHass({})
    hass.storage_load_error = OSError("disk")
    asyncio.run(rack_installed.async_setup_installed(hass))
    assert absent(hass) == frozenset()
    assert "rack_boards_lost" in issues(hass)


def test_a_first_installation_raises_nothing():
    from conftest import ViewHass

    hass = ViewHass({})
    asyncio.run(rack_installed.async_setup_installed(hass))
    assert absent(hass) == frozenset() and issues(hass) == set()


def test_the_dashboard_api_says_a_rack_has_no_boards_installed():
    from cellar_tracker.board_link import rack_boards

    cellar = cellar_without_rack_1()
    before = rack_boards(cellar.hass)["racks"]
    assert before["Rack 1"]["not_installed"] is False
    set_installed(cellar.hass, "Rack 1", False)
    cellar.hass.settle()
    racks = rack_boards(cellar.hass)["racks"]
    assert racks["Rack 1"] == {
        "boards": [],
        "uncovered_rows": "",
        "uncovered_a": 0.0,
        "not_installed": True,
    }
    assert racks["Rack 2"]["not_installed"] is False


@pytest.mark.parametrize("order", ["rack1-first", "rack2-first"])
def test_the_switch_holds_before_and_after_the_boards_are_discovered(order):
    """Gustav's review of PR 60 (Codex finding): with no board discovered
    yet the link drives nothing, and the rack was still counted. Now the
    switch holds before discovery and after, with either rack first."""
    from test_board_link import Cellar

    from cellar_tracker.rack_power import rack_driver

    cellar = Cellar(boards=())
    if order == "rack2-first":
        cellar.racks.reverse()
    set_installed(cellar.hass, "Rack 1", False)
    cellar.hass.settle()
    assert cellar.link.driver("Rack 1") is None, "no board known: the 0.0.47 path"
    assert rack_driver(cellar.hass, "Rack 1") == "not_installed"
    assert rack_driver(cellar.hass, "Rack 2") == "blueprint"
    # Rack 2's board and rack 1's older boards are discovered later.
    add_older(cellar, "1a", "unavailable")
    add_older(cellar, "1b", "unavailable", mac="AA:00:00:00:00:B2")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    link = cellar.link
    assert link.driver("Rack 1") == "not_installed"
    assert rack_driver(cellar.hass, "Rack 1") == "not_installed"
    assert "rack:rack 1" not in link.ctrl.board_keys()
    assert "rack:rack 2" in link.ctrl.board_keys(), "rack 2, with no board heard, at its max"
    assert link.estimate()[0] < 14 * 74 * 61 / 1000, "nothing of rack 1's 63 A"


# --- recovery (Gustav's re-review of PR 61) ---------------------------------


def stored(hass, key=None):
    return backend(hass).get(key or rack_installed.STORAGE_KEY)


def test_a_stale_mirror_is_repaired_at_setup_and_retried_until_it_lands():
    """P2-1: installed again, the primary took generation 2 and the mirror
    failed; a restart before the retry read generation 2 but never repaired
    the mirror, so losing the primary later brought back "not installed"."""
    hass, (rack1, _) = switches()
    asyncio.run(rack1.async_turn_off())  # both copies: generation 1
    hass.storage_write_fails = {rack_installed.MIRROR_KEY}
    asyncio.run(rack1.async_turn_on())  # primary 2, mirror still 1
    assert stored(hass)["not_installed"] == []
    assert stored(hass, rack_installed.MIRROR_KEY)["not_installed"] == ["rack 1"]
    restart(hass)  # before the retry; the mirror still fails
    assert absent(hass) == frozenset()
    assert "rack_boards_not_saved" in issues(hass), "the repair did not take: say so"
    (timer,) = retries(hass)
    hass.storage_write_fails = False
    fire(timer)
    assert "rack_boards_not_saved" not in issues(hass)
    assert stored(hass, rack_installed.MIRROR_KEY) == stored(hass)
    assert stored(hass, rack_installed.MIRROR_KEY)["not_installed"] == []
    del backend(hass)[rack_installed.STORAGE_KEY]  # the primary is lost
    restart(hass)
    assert absent(hass) == frozenset(), "installed: the mirror was repaired"


@pytest.mark.parametrize("gone", [rack_installed.STORAGE_KEY, rack_installed.MIRROR_KEY])
def test_a_missing_copy_is_written_again_at_setup(gone):
    hass, (rack1, _) = switches()
    asyncio.run(rack1.async_turn_off())
    del backend(hass)[gone]
    restart(hass)
    assert absent(hass) == frozenset({"rack 1"})
    assert stored(hass, gone)["not_installed"] == ["rack 1"]
    assert issues(hass) == set()


def gen15(hass):
    for key in (rack_installed.STORAGE_KEY, rack_installed.MIRROR_KEY):
        backend(hass)[key] = {"generation": 15, "not_installed": ["rack 1"]}


def test_a_reload_after_an_unreadable_store_never_overwrites_it():
    """P2-2: a read that failed fell back to every rack installed (right),
    then a reload wrote that as generation 1 over the readable files and
    cleared the warning, without anyone deciding anything."""
    from conftest import ViewHass

    hass = ViewHass({})
    gen15(hass)
    hass.storage_load_error = OSError("disk")
    stop = asyncio.run(rack_installed.async_setup_installed(hass))
    assert absent(hass) == frozenset(), "conservative: every rack installed"
    assert "rack_boards_lost" in issues(hass)
    hass.storage_load_error = None
    stop()
    asyncio.run(rack_installed.async_setup_installed(hass))  # a reload
    assert stored(hass)["generation"] == 15, "nothing written"
    assert stored(hass, rack_installed.MIRROR_KEY)["generation"] == 15
    assert absent(hass) == frozenset({"rack 1"}), "read again, recovered"
    assert issues(hass) == set(), "recovered, not acknowledged as lost"


def test_an_unreadable_store_is_read_again_until_it_can_be():
    from conftest import ViewHass

    hass = ViewHass({})
    gen15(hass)
    hass.storage_load_error = OSError("disk")
    asyncio.run(rack_installed.async_setup_installed(hass))
    waits = []
    for _ in range(2):
        (timer,) = retries(hass)
        waits.append(timer[0])
        fire(timer)
    assert waits == [10, 20]
    assert stored(hass)["generation"] == 15 and "rack_boards_lost" in issues(hass)
    hass.storage_load_error = None
    fire(retries(hass)[0])
    assert absent(hass) == frozenset({"rack 1"})
    assert stored(hass)["generation"] == 15 and issues(hass) == set()
    assert retries(hass) == []


def test_a_choice_made_while_the_store_is_unreadable_waits_and_then_wins():
    hass, (rack1, rack2) = switches()
    gen15(hass)
    for key in [k for k in hass.data if k.startswith("cellar_tracker_racks_not_installed")]:
        del hass.data[key]
    hass.storage_load_error = OSError("disk")
    asyncio.run(rack_installed.async_setup_installed(hass))
    asyncio.run(rack2.async_turn_off())
    asyncio.run(rack1.async_turn_off())
    asyncio.run(rack1.async_turn_on())  # rack 1: the person says installed
    assert absent(hass) == frozenset({"rack 2"})
    assert stored(hass)["generation"] == 15, "unread history is never written over"
    assert {"rack_boards_lost", "rack_boards_not_saved"} <= issues(hass)
    hass.storage_load_error = None
    fire(retries(hass)[0])
    assert absent(hass) == frozenset({"rack 2"}), "the choices made meanwhile win"
    assert stored(hass)["generation"] == 16
    assert stored(hass)["not_installed"] == ["rack 2"]
    assert stored(hass, rack_installed.MIRROR_KEY) == stored(hass)
    assert issues(hass) == set()


def test_a_damaged_store_is_not_written_over_or_acknowledged_by_a_reload():
    from conftest import ViewHass

    hass = ViewHass({})
    damaged = {"generation": 4, "not_installed": "rack 1"}
    for key in (rack_installed.STORAGE_KEY, rack_installed.MIRROR_KEY):
        backend(hass)[key] = dict(damaged)
    stop = asyncio.run(rack_installed.async_setup_installed(hass))
    stop()
    asyncio.run(rack_installed.async_setup_installed(hass))
    assert stored(hass) == damaged and stored(hass, rack_installed.MIRROR_KEY) == damaged
    assert "rack_boards_lost" in issues(hass), "only a choice the person saves clears it"


def test_nothing_is_written_before_the_store_has_been_read():
    from conftest import ViewHass

    hass = ViewHass({})
    gen15(hass)
    asyncio.run(rack_installed.async_store_installed(hass, "Rack 2", False))
    assert stored(hass)["generation"] == 15
    asyncio.run(rack_installed.async_setup_installed(hass))
    assert absent(hass) == frozenset({"rack 1", "rack 2"})
    assert stored(hass)["generation"] == 16


def test_a_choice_the_recovered_store_already_holds_clears_the_unsaved_warning():
    """Codex on 8d5e3c0: turned off while unreadable, and the store, once
    read, already says so: nothing to write, so the unsaved warning must
    go too."""
    hass, (rack1, _) = switches()
    gen15(hass)
    for key in [k for k in hass.data if k.startswith("cellar_tracker_racks_not_installed")]:
        del hass.data[key]
    hass.storage_load_error = OSError("disk")
    asyncio.run(rack_installed.async_setup_installed(hass))
    asyncio.run(rack1.async_turn_off())
    assert "rack_boards_not_saved" in issues(hass)
    hass.storage_load_error = None
    fire(retries(hass)[0])
    assert absent(hass) == frozenset({"rack 1"})
    assert stored(hass)["generation"] == 15, "already durable: nothing written"
    assert issues(hass) == set() and retries(hass) == []


@pytest.mark.parametrize("meanwhile", ["reload", "reload_and_choice"])
def test_a_reload_during_a_recovery_read_never_undoes_a_choice(meanwhile):
    """Gustav's re-review of 2516902: the read retry recovers while a reload
    reads too; the first applies the person's choice, the second, finishing
    later with the same old generation, brought back the stored value
    without it (rack 1 not installed, 0 A). Recovery is now serialized with
    writes and rechecked under the lock."""
    hass, (rack1, _) = switches()
    gen15(hass)
    for key in [k for k in hass.data if k.startswith("cellar_tracker_racks_not_installed")]:
        del hass.data[key]
    hass.storage_load_error = OSError("disk")
    asyncio.run(rack_installed.async_setup_installed(hass))
    asyncio.run(rack1.async_turn_off())
    asyncio.run(rack1.async_turn_on())  # the person: rack 1 IS installed
    assert absent(hass) == frozenset()
    hass.storage_load_error = None
    (timer,) = retries(hass)
    marks = hass.data["cellar_tracker_racks_not_installed"]
    mirror = marks.store._stores[1]
    read = mirror.async_load

    async def run():
        gate = asyncio.Event()
        paused = asyncio.Event()
        calls = 0

        async def gated():
            nonlocal calls
            calls += 1
            if calls == 1:
                paused.set()
                await gate.wait()
            return await read()

        mirror.async_load = gated
        timer[2] = True
        recovery = asyncio.ensure_future(timer[1](None))
        await paused.wait()  # the retry's mirror read is held
        reload = asyncio.ensure_future(rack_installed.async_setup_installed(hass))
        for _ in range(20):
            await asyncio.sleep(0)
        if meanwhile == "reload_and_choice":
            # Decided while the read is held: applied on top of what it finds.
            await rack1.async_turn_off()
        gate.set()
        await asyncio.gather(recovery, reload)

    asyncio.run(run())
    final = [] if meanwhile == "reload" else ["rack 1"]
    assert absent(hass) == frozenset(final), "the person's last choice stands"
    # Off again is what the store already held: nothing new to write.
    generation = 16 if meanwhile == "reload" else 15
    assert stored(hass) == {"generation": generation, "not_installed": final}
    assert stored(hass, rack_installed.MIRROR_KEY) == stored(hass)
    assert issues(hass) == set()
    restart(hass)
    assert absent(hass) == frozenset(final)


@pytest.mark.parametrize("step", ["read", "write"])
def test_an_unload_during_a_retry_schedules_no_more_retries(step):
    """Codex on 3ba9699: a retry already running when the entry unloads
    used to schedule the next one when it failed, so reads, writes and
    Repairs went on after removal. The next setup takes over."""
    hass, (rack1, _) = switches()
    gen15(hass)
    marks = hass.data["cellar_tracker_racks_not_installed"]
    if step == "read":
        for key in [k for k in hass.data if k.startswith("cellar_tracker_racks_not_installed")]:
            del hass.data[key]
        hass.storage_load_error = OSError("disk")
        stop = asyncio.run(rack_installed.async_setup_installed(hass))
        marks = hass.data["cellar_tracker_racks_not_installed"]
        held = marks.store._stores[0]
    else:
        stop = asyncio.run(rack_installed.async_setup_installed(hass))
        hass.storage_write_fails = True
        asyncio.run(rack1.async_turn_off())
        held = marks.store._readers[0]
    (timer,) = retries(hass)
    real = held.async_load

    async def run():
        gate = asyncio.Event()
        paused = asyncio.Event()

        async def gated():
            paused.set()
            await gate.wait()
            return await real()

        held.async_load = gated
        timer[2] = True
        retry = asyncio.ensure_future(timer[1](None))
        await paused.wait()
        stop()  # the entry unloads while the retry waits on storage
        gate.set()
        await retry

    asyncio.run(run())
    held.async_load = real
    assert retries(hass) == [], "nothing scheduled after the unload"
    hass.storage_load_error = None
    hass.storage_write_fails = False
    asyncio.run(rack_installed.async_setup_installed(hass))  # set up again
    assert absent(hass) == frozenset({"rack 1"})
    assert issues(hass) == set()
