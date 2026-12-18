"""VerifiedStore: a write counts only when both copies read it back (0.0.48).

Home Assistant's Store swallows WriteError and SerializationError and turns a
corrupt file into None (see board_store's module doc); the fake Store in
conftest behaves the same way.
"""

from __future__ import annotations

import asyncio
import types

from cellar_tracker.board_store import VerifiedStore


def make():
    hass = types.SimpleNamespace(storage_backend={}, issue_registry=None)
    return hass, VerifiedStore(hass, 1, "k", "k_mirror")


def parse(payload):
    value = payload.get("v")
    return value, isinstance(value, int)


def load(store):
    return asyncio.run(store.load(parse))


def test_a_first_installation_is_not_lost():
    _, store = make()
    loaded = load(store)
    assert (loaded.value, loaded.lost, loaded.restore) == (None, False, False)


def test_a_write_is_durable_only_when_both_copies_read_it_back():
    hass, store = make()
    hass.storage_write_fails = {"k_mirror"}
    assert asyncio.run(store.save({"generation": 1, "v": 1})) is False
    hass.storage_write_fails = None
    assert asyncio.run(store.save({"generation": 2, "v": 2})) is True
    assert hass.storage_backend["k"] == hass.storage_backend["k_mirror"]


def test_the_newest_valid_copy_wins_and_the_other_is_restored():
    hass, store = make()
    hass.storage_backend.update(k={"generation": 3, "v": 3}, k_mirror={"generation": 4, "v": 4})
    loaded = load(store)
    assert (loaded.value, loaded.generation, loaded.lost, loaded.restore) == (4, 4, False, True)


def test_a_corrupt_copy_with_nothing_else_is_lost():
    hass, store = make()
    hass.storage_backend["k"] = {"generation": 3, "v": 3}
    hass.storage_corrupt = {"k"}
    loaded = load(store)
    assert loaded.lost and loaded.reason == "corrupt"


def test_a_damaged_copy_is_lost_but_salvaged():
    hass, store = make()
    hass.storage_backend["k"] = {"generation": 5, "v": "x"}
    loaded = load(store)
    assert (loaded.value, loaded.lost, loaded.reason) == ("x", True, "damaged")
    assert loaded.generation == 5


def test_a_newer_damaged_copy_makes_the_older_valid_one_lost():
    """A newer generation that cannot be read whole may hold boards the
    older valid copy never saw: the history is lost, not complete (PR #59
    Codex review). Its readable records are kept, as for any damaged copy."""
    hass, store = make()
    hass.storage_backend.update(k={"generation": 2, "v": "x"}, k_mirror={"generation": 1, "v": 1})
    loaded = load(store)
    assert (loaded.value, loaded.generation, loaded.lost, loaded.restore) == ("x", 2, True, True)
    assert loaded.reason == "damaged"


def test_an_older_or_equal_damaged_copy_leaves_the_valid_one_complete():
    for damaged in (1, 2):
        hass, store = make()
        hass.storage_backend.update(
            k={"generation": damaged, "v": "x"}, k_mirror={"generation": 2, "v": 2}
        )
        loaded = load(store)
        assert (loaded.value, loaded.lost, loaded.restore) == (2, False, True)


def test_a_recorded_loss_stays_lost():
    hass, store = make()
    payload = {"generation": 6, "v": 6, "lost": True}
    hass.storage_backend.update(k=payload, k_mirror=payload)
    assert load(store).lost


# --- Home Assistant shutting down (e28c90b review) ------------------------------


def test_a_write_queued_for_the_final_write_is_not_acknowledged():
    """While stopping, async_save only keeps the data in the Store instance and
    that instance's async_load returns it: reading it back proves nothing."""
    from homeassistant.core import CoreState

    hass, store = make()
    hass.state = CoreState.stopping
    assert asyncio.run(store.save({"generation": 1, "v": 1})) is False
    assert hass.storage_backend == {}


def test_shutdown_starting_between_the_two_copies_is_not_acknowledged():
    from homeassistant.core import CoreState

    hass, store = make()

    def stop_after_primary(key):
        if key == "k":
            hass.state = CoreState.stopping

    hass.storage_on_save = stop_after_primary
    assert asyncio.run(store.save({"generation": 1, "v": 1})) is False
    assert "k_mirror" not in hass.storage_backend


def test_the_final_write_state_writes_and_is_acknowledged():
    from homeassistant.core import CoreState

    hass, store = make()
    hass.state = CoreState.final_write
    assert asyncio.run(store.save({"generation": 1, "v": 1})) is True


def test_shutdown_starting_during_the_last_verification_read_is_not_acknowledged():
    from homeassistant.core import CoreState

    hass, store = make()
    reads = []

    def stop_on_mirror_read(key):
        reads.append(key)
        if key == "k_mirror":
            hass.state = CoreState.stopping

    hass.storage_on_load = stop_on_mirror_read
    assert asyncio.run(store.save({"generation": 1, "v": 1})) is False
    assert reads == ["k", "k_mirror"]
