"""Scenarios 10-14: the Repairs lifecycle in Home Assistant's issue registry."""

from __future__ import annotations

import pytest

from conftest import add_board, full_cellar, issues, link, setup_cellar

ALL = ("1a", "1b", "r2")
BRIGHTNESS = "number.cellartracker_rack_2_brightness"


async def set_brightness(hass, value):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": BRIGHTNESS, "value": value}, blocking=True
    )


async def owned(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(20)
    assert all(link(hass).ctrl.session_owned(b.key) for b in boards.values())
    return boards, entry


async def test_10_lost_command(hass, advance):
    boards, _ = await owned(hass, advance)
    r2 = boards["r2"]
    r2.silent = True  # takes its calls; its reports never arrive
    r2.calls.clear()
    await set_brightness(hass, 40)
    await hass.async_block_till_done()
    assert r2.v2_calls() == ["levels_v2"], "called at once"
    await advance(59)
    assert issues(hass, "board_unconfirmed") == []
    assert len(r2.v2_calls()) > 1, "retried meanwhile"
    await advance(2)
    assert issues(hass, "board_unconfirmed") == ["board_unconfirmed"]
    state = hass.states.get("sensor.winerack2led_delivery")
    assert state.state == "pending", "unconfirmed is for legacy actions (spec 7)"
    assert state.attributes["pending_reason"] == "awaiting_report"
    r2.silent = False
    await advance(65)  # the next retry, after its back-off
    assert hass.states.get("sensor.winerack2led_delivery").state == "confirmed"
    assert issues(hass, "board_unconfirmed") == []
    assert r2.model.levels.level == 40


async def test_11_missing_action_then_restored(hass, advance):
    boards, _ = await owned(hass, advance)
    r2 = boards["r2"]
    r2.remove_action("levels_v2")  # e.g. a board flashed without it
    await set_brightness(hass, 40)
    await advance(59)
    assert issues(hass, "board_unconfirmed") == []
    state = hass.states.get("sensor.winerack2led_delivery")
    assert state.attributes["pending_reason"] == "dispatch_failed"
    assert state.attributes["last_failure_reason"] == "no_action"
    assert state.attributes["failed"] >= 1
    await advance(2)
    assert issues(hass, "board_unconfirmed") == ["board_unconfirmed"]
    r2.register_actions(("levels_v2",))
    await advance(65)
    assert hass.states.get("sensor.winerack2led_delivery").state == "confirmed"
    assert r2.model.levels.level == 40
    assert issues(hass, "board_unconfirmed") == []


@pytest.mark.parametrize("cellar_payload", [full_cellar()], ids=["full cellar"])
async def test_12_waiting_for_power_for_ten_minutes_raises_nothing(hass, advance):
    # 1B's entity has no state: it never reported, so it is held outside the
    # controller at the largest board's maximum, and the racks wait for power.
    boards = {s: add_board(hass, s, state=(s != "1b")) for s in ALL}
    await setup_cellar(hass, options={"power_budget": 3.0})
    await advance(30)
    ln = link(hass)
    for short in ("1a", "r2"):
        assert ln.ctrl.health(boards[short].key, ln.clock())["pending_reason"] == "power_budget"
    await advance(600, step=5)
    for short in ("1a", "r2"):
        health = ln.ctrl.health(boards[short].key, ln.clock())
        assert health["pending_reason"] == "power_budget"
        assert health["failing_since"] is None
    assert issues(hass, "board_unconfirmed") == []
    assert issues(hass, "rack_sends_unconfirmed") == []
    assert issues(hass, "board_outside_actions") == []


async def test_13_outside_action_on_a_0048_board(hass, advance):
    boards, _ = await owned(hass, advance)
    r2 = boards["r2"]
    await hass.services.async_call(
        "esphome", "winerack2led_light_rack", {"grid": "." * 49}, blocking=True
    )
    await advance(2)
    assert issues(hass, "board_outside_actions") == ["board_outside_actions"]
    assert hass.states.get("sensor.winerack2led_delivery").attributes["outside_actions"] == 1
    await advance(30)
    assert r2.model.grid != "." * 49, "the controller's picture restored"
    await advance(560, step=5)
    assert issues(hass, "board_outside_actions") == ["board_outside_actions"]
    await advance(20, step=5)
    assert issues(hass, "board_outside_actions") == [], "cleared after 10 quiet minutes"


async def test_14_unload_removes_every_issue(hass, advance):
    boards, entry = await owned(hass, advance)
    boards["r2"].silent = True
    await set_brightness(hass, 40)
    await hass.services.async_call(
        "esphome", "winerack1aled_light_rack", {"grid": "." * 182}, blocking=True
    )
    boards["1b"].unavailable()
    await advance(65)
    assert "board_unconfirmed" in issues(hass)
    assert "board_outside_actions" in issues(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert issues(hass) == []
    # And nothing comes back while unloaded.
    await advance(120, step=5)
    assert issues(hass) == []
