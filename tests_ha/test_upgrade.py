"""Scenarios 15-18: upgrade combinations, with the real paint blueprints."""

from __future__ import annotations

import shutil
from pathlib import Path

import yaml
from homeassistant.setup import async_setup_component

from conftest import SPECS, add_board, add_entities, issues, link, setup_cellar

REPO = Path(__file__).resolve().parents[1]
PAINT = REPO / "blueprints" / "automation" / "cellar_tracker" / "wine_rack_paint.yaml"
PAINT_0047 = REPO / "tests" / "fixtures" / "wine_rack_paint_0.0.47.yaml"
ALL = ("1a", "1b", "r2")
RACK_NODES = {"Rack 1": ("1a", "1b"), "Rack 2": ("r2",)}


def use_config_dir(hass, tmp_path, blueprint: Path) -> None:
    """Home Assistant's config folder, with the paint blueprint imported."""
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / "cellar_tracker"
    target.mkdir(parents=True)
    shutil.copy(blueprint, target / "wine_rack_paint.yaml")


async def paint_automations(hass, boards) -> None:
    """One automation per rack from the paint blueprint, as the README says."""
    automations = []
    for location, shorts in RACK_NODES.items():
        slug = location.lower().replace(" ", "_")
        automations.append(
            {
                "id": f"paint_{slug}",
                "alias": f"Paint {location}",
                "use_blueprint": {
                    "path": "cellar_tracker/wine_rack_paint.yaml",
                    "input": {
                        "grid_sensor": f"sensor.cellartracker_{slug}_grid",
                        "sync_sensor": "sensor.cellartracker_last_synchronised",
                        "nodes": ", ".join(SPECS[s].name for s in shorts),
                        "board_lights": [boards[s].light_id for s in shorts],
                    },
                },
            }
        )
    # Written to configuration.yaml too, so that automation.reload finds them.
    config = Path(hass.config.config_dir) / "configuration.yaml"
    config.write_text(yaml.safe_dump({"automation": automations}), encoding="utf-8")
    assert await async_setup_component(hass, "automation", {"automation": automations})
    await hass.async_block_till_done()


def legacy_calls(board):
    return [a for a, _ in board.calls if not a.endswith("_v2")]


async def test_15_all_older_boards_with_the_paint_blueprint(hass, tmp_path, advance):
    use_config_dir(hass, tmp_path, PAINT)
    boards = {s: add_board(hass, s, version="0.0.47") for s in ALL}
    sends, sent = [], []
    hass.bus.async_listen("cellartracker_rack_send", lambda e: sends.append(e.data))
    hass.bus.async_listen("cellartracker_rack_sent", lambda e: sent.append(e.data))
    await setup_cellar(hass)
    await paint_automations(hass, boards)
    await advance(10)
    ln = link(hass)
    assert ln.driver("Rack 1") == "events" and ln.driver("Rack 2") == "events"
    # The controller's sends, made by the blueprint and confirmed back.
    for board in boards.values():
        replaced = [d for a, d in board.calls if a == "replace_rack_levels"]
        assert replaced, board.spec.name
        cells = board.spec.rack_rows * board.spec.cols
        assert all(len(d["grid"]) == cells for d in replaced)
        assert not board.v2_calls()
    assert {s["location"] for s in sends} == {"Rack 1", "Rack 2"}
    # Each rack's newest send was made and confirmed (an older one still
    # running when a newer went out stops: the blueprint's "send" check).
    newest = {s["location"]: s["op"] for s in sends}
    confirmed = {(s["location"], int(s["op"])) for s in sent}
    assert all((loc, op) in confirmed for loc, op in newest.items())
    # A brightness change goes the same way, and nothing stays unconfirmed.
    before = len(legacy_calls(boards["r2"]))
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.cellartracker_rack_2_brightness", "value": 40}, blocking=True,
    )  # fmt: skip
    await advance(70)
    made = legacy_calls(boards["r2"])[before:]
    assert made and set(made) <= {"replace_rack_levels", "set_levels"}, made
    assert boards["r2"].calls[-1][1]["level"] == 40
    # Only the prompt to re-flash each older board (firmware.py), nothing else.
    assert [i.rsplit("_", 1)[0] for i in issues(hass)] == ["firmware_outdated"] * 3


async def test_16_mixed_rack_1(hass, tmp_path, advance):
    use_config_dir(hass, tmp_path, PAINT)
    boards = {
        "1a": add_board(hass, "1a"),
        "1b": add_board(hass, "1b", version="0.0.47"),
        "r2": add_board(hass, "r2"),
    }
    await setup_cellar(hass)
    await paint_automations(hass, boards)
    await advance(20)
    ln = link(hass)
    assert ln.driver("Rack 1") == "boards"
    racks = {r["location"]: r for r in ln.inventory()["racks"]}
    assert racks["Rack 1"]["uncovered_rows"] == "H-N"
    assert abs(racks["Rack 1"]["uncovered_a"] - 31.598) < 0.01, "7 x 74 x 61 mA (spec 8.6)"
    reserved, uncertain, unseen = ln.estimate()
    assert reserved > 14.0 and abs(unseen - 31.598) < 0.01
    assert "Rack 1" in uncertain
    # 1B is left alone: neither the integration nor the blueprint sends to it.
    assert boards["1b"].calls == []
    assert ln.ctrl.session_owned(boards["1a"].key)
    assert ln.ctrl.health(boards["1a"].key, ln.clock())["pending_reason"] in (
        None,
        "power_budget",
    )


