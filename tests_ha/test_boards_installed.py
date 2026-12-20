"""Scenario 22: rack 1's boards not installed yet (0.0.49).

Gustav's cellar on 2026-12-18: rack 2 on 0.0.48, 1A and 1B known to Home
Assistant from earlier firmware but not connected. Rack 1 was held at its
maximum and rack 2 waited for power for ever. Rack 1's Boards installed
switch turned off frees it; on again, rack 1 is held as before.
"""

from __future__ import annotations

import pytest
from homeassistant.core import Event, callback

from conftest import RACKS, add_board, issues, link, setup_cellar

SWITCH = "switch.cellartracker_rack_1_boards_installed"
#: Either rack first in the LED racks option (Gustav's review of PR 60).
ORDERS = pytest.mark.parametrize(
    "racks", [RACKS, "\n".join(reversed(RACKS.splitlines()))], ids=["rack1-first", "rack2-first"]
)


@ORDERS
async def test_22_a_rack_without_its_boards(hass, advance, hass_storage, racks):
    r2 = add_board(hass, "r2")
    older = [add_board(hass, s, version="0.0.47") for s in ("1a", "1b")]
    for board in older:
        board.unavailable()
    await setup_cellar(hass, options={"racks": racks})
    await advance(20)
    ln = link(hass)
    assert ln.driver("Rack 1") == "events"
    assert ln.estimate()[0] > 14.0, "rack 1 held at its maximum"
    await hass.services.async_call(
        "cellar_tracker", "locate_bottle",
        {"location": "Rack 2", "bin": "B2", "seconds": 0}, blocking=True,
    )  # fmt: skip
    await advance(10)
    assert r2.model.locator is None, "the locator waits for power"
    assert hass.states.get(SWITCH).state == "on"

    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    await advance(10)
    assert ln.driver("Rack 1") == "not_installed"
    assert hass.states.get("sensor.cellartracker_rack_1_grid").attributes["driver"] == (
        "not_installed"
    )
    reserved, uncertain, unseen = ln.estimate()
    assert reserved < 14.0 and "Rack 1" not in uncertain and unseen == 0.0
    assert r2.model.locator is not None and r2.model.locator.key()[0] == "B2"
    assert hass.states.get("sensor.winerack2led_delivery").state == "confirmed"
    assert all(b.calls == [] for b in older), "nothing sent to rack 1"
    assert issues(hass, "rack_sends_unconfirmed") == []
    # Saved to both copies, read back: nothing in Repairs (0.0.49 review).
    for key in ("cellar_tracker.rack_boards", "cellar_tracker.rack_boards_mirror"):
        assert hass_storage[key]["data"]["not_installed"] == ["rack 1"]
    assert issues(hass, "rack_boards") == []

    # On again: rack 1 is held at its maximum until its boards are heard from.
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await advance(5)
    assert ln.driver("Rack 1") == "events"
    assert ln.estimate()[0] > 14.0


@ORDERS
async def test_22b_the_switch_holds_before_the_boards_are_discovered(hass, advance, racks):
    """The Codex finding on PR 60: with no rack board known yet (the 0.0.47
    path, the paint blueprint sends), the switch must already leave rack 1
    out, and keep it out once its older boards are discovered."""
    painted: list[str] = []

    @callback
    def _painted(event: Event) -> None:
        painted.append(event.data.get("location"))

    hass.bus.async_listen("cellartracker_rack_paint", _painted)
    await setup_cellar(hass, options={"racks": racks})
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    await advance(5)
    grid = "sensor.cellartracker_rack_{}_grid"
    assert hass.states.get(grid.format(1)).attributes["driver"] == "not_installed"
    assert hass.states.get(grid.format(2)).attributes["driver"] == "blueprint"
    painted.clear()
    await hass.services.async_call("cellar_tracker", "show_overview", {}, blocking=True)
    await advance(5)
    assert painted and set(painted) == {"Rack 2"}, painted

    r2 = add_board(hass, "r2")
    older = [add_board(hass, s, version="0.0.47") for s in ("1a", "1b")]
    for board in older:
        board.unavailable()
    await advance(20)
    ln = link(hass)
    assert ln.driver("Rack 1") == "not_installed"
    assert ln.driver("Rack 2") == "boards"
    assert ln.estimate()[0] < 14.0
    assert all(b.calls == [] for b in older)
    assert r2.calls, "rack 2's board is sent to"
