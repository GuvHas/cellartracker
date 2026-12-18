"""Scenarios 20-22: an idle hour, the dashboard's API, the diagnostics download."""

from __future__ import annotations

import json
import re

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.setup import async_setup_component

from conftest import add_board, issues, link, setup_cellar
from custom_components.cellar_tracker.const import DOMAIN

ALL = ("1a", "1b", "r2")


async def owned(hass, advance):
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await advance(30)
    assert all(link(hass).ctrl.session_owned(b.key) for b in boards.values())
    return boards, entry


async def test_20_healthy_boards_idle_for_an_hour(hass, advance, monkeypatch):
    boards, entry = await owned(hass, advance)
    ours = {
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if "_delivery_" in e.unique_id
        or e.entity_id.endswith(("_grid", "_lighting", "_estimated_current"))
    }
    assert len(ours) >= 3 + 2 + 2 + 1
    written: list[str] = []
    hass.bus.async_listen(
        EVENT_STATE_CHANGED,
        lambda e: written.append(e.data["entity_id"]) if e.data["entity_id"] in ours else None,
    )
    # Every write, not only those that change a state: Home Assistant fires
    # no state_changed for a write of the same state, but still does the work.
    writes: list[str] = []
    original = Entity.async_write_ha_state

    def counting(self: Entity) -> None:
        if self.platform is not None and self.platform.platform_name == DOMAIN:
            writes.append(self.entity_id)
        original(self)

    monkeypatch.setattr(Entity, "async_write_ha_state", counting)
    calls = {s: len(b.calls) for s, b in boards.items()}
    await advance(3600)
    assert written == [], "no state changed while nothing changes"
    assert writes == [], "no entity of the integration written at all"
    assert {s: len(b.calls) for s, b in boards.items()} == calls, "nothing sent"
    assert issues(hass) == []
    # A CellarTracker poll (every 6 h by default) with the same inventory:
    # the board side writes nothing for it.
    await entry.runtime_data.async_refresh()
    await advance(5)
    assert not [w for w in writes if w.endswith(("_delivery", "_estimated_current"))]
    # The counter does see writes: a real change is written.
    writes.clear()
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.cellartracker_rack_2_brightness", "value": 40},
        blocking=True,
    )
    await advance(5)
    assert "sensor.cellartracker_led_racks_estimated_current" in writes


async def test_21_lighting_api_as_a_non_admin_user(
    hass, advance, hass_client, hass_read_only_access_token
):
    boards, _ = await owned(hass, advance)
    client = await hass_client(hass_read_only_access_token)
    calls = {s: len(b.calls) for s, b in boards.items()}
    for _ in range(20):
        response = await client.get("/api/cellartracker/lighting")
        assert response.status == 200
        body = await response.json()
    assert {s: len(b.calls) for s, b in boards.items()} == calls, "reading sends nothing"
    racks = {r["location"]: r for r in body["racks"]}
    assert [c["label"] for c in racks["Rack 1"]["boards"]] == ["1A", "1B"]
    assert [c["label"] for c in racks["Rack 2"]["boards"]] == ["Rack 2"]
    assert all(c["delivery"] == "confirmed" for r in racks.values() for c in r["boards"])
    assert racks["Rack 1"]["uncovered_rows"] == "" and racks["Rack 1"]["uncovered_a"] == 0.0
    assert body["power"]["budget"] == 14.0 and body["power"]["complete"] is True
    assert body["unplaced_boards"] == []
    text = json.dumps(body)
    for board in boards.values():
        assert board.spec.mac not in text and board.key not in text, "no MAC on the page"


async def test_22_diagnostics_download(hass, advance, hass_client):
    boards, entry = await owned(hass, advance)
    # Through Home Assistant's own download endpoint (as the plugin's helper
    # does; written out so older plugin versions run it too).
    assert await async_setup_component(hass, "diagnostics", {})
    client = await hass_client()
    response = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == 200
    data = (await response.json())["data"]
    section = data["boards"]
    assert len(section["boards"]) == 3
    whole = json.dumps(data)
    registry = er.async_get(hass)
    for board in boards.values():
        plain = board.spec.mac.replace(":", "")
        for needle in (board.spec.mac, board.spec.mac.upper(), plain, plain.upper()):
            assert needle not in whole, needle
        assert board.device_id not in whole
        assert board.entity_id not in whole and board.light_id not in whole
        assert board.spec.name not in whole, "no node names"
        delivery = registry.async_get(f"sensor.{board.spec.name}_delivery")
        assert delivery.entity_id not in whole
    boards_text = json.dumps(section)
    assert "Rack 1" not in boards_text and "Rack 2" not in boards_text, "racks aliased"
    assert re.search(r"rack_\d", boards_text) and re.search(r"board_\d", boards_text)
