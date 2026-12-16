"""The board directory: discovery and lifecycle in Home Assistant (0.0.48).

board_directory finds each rack board through the device registry (the
ESPHome project's manufacturer and model, as the firmware check does), its
Display state entity through the entity registry, and its report through the
state machine; board_topology.classify does the deciding. These tests hold
the Home Assistant side: what is discovered, what is kept in storage, which
Repairs issues exist, and that unload leaves no listener, timer or issue.
The power controller does not read any of it yet (phase 4).
"""

from __future__ import annotations

import asyncio
import re
import types

import pytest

from cellar_tracker.board_directory import (
    SIGNAL_BOARDS,
    STORAGE_KEY,
    async_forget_board,
    async_setup_board_directory,
    directory,
)
from cellar_tracker.board_report import Report, format_report
from cellar_tracker.const import DOMAIN
from cellar_tracker.racks import Rack
from conftest import FakeBus

RACKS = [Rack("Rack 1", 14, 13), Rack("Rack 2", 7, 7)]


def report(location="Rack 1", first=0, rows=7, rack_rows=14, cols=13) -> str:
    return format_report(
        Report(location, first, rows, rack_rows, cols, 0x8FA21C04, 1, 0, 0, 0xB78AB558,
               100, 100, (255, 140, 40), False)
    )  # fmt: skip


class States:
    def __init__(self):
        self._states = {}

    def get(self, entity_id):
        state = self._states.get(entity_id)
        return None if state is None else types.SimpleNamespace(state=state)


class Hass:
    def __init__(self):
        self.bus = FakeBus()
        self.data = {}
        self.states = States()
        self.tasks = []
        self.device_registry = None
        self.entity_registry = None
        self.issue_registry = None

    def async_create_task(self, coro, *args, **kwargs):
        self.tasks.append(coro)

    def settle(self):
        while self.tasks:
            asyncio.run(self.tasks.pop(0))


@pytest.fixture
def hass():
    return Hass()


MACS = {"1a": "AA:00:00:00:00:1A", "1b": "AA:00:00:00:00:1B", "r2": "AA:00:00:00:00:02"}


def add_board(hass, name, *, version="0.0.48 (ESPHome 2026.12.0)", entity=True, state=None,
              entity_disabled=False, device_disabled=False):  # fmt: skip
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    device_id = f"dev_{name}"
    dr.async_get(hass).add(
        device_id,
        name=f"winerack{name}led",
        sw_version=version,
        connections={("mac", MACS[name])},
        disabled_by="user" if device_disabled else None,
    )
    if entity:
        entity_id = f"sensor.winerack{name}led_display_state"
        er.async_get(hass).add_entry(
            entity_id,
            device_id=device_id,
            unique_id=f"{MACS[name].lower()}-textsensor-display_state",
            disabled_by="user" if entity_disabled else None,
        )
        if state is not None:
            hass.states._states[entity_id] = state
    return device_id


def healthy(hass):
    add_board(hass, "1a", state=report(first=0))
    add_board(hass, "1b", state=report(first=7))
    add_board(hass, "r2", state=report("Rack 2", rack_rows=7, cols=7))


def setup(hass, racks=RACKS):
    unload = asyncio.run(async_setup_board_directory(hass, lambda: racks))
    hass.settle()
    return unload


def issues(hass):
    from homeassistant.helpers import issue_registry as ir

    return {i for (d, i), _ in ir.async_get(hass).issues.items() if d == DOMAIN}


def statuses(hass):
    return {k.rsplit(":", 1)[-1]: s.status for k, s in directory(hass).boards.items()}


KEY = {name: f"mac:{mac.lower()}" for name, mac in MACS.items()}


def test_three_boards_are_discovered_by_project_and_mac(hass):
    healthy(hass)
    setup(hass)
    assert set(directory(hass).boards) == set(KEY.values())
    assert {s.status for s in directory(hass).boards.values()} == {"reporting"}
    assert directory(hass).racks["rack 1"].mode == "confirmed"
    assert issues(hass) == set()


def test_other_devices_are_not_boards(hass):
    from homeassistant.helpers import device_registry as dr

    dr.async_get(hass).add("tv", name="TV", manufacturer="acme", model="tv")
    healthy(hass)
    setup(hass)
    assert len(directory(hass).boards) == 3


def test_what_is_learned_is_kept_in_storage(hass):
    healthy(hass)
    setup(hass)
    stored = hass.storage_backend[STORAGE_KEY]
    assert stored[KEY["1b"]]["first_row"] == 7
    assert stored[KEY["1b"]]["capability"] == "reporting"