async def test_17_old_blueprint_with_0048_boards_is_raised(hass, tmp_path, advance):
    use_config_dir(hass, tmp_path, PAINT_0047)
    boards = {s: add_board(hass, s) for s in ALL}
    await setup_cellar(hass)
    await paint_automations(hass, boards)
    hass.bus.async_fire("automation_reloaded")
    await advance(20)
    assert "paint_blueprint_outdated" in issues(hass)
    # It cannot be stopped from Home Assistant (spec 8.6): whatever it sends
    # a 0.0.48 board is not silent either.
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.cellartracker_rack_2_brightness", "value": 40}, blocking=True,
    )  # fmt: skip
    await advance(10)
    assert "set_levels" in legacy_calls(boards["r2"]), "the old blueprint still sends"
    assert "board_outside_actions" in issues(hass)
    # Re-imported: the issue goes once automations reload.
    shutil.copy(
        PAINT, tmp_path / "blueprints" / "automation" / "cellar_tracker" / "wine_rack_paint.yaml"
    )
    await hass.services.async_call("automation", "reload", blocking=True)
    await advance(5)
    assert "paint_blueprint_outdated" not in issues(hass)


async def test_18_boards_upgraded_one_at_a_time(hass, tmp_path, advance):
    use_config_dir(hass, tmp_path, PAINT)
    boards = {s: add_board(hass, s, version="0.0.47") for s in ALL}
    await setup_cellar(hass)
    await paint_automations(hass, boards)
    await advance(10)
    ln = link(hass)
    assert ln.driver("Rack 2") == "events"

    async def flash(short):
        """OTA to 0.0.48: the board reboots, ESPHome reconnects with the new
        firmware's entities (Display state) and actions."""
        old = boards[short]
        old.unavailable()
        await advance(2)
        assert issues(hass, "board_missing") == [], "rebooting is not missing"
        from homeassistant.helpers import device_registry as dr

        dr.async_get(hass).async_update_device(
            old.device_id, sw_version="0.0.48 (ESPHome 2026.12.0)"
        )
        from conftest import make_model

        old.model = make_model(old.spec)
        old.version = "0.0.48"
        for action in list(old.registered):
            old.remove_action(action)
        # ESPHome registers a node's actions before its states arrive.
        old.register_actions()
        add_entities(old)
        await advance(20)
        # The same device, the same MAC: one board identity, never a missing one.
        assert issues(hass, "board_missing") == []
        assert issues(hass, "board_unplaced") == []

    await flash("r2")
    assert ln.driver("Rack 2") == "boards"
    assert ln.ctrl.session_owned(boards["r2"].key)
    v2_before = len(boards["r2"].v2_calls())
    legacy_before = len(legacy_calls(boards["r2"]))
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.cellartracker_rack_2_brightness", "value": 40}, blocking=True,
    )  # fmt: skip
    await advance(10)
    assert boards["r2"].v2_calls()[v2_before:] == ["levels_v2"]
    assert len(legacy_calls(boards["r2"])) == legacy_before, "no duplicate from the blueprint"

    await flash("1a")
    assert ln.driver("Rack 1") == "boards", "1A drives, 1B's rows held (spec 8.6)"
    await flash("1b")
    assert ln.driver("Rack 1") == "boards"
    assert all(ln.ctrl.session_owned(b.key) for b in boards.values())
    racks = {r["location"]: r for r in ln.inventory()["racks"]}
    assert racks["Rack 1"]["uncovered_rows"] == ""
    assert ln.estimate()[1] == []
    inventory = ln.inventory()["boards"]
    assert sorted(b["key"] for b in inventory) == sorted(b.key for b in boards.values())
    assert {b["firmware"] for b in inventory} == {"reporting"}, "no stale older identity"
    await advance(70)
    assert issues(hass) == []


async def test_15_older_boards_without_a_paint_automation(hass, tmp_path, advance):
    """Nothing answers the controller's sends: raised after a minute, cleared
    once the automations exist and confirm."""
    use_config_dir(hass, tmp_path, PAINT)
    boards = {s: add_board(hass, s, version="0.0.47") for s in ALL}
    await setup_cellar(hass)
    await advance(59)
    assert "rack_sends_unconfirmed" not in issues(hass)
    await advance(2)
    assert "rack_sends_unconfirmed" in issues(hass)
    assert all(b.calls == [] for b in boards.values())
    await paint_automations(hass, boards)
    await advance(70)  # the controller's next resend reaches the blueprint
    assert all(legacy_calls(b) for b in boards.values())
    assert "rack_sends_unconfirmed" not in issues(hass)
