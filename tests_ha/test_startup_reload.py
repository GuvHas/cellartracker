"""Scenarios 1-4 and 19: startup, late ESPHome, restart, reload, 0.0.47 storage."""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant_custom_component.common import async_test_home_assistant

from conftest import KEY, add_board, add_entities, issues, link, setup_cellar
from custom_components.cellar_tracker.board_directory import SIGNAL_BOARDS
from custom_components.cellar_tracker.const import DOMAIN

ALL = ("1a", "1b", "r2")


def delivery_entities(hass, entry):
    return sorted(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if "_delivery_" in e.unique_id
    )


async def test_1_startup_with_three_0048_boards(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(20)
    ln = link(hass)
    for short, board in boards.items():
        calls = board.v2_calls()
        assert calls[:2] == ["probe_v2", "open_v2"], (short, calls)
        assert ln.ctrl.session_owned(board.key), short
        assert hass.states.get(f"sensor.{board.spec.name}_delivery").state == "confirmed"
    assert ln.driver("Rack 1") == "boards" and ln.driver("Rack 2") == "boards"
    assert len(delivery_entities(hass, entry)) == 3
    reserved, uncertain, unseen = ln.estimate()
    assert reserved <= 14.0 and uncertain == [] and unseen == 0.0
    assert issues(hass) == []


async def test_2_esphome_connects_after_cellartracker(hass, advance):
    # The devices exist (registry restored), the entities and actions not yet.
    boards = {s: add_board(hass, s, entities=False, actions=False) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(10)
    assert all(b.calls == [] for b in boards.values()), "nothing before a report"
    # ESPHome connects to each board: entities, then actions, then states.
    for board in boards.values():
        add_entities(board, state=False)
        board.register_actions()
    await hass.async_block_till_done()
    for board in boards.values():
        assert board.calls == [], "nothing before a fresh report"
        board.publish()
    await advance(20)
    ln = link(hass)
    assert all(ln.ctrl.session_owned(b.key) for b in boards.values())
    assert ln.driver("Rack 1") == "boards"
    assert len(delivery_entities(hass, entry)) == 3, "picked up once, without a reload"
    assert hass.config_entries.async_get_entry(entry.entry_id).state is ConfigEntryState.LOADED


# The second instance's entity registry starts a daily cleanup timer that some
# releases of the plugin (2024.11's, 2026.10's) leave on the shared loop after
# it stops: a harness artifact, reported as a warning instead of a failure.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_3_restart_on_the_same_storage(hass, hass_storage, advance):
    """Home Assistant stopped and started again over the same storage.

    The second run is a new Home Assistant instance. Its registries start
    empty (the test harness never loads registries from storage), so ESPHome
    registers the boards again under new device ids: the directory must find
    them by MAC from what it stored.
    """
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(20)
    first = link(hass)
    sessions = {s: first.ctrl.sessions.owned(b.key) for s, b in boards.items()}
    assert all(sessions.values())
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    stored = hass_storage["cellar_tracker.boards"]["data"]["boards"]
    assert sorted(stored) == sorted(KEY.values())

    async with async_test_home_assistant() as hass2:
        from homeassistant import loader

        hass2.data.pop(loader.DATA_CUSTOM_COMPONENTS)
        again = {s: add_board(hass2, s) for s in ALL}
        for short, board in again.items():
            board.model = boards[short].model  # the same physical board, same boot
            board.publish()
        entry2 = await setup_cellar(hass2)
        await advance(20, on=hass2)
        ln = link(hass2)
        for short, board in again.items():
            owned = ln.ctrl.sessions.owned(board.key)
            assert owned is not None, short
            assert owned[1] > sessions[short][1], "a new session on the same boot"
        assert sorted(ln.ctrl.board_keys()) == sorted(KEY.values())
        assert issues(hass2) == []
        assert await hass2.config_entries.async_unload(entry2.entry_id)
        await hass2.async_block_till_done()


async def test_4_reload_three_times(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(20)
    first = link(hass)
    links = [first]
    listeners = hass.bus.async_listeners()
    for _ in range(3):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        links.append(link(hass))
        await advance(20)
    ln = link(hass)
    assert len({id(x) for x in links}) == 4 and links[-1] is ln
    assert first.closed and ln is not first and not ln.closed
    assert hass.bus.async_listeners() == listeners, "one set of listeners"
    assert len(delivery_entities(hass, entry)) == 3
    assert all(ln.ctrl.session_owned(b.key) for b in boards.values())
    # The old link sends nothing after unload, whatever it is told.
    made = {s: len(b.calls) for s, b in boards.items()}
    first.send_due(first.clock() + 100)
    async_dispatcher_send(hass, SIGNAL_BOARDS)
    await hass.async_block_till_done()
    assert first.dispatch is not None and first.dispatch.closed
    await advance(5)
    assert ln.ctrl.session_owned(boards["r2"].key)
    assert {s: len(b.calls) for s, b in boards.items()} == made, "steady: nothing new"
    assert issues(hass) == []
    # One tick timer: the active link ticks once a second, the three it
    # replaced never again, and nothing is called while steady.
    ticks = [x._ticks for x in links]
    made = {s: len(b.calls) for s, b in boards.items()}
    await advance(10)
    assert [x._ticks - t for x, t in zip(links, ticks, strict=True)] == [0, 0, 0, 10]
    assert {s: len(b.calls) for s, b in boards.items()} == made
    assert hass.bus.async_listeners().get(EVENT_STATE_CHANGED) == listeners.get(EVENT_STATE_CHANGED)


async def test_4_reload_while_a_call_is_in_flight(hass, advance):
    """A slow board holds a call when the entry reloads: the old link's queue
    is dropped, its late answer changes nothing, and the new link owns the
    board afresh."""
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(20)
    first = link(hass)
    r2 = boards["r2"]
    r2.gate = asyncio.Event()

    async def settle():
        # Not async_block_till_done: it would wait for the held call.
        for _ in range(20):
            await asyncio.sleep(0)

    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.cellartracker_rack_2_brightness", "value": 40}, blocking=False,
    )  # fmt: skip
    await settle()
    assert r2.calls[-1][0] == "levels_v2", "held by the board"
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.cellartracker_rack_2_brightness", "value": 60}, blocking=False,
    )  # fmt: skip
    await settle()
    held = len(r2.calls)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await settle()
    assert first.closed
    r2.gate.set()  # the board answers the old call at last
    r2.gate = None
    await advance(30)
    ln = link(hass)
    assert ln is not first and ln.ctrl.session_owned(r2.key)
    old_calls = [a for a, _ in r2.calls[held:]]
    assert old_calls[:2] == ["probe_v2", "open_v2"], "only the new link calls, from a probe"
    assert r2.model.levels.level == 60, "the newest brightness, from the new link"
    assert hass.states.get("sensor.winerack2led_delivery").state == "confirmed"
    assert issues(hass) == []


async def test_19_storage_from_0047(hass, hass_storage, advance):
    """0.0.47 never wrote a board directory: a first installation of it."""
    hass_storage["cellar_tracker.rack_lighting"] = {
        "version": 1,
        "minor_version": 1,
        "key": "cellar_tracker.rack_lighting",
        "data": {},
    }
    assert "cellar_tracker.boards" not in hass_storage
    boards = {s: add_board(hass, s) for s in ALL}
    await setup_cellar(hass)
    await advance(20)
    assert sorted(hass_storage["cellar_tracker.boards"]["data"]["boards"]) == sorted(KEY.values())
    assert sorted(hass_storage["cellar_tracker.boards_mirror"]["data"]["boards"]) == sorted(
        KEY.values()
    )
    assert all(link(hass).ctrl.session_owned(b.key) for b in boards.values())
    assert issues(hass) == []
    assert DOMAIN in hass.config.components


#: What 0.0.47's rack_settings.async_store_lighting wrote (version 1, keyed by
#: the rack's location_key).
LIGHTING_0047 = {
    "version": 1,
    "minor_version": 1,
    "key": "cellar_tracker.rack_lighting",
    "data": {
        "rack 1": {"brightness": 65, "locator_brightness": 80, "style": "colours"},
        "rack 2": {"brightness": 25, "locator_brightness": 40, "style": "ambient"},
    },
}
WANTED = {"Rack 1": (65, 80, "colours"), "Rack 2": (25, 40, "ambient")}


async def test_19_populated_0047_lighting_settings_survive_the_upgrade(
    hass, hass_storage, advance, hass_client, hass_read_only_access_token
):
    """Brightness, locator brightness and style from 0.0.47 are back before
    the first picture, survive a reload and reach the dashboard (review of
    18d26a5, P3-1)."""
    hass_storage["cellar_tracker.rack_lighting"] = LIGHTING_0047
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(20)

    def first_paint(board):
        return next(d for a, d in board.calls if a in ("paint_v2", "locate_v2"))

    # The very first picture each board was given already has the settings:
    # nothing was painted at defaults first.
    for short, board in boards.items():
        level, locate, style = WANTED[board.spec.location]
        paint = first_paint(board)
        assert (paint["level"], paint["locate_level"]) == (level, locate), short
        sent = [d for a, d in board.calls if "level" in d]
        assert all((d["level"], d["locate_level"]) == (level, locate) for d in sent), (
            "never sent at defaults, before or after"
        )
        lit = set(paint["grid"]) - {"."}
        assert lit, short
        assert (lit == {"W"}) == (style == "ambient"), (short, lit)

    async def dashboard():
        client = await hass_client(hass_read_only_access_token)
        response = await client.get("/api/cellartracker/lighting")
        assert response.status == 200
        return {
            r["location"]: (r["brightness"], r["locator_brightness"], r["style"])
            for r in (await response.json())["racks"]
        }

    def entities():
        return {
            loc: (
                float(hass.states.get(f"number.cellartracker_{slug}_brightness").state),
                float(hass.states.get(f"number.cellartracker_{slug}_locator_brightness").state),
            )
            for loc, slug in (("Rack 1", "rack_1"), ("Rack 2", "rack_2"))
        }

    expected_entities = {loc: (float(b), float(lb)) for loc, (b, lb, _) in WANTED.items()}
    assert await dashboard() == WANTED
    assert entities() == expected_entities
    for board in boards.values():
        level, locate, _ = WANTED[board.spec.location]
        assert (board.model.levels.level, board.model.levels.locate) == (level, locate)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await advance(20)
    assert await dashboard() == WANTED
    assert entities() == expected_entities
    for board in boards.values():
        level, locate, _ = WANTED[board.spec.location]
        assert (board.model.levels.level, board.model.levels.locate) == (level, locate)
        sent = [d for a, d in board.calls if "level" in d]
        assert all((d["level"], d["locate_level"]) == (level, locate) for d in sent)
    assert hass_storage["cellar_tracker.rack_lighting"]["data"] == LIGHTING_0047["data"]
    assert issues(hass) == []