def test_a_restart_remembers_a_board_that_is_gone(hass):
    healthy(hass)
    setup(hass)()
    from homeassistant.helpers import device_registry as dr

    dr.async_get(hass).remove("dev_1b")
    hass.data.clear()  # a fresh Home Assistant run, same storage
    setup(hass)
    b = directory(hass).boards[KEY["1b"]]
    assert b.status == "missing"
    assert directory(hass).racks["rack 1"].unknown_rows == frozenset(range(7, 14))
    assert f"board_missing_{KEY['1b']}" in issues(hass)


def test_a_report_changing_is_noticed(hass):
    healthy(hass)
    setup(hass)
    entity = "sensor.winerack1bled_display_state"
    hass.states._states[entity] = "unavailable"
    hass.bus.deliver("state_changed", {"entity_id": entity})
    hass.settle()
    assert directory(hass).boards[KEY["1b"]].status == "unavailable"
    assert directory(hass).racks["rack 1"].mode == "unknown"


def test_other_entities_changing_cost_nothing(hass):
    healthy(hass)
    setup(hass)
    calls = []
    from homeassistant.helpers import dispatcher

    dispatcher.async_dispatcher_connect(hass, SIGNAL_BOARDS, lambda: calls.append(1))
    hass.bus.deliver("state_changed", {"entity_id": "light.kitchen"})
    assert calls == []


def test_disabling_1b_while_1a_stays_online(hass):
    healthy(hass)
    setup(hass)
    from homeassistant.helpers import entity_registry as er

    er.async_get(hass).entities["sensor.winerack1bled_display_state"].disabled_by = "user"
    hass.bus.deliver("entity_registry_updated", {"action": "update"})
    hass.settle()
    rack = directory(hass).racks["rack 1"]
    assert rack.mode == "unknown" and rack.unknown_rows == frozenset(range(7, 14))
    assert directory(hass).boards[KEY["1a"]].status == "reporting"
    assert f"board_reporting_disabled_{KEY['1b']}" in issues(hass)


def test_removing_1b_while_1a_stays_online(hass):
    healthy(hass)
    setup(hass)
    from homeassistant.helpers import device_registry as dr

    dr.async_get(hass).remove("dev_1b")
    hass.bus.deliver("device_registry_updated", {"action": "remove"})
    hass.settle()
    rack = directory(hass).racks["rack 1"]
    assert rack.mode == "unknown", "never silently back to legacy settlement"
    assert rack.unknown_rows == frozenset(range(7, 14))


def test_a_disabled_device_counts_as_disabled(hass):
    add_board(hass, "1a", state=report(first=0), device_disabled=True)
    setup(hass)
    assert directory(hass).boards[KEY["1a"]].status == "disabled"


def test_old_firmware_is_legacy(hass):
    add_board(hass, "r2", version="0.0.47 (ESPHome 2026.12.0)", entity=False)
    setup(hass)
    assert directory(hass).boards[KEY["r2"]].status == "legacy"
    assert directory(hass).racks["rack 2"].mode == "legacy"


def test_forgetting_a_removed_board_clears_its_issue(hass):
    healthy(hass)
    setup(hass)
    from homeassistant.helpers import device_registry as dr

    dr.async_get(hass).remove("dev_1b")
    hass.bus.deliver("device_registry_updated", {"action": "remove"})
    hass.settle()
    assert asyncio.run(async_forget_board(hass, KEY["1b"])) is True
    hass.settle()
    assert f"board_missing_{KEY['1b']}" not in issues(hass)
    assert KEY["1b"] not in hass.storage_backend[STORAGE_KEY]
    assert "rack_rows_missing_rack_1" in issues(hass)
    assert asyncio.run(async_forget_board(hass, KEY["1a"])) is False, "only a missing board"


def services(hass):
    from cellar_tracker.services import async_setup_services
    from conftest import FakeServices

    hass.services = FakeServices(hass)
    hass.config_entries = types.SimpleNamespace(async_entries=lambda domain=None: [])
    async_setup_services(hass)
    return hass.services


def test_the_forget_board_action_forgets_only_a_missing_board(hass):
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import device_registry as dr

    healthy(hass)
    setup(hass)
    actions = services(hass)
    with pytest.raises(ServiceValidationError) as raised:
        asyncio.run(actions.async_call(DOMAIN, "forget_board", {"board": KEY["1a"]}))
    assert raised.value.translation_key == "board_not_missing"
    assert raised.value.translation_placeholders == {"board": KEY["1a"]}
    dr.async_get(hass).remove("dev_1b")
    hass.bus.deliver("device_registry_updated", {"action": "remove"})
    hass.settle()
    asyncio.run(actions.async_call(DOMAIN, "forget_board", {"board": f" {KEY['1b']} "}))
    hass.settle()
    assert f"board_missing_{KEY['1b']}" not in issues(hass)


