"""Scenarios 5-9: entity registration, renames, unavailable, reboots."""

from __future__ import annotations

from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from conftest import add_board, issues, link, setup_cellar
from custom_components.cellar_tracker.board_link import rack_boards

ALL = ("1a", "1b", "r2")


def delivery(hass, board):
    return hass.states.get(f"sensor.{board.spec.name}_delivery")


def chips(hass):
    return {
        chip["id"]: chip["label"]
        for rack in rack_boards(hass)["racks"].values()
        for chip in rack["boards"]
    }


async def test_5_delivery_entities_on_the_esphome_devices(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(20)
    registry = er.async_get(hass)
    for board in boards.values():
        entity = registry.async_get(f"sensor.{board.spec.name}_delivery")
        assert entity is not None
        assert entity.device_id == board.device_id, "on the board's own ESPHome device"
        assert entity.unique_id == f"{entry.entry_id}_delivery_{board.key.replace(':', '_')}"
        assert entity.entity_category is EntityCategory.DIAGNOSTIC
        assert entity.translation_key == "board_delivery"
        assert entity.config_entry_id == entry.entry_id
    assert delivery(hass, boards["1a"]).attributes["friendly_name"] == "winerack1aled Delivery"


async def test_5_one_delivery_entity_per_older_rack_on_the_cellar_device(hass, advance):
    for short in ALL:
        add_board(hass, short, version="0.0.47")
    entry = await setup_cellar(hass)
    await advance(10)
    registry = er.async_get(hass)
    found = [
        e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if "_delivery_" in e.unique_id
    ]
    assert sorted(e.unique_id.split("_delivery_")[1] for e in found) == [
        "rack_rack_1",
        "rack_rack_2",
    ]
    cellar_devices = {e.device_id for e in found}
    assert len(cellar_devices) == 1
    device = dr.async_get(hass).async_get(cellar_devices.pop())
    assert (("cellar_tracker", entry.entry_id)) in device.identifiers


async def test_6_esphome_device_renamed(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    await setup_cellar(hass)
    await advance(20)
    registry = er.async_get(hass)
    before = {s: registry.async_get(f"sensor.{b.spec.name}_delivery") for s, b in boards.items()}
    labels = chips(hass)
    devices = dr.async_get(hass)
    devices.async_update_device(boards["1a"].device_id, name="Rack one upper")
    devices.async_update_device(boards["1b"].device_id, name_by_user="Lower half")
    await advance(5)
    for short in boards:
        entity = registry.async_get(before[short].entity_id)
        assert entity is not None and entity.id == before[short].id, short
        assert hass.states.get(before[short].entity_id).state == "confirmed"
    assert len([e for e in registry.entities.values() if "_delivery_" in e.unique_id]) == 3
    assert chips(hass) == labels, "1A and 1B keep their labels"
    names = {
        c["label"]: c["name"] for r in rack_boards(hass)["racks"].values() for c in r["boards"]
    }
    assert names["1B"] == "Lower half" and names["1A"] == "Rack one upper"
    assert issues(hass) == []


async def test_7_board_unavailable_then_back(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    await setup_cellar(hass)
    await advance(20)
    ln = link(hass)
    r2 = boards["r2"]
    session = ln.ctrl.sessions.owned(r2.key)
    reserved = ln.ctrl.health(r2.key, ln.clock())["reserved_a"]
    r2.unavailable()
    await advance(5)
    assert delivery(hass, r2).state == "offline"
    held = ln.ctrl.health(r2.key, ln.clock())["reserved_a"]
    assert held >= reserved, "offline keeps everything it may be showing"
    # Asked for while it is away: nothing goes to a board that cannot be seen.
    r2.calls.clear()
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.cellartracker_rack_2_brightness", "value": 40}, blocking=True,
    )  # fmt: skip
    await advance(10)
    assert r2.v2_calls() == []
    assert delivery(hass, r2).state == "offline"
    # Back (ESPHome reconnects, the same boot): the change is delivered.
    r2.back()
    await advance(20)
    assert r2.v2_calls() == ["levels_v2"]
    assert r2.model.levels.level == 40
    assert ln.ctrl.sessions.owned(r2.key) == session, "the same boot keeps its session"
    assert delivery(hass, r2).state == "confirmed"
    assert issues(hass) == []


async def test_8_board_reboots(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    await setup_cellar(hass)
    await advance(20)
    ln = link(hass)
    r2 = boards["r2"]
    picture = r2.model.grid
    assert picture != "-", "showing the cellar"
    r2.calls.clear()
    r2.reboot(0x0202BEEF)
    await advance(20)
    # The new boot is probed, then opened. Depending on how Home Assistant
    # orders the reports (2026.10 differs from 2026.2), the old boot may get a
    # recheck probe too (docs 5.1, rule 5): the rebooted board refuses it.
    calls = [(a, d.get("boot")) for a, d in r2.calls if a.endswith("_v2")]
    opened = calls.index(("open_v2", "0202beef"))
    assert ("probe_v2", "0202beef") in calls[:opened]
    assert {c for c in calls[:opened]} <= {("probe_v2", "0202beef"), ("probe_v2", "02020001")}
    assert "paint_v2" in r2.v2_calls(), "the picture painted again"
    assert r2.model.grid == picture and r2.model.boot == 0x0202BEEF
    assert ln.ctrl.sessions.owned(r2.key)[0] == 0x0202BEEF
    assert delivery(hass, r2).state == "confirmed"
    assert issues(hass) == []


async def test_9_rebooted_board_that_does_not_answer(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    await setup_cellar(hass)
    await advance(20)
    r2 = boards["r2"]
    r2.deaf = True  # takes every call, changes nothing, says nothing
    r2.reboot(0x0202BEEF)
    await advance(59)
    assert issues(hass, "board_unconfirmed") == []
    await advance(2)
    assert issues(hass, "board_unconfirmed") == ["board_unconfirmed"]
    assert delivery(hass, r2).state != "confirmed"
    r2.deaf = False
    await advance(130)  # the next probe, after its back-off
    assert delivery(hass, r2).state == "confirmed"
    assert issues(hass, "board_unconfirmed") == []