def test_the_forget_board_action_needs_the_directory(hass):
    from homeassistant.exceptions import ServiceValidationError

    actions = services(hass)
    with pytest.raises(ServiceValidationError) as raised:
        asyncio.run(actions.async_call(DOMAIN, "forget_board", {"board": "mac:x"}))
    assert raised.value.translation_key == "board_not_missing"


def test_issues_clear_themselves(hass):
    add_board(hass, "1a", state="v9|bad")
    setup(hass)
    assert f"board_invalid_report_{KEY['1a']}" in issues(hass)
    hass.states._states["sensor.winerack1aled_display_state"] = report(first=0)
    hass.bus.deliver("state_changed", {"entity_id": "sensor.winerack1aled_display_state"})
    hass.settle()
    assert f"board_invalid_report_{KEY['1a']}" not in issues(hass)


def test_unload_leaves_no_listener_or_issue(hass):
    add_board(hass, "1a", state="v9|bad")
    unload = setup(hass)
    assert hass.bus.listeners
    unload()
    assert hass.bus.listeners == []
    assert issues(hass) == set()
    assert directory(hass) is None


def test_a_storage_failure_does_not_stop_discovery(hass):
    hass.storage_load_error = OSError("disk")
    healthy(hass)
    setup(hass)
    assert len(directory(hass).boards) == 3


def test_every_issue_has_a_translation():
    import json
    import pathlib

    from cellar_tracker.board_directory import ISSUE_KINDS

    root = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "cellar_tracker"
    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((root / name).read_text())["issues"]
        for kind in ISSUE_KINDS:
            assert kind in strings, (name, kind)
            text = strings[kind]["title"] + strings[kind]["description"]
            used = set(re.findall(r"\{(\w+)\}", text))
            provided = {"board"} | (
                RACK_PLACEHOLDERS[kind] if kind.startswith("rack_") else BOARD_PLACEHOLDERS
            )
            assert used <= provided, (name, kind, used - provided)


BOARD_PLACEHOLDERS = {"name", "location", "shape", "expected", "reason", "rows"}
RACK_PLACEHOLDERS = {
    "rack_rows_overlap": {"location", "rows", "boards"},
    "rack_rows_missing": {"location", "rows"},
}


# --- wired into the integration ------------------------------------------------


@pytest.fixture
def setup_hass(monkeypatch):
    import cellar_tracker
    from conftest import SetupHass

    class _Coordinator:
        racks = RACKS

        async def async_config_entry_first_refresh(self):
            return None

    monkeypatch.setattr(cellar_tracker, "WineCellarData", lambda hass, entry: _Coordinator())
    monkeypatch.setattr(cellar_tracker, "async_at_started", lambda hass, action: lambda: None)
    monkeypatch.setattr(cellar_tracker, "async_setup_rack_power", lambda hass, c: lambda: None)
    hass = SetupHass()
    hass.storage_backend = {}
    return hass


def _setup_entry(hass):
    import cellar_tracker
    from conftest import ConfigEntry

    entry = ConfigEntry()
    asyncio.run(cellar_tracker.async_setup_entry(hass, entry))
    hass.run_tasks()
    return entry


def _unload_entry(entry):
    import inspect

    for unload in entry.unload_callbacks:
        if not inspect.signature(unload).parameters:
            unload()


def test_setup_discovers_the_boards(setup_hass):
    add_board(setup_hass, "1a", state=None)
    setup_hass.states.values["sensor.winerack1aled_display_state"] = report(first=0)
    _setup_entry(setup_hass)
    assert statuses(setup_hass) == {"1a": "reporting"}
    assert "rack_rows_missing_rack_1" in issues(setup_hass)


def test_unload_and_reload_leave_one_directory_and_no_listener(setup_hass):
    add_board(setup_hass, "1a")
    entry = _setup_entry(setup_hass)
    assert directory(setup_hass) is not None
    _unload_entry(entry)
    assert setup_hass.bus.listeners == []
    assert directory(setup_hass) is None
    assert issues(setup_hass) == set()
    again = _setup_entry(setup_hass)
    kinds = sorted(kind for kind, _ in setup_hass.bus.listeners)
    assert kinds == sorted(
        [
            "device_registry_updated",  # firmware check
            "device_registry_updated",
            "entity_registry_updated",
            "state_changed",
        ]
    )
    _unload_entry(again)
    assert setup_hass.bus.listeners == []
