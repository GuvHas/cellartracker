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
    MIRROR_KEY,
    SIGNAL_BOARDS,
    STORAGE_KEY,
    UNPLACED_GRACE,
    _reconcile,
    async_board_report_fresh,
    async_forget_board,
    async_setup_board_directory,
    directory,
)
from cellar_tracker.board_report import Report, format_report
from cellar_tracker.board_topology import Known
from cellar_tracker.const import DOMAIN
from cellar_tracker.racks import Rack
from conftest import _UNRUN, FakeBus

RACKS = [Rack("Rack 1", 14, 13), Rack("Rack 2", 7, 7)]


def report(location="Rack 1", first=0, rows=7, rack_rows=14, cols=13) -> str:
    return format_report(
        Report(location, first, rows, rack_rows, cols, 0x8FA21C04, 1, 0, 0, 0xB78AB558,
               100, 100, (255, 140, 40), False, strand_ma=1300 if cols == 13 else 750,
               din_column=1 if cols == 13 else cols)
    )  # fmt: skip


class States:
    def __init__(self):
        self._states = {}

    def get(self, entity_id):
        state = self._states.get(entity_id)
        if state is None or not isinstance(state, str):
            return state  # None, or a state with attributes
        return types.SimpleNamespace(state=state, attributes={})


class Hass:
    def __init__(self):
        self.bus = FakeBus()
        self.data = {}
        self.states = States()
        self.tasks = []
        # async_call_later timers: [delay, action, cancelled]
        self.later = []
        self.device_registry = None
        self.entity_registry = None
        self.issue_registry = None

    def async_create_task(self, coro, *args, **kwargs):
        self.tasks.append(coro)
        _UNRUN.append(coro)  # closed after the test if it never ran

    def settle(self):
        while self.tasks:
            asyncio.run(self.tasks.pop(0))

    async def async_add_executor_job(self, func, *args):
        return func(*args)


@pytest.fixture
def hass():
    return Hass()


MACS = {"1a": "AA:00:00:00:00:1A", "1b": "AA:00:00:00:00:1B", "r2": "AA:00:00:00:00:02"}

#: The unique ids Home Assistant's ESPHome integration gives the Display state
#: sensor, as aioesphomeapi's build_device_unique_id builds them for
#: ``name: Display state`` (checked against aioesphomeapi 46.25.1; Home
#: Assistant 2026.8 and 2026.12 use version 3). ``mac`` is the device's MAC as
#: Home Assistant formats it (lower case, colons).
UNIQUE_ID = {
    "v1": "{mac}-text_sensor-display_state",
    "v2": "{mac}-text_sensor-Display state",
    "v3": "{mac}/0/text_sensor/Display state",
}


def add_board(hass, name, *, version="0.0.48 (ESPHome 2026.12.0)", entity=True, state=None,
              entity_disabled=False, device_disabled=False, uid="v3"):  # fmt: skip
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
            unique_id=UNIQUE_ID.get(uid, uid).format(mac=MACS[name].lower()),
            disabled_by="user" if entity_disabled else None,
        )
        if state is not None:
            hass.states._states[entity_id] = state
    return device_id


def healthy(hass):
    add_board(hass, "1a", state=report(first=0))
    add_board(hass, "1b", state=report(first=7))
    add_board(hass, "r2", state=report("Rack 2", rack_rows=7, cols=7))


def setup(hass, racks=RACKS, *, vouch=True):
    """Set up the directory; ``vouch`` stands for an established freshness
    tracker that vouches for every report on show."""
    get = racks if callable(racks) else (lambda: racks)
    unload = asyncio.run(async_setup_board_directory(hass, get))
    hass.settle()
    if vouch:
        vouch_all(hass)
    return unload


def vouch_all(hass):
    for key, status in list(directory(hass).boards.items()):
        if status.report is not None:
            async_board_report_fresh(hass, key, status.report)
    hass.settle()


def fire_timers(hass, delay=None):
    due = [t for t in hass.later if not t[2] and (delay is None or t[0] == delay)]
    for timer in due:
        hass.later.remove(timer)
        timer[1](None)
    hass.settle()


def issues(hass):
    from homeassistant.helpers import issue_registry as ir

    return {i for (d, i), _ in ir.async_get(hass).issues.items() if d == DOMAIN}


def statuses(hass):
    names = {key: name for name, key in KEY.items()}
    return {names.get(k, k): s.status for k, s in directory(hass).boards.items()}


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
    boards = stored(hass)
    assert boards[KEY["1b"]]["first_row"] == 7
    assert boards[KEY["1b"]]["capability"] == "reporting"
    assert stored(hass, MIRROR_KEY) == boards, "and in the mirror"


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
    assert KEY["1b"] not in stored(hass)
    assert "rack_rows_missing_rack_1" in issues(hass)
    assert asyncio.run(async_forget_board(hass, KEY["1a"])) is False, "only a missing board"


def stored(hass, key=STORAGE_KEY):
    """The board records as written (the payload's ``boards``)."""
    return hass.storage_backend[key]["boards"]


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
    hass.states._states = hass.states.values  # add_board writes here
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
    # Nothing vouches for its boot yet (phase 4 will): seen, not yet placed.
    assert statuses(setup_hass) == {"1a": "unverified"}
    assert directory(setup_hass).unplaced == {KEY["1a"]}
    assert directory(setup_hass).racks["rack 1"].mode == "unknown"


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
            # the power link (board_link): reports and older boards'
            # availability, and the registries for older boards
            "state_changed",
            "device_registry_updated",
            "entity_registry_updated",
            "cellartracker_rack_sent",  # the paint blueprint's confirmations
            "automation_reloaded",  # older paint blueprints still in use
        ]
    )
    from cellar_tracker.board_link import TICK, board_link

    assert board_link(setup_hass) is not None
    _unload_entry(again)
    assert setup_hass.bus.listeners == []
    assert board_link(setup_hass) is None
    assert not [t for t in setup_hass.later if not t[2] and t[0] == TICK], "its timer too"


# --- P1-1: the unique ids Home Assistant really gives ----------------------------


@pytest.mark.parametrize("uid", ["v1", "v2", "v3"])
def test_the_display_state_is_found_in_every_esphome_unique_id_format(hass, uid):
    add_board(hass, "r2", state=report("Rack 2", rack_rows=7, cols=7), uid=uid)
    setup(hass)
    assert statuses(hass) == {"r2": "reporting"}
    assert directory(hass).racks["rack 2"].mode == "confirmed"


@pytest.mark.parametrize(
    "uid",
    [
        pytest.param("{mac}/5/text_sensor/Display state", id="v3 sub-device"),
        pytest.param("{mac}-text_sensor-Display state@5", id="v2 sub-device"),
        pytest.param("{mac}-text_sensor-display_state@5", id="v1 sub-device"),
        pytest.param("{mac}/0/sensor/Display state", id="other entity type"),
        pytest.param("{mac}/0/text_sensor/Old display_state", id="ends in display_state"),
        pytest.param("{mac}-text_sensor-old_display_state", id="v1 suffix only"),
        pytest.param("aa:ff:ff:ff:ff:ff/0/text_sensor/Display state", id="another MAC"),
        pytest.param("{mac}-textsensor-display_state", id="not a real format"),
    ],
)
def test_lookalike_entities_are_not_the_display_state(hass, uid):
    add_board(hass, "r2", state=report("Rack 2", rack_rows=7, cols=7), uid=uid)
    setup(hass)
    assert statuses(hass) == {"r2": "unavailable"}
    assert directory(hass).unplaced == {KEY["r2"]}
    assert directory(hass).racks["rack 2"].mode == "unknown", "never legacy"


def test_renaming_the_entity_changes_nothing(hass):
    from homeassistant.helpers import entity_registry as er

    add_board(hass, "r2", uid="v3")
    registry = er.async_get(hass)
    entry = registry.entities.pop("sensor.winerackr2led_display_state")
    entry.entity_id = "sensor.cellar_rack_two_picture"
    registry.entities[entry.entity_id] = entry
    hass.states._states[entry.entity_id] = report("Rack 2", rack_rows=7, cols=7)
    setup(hass)
    assert statuses(hass) == {"r2": "reporting"}


def test_two_display_state_lookalikes_are_ambiguous(hass):
    from homeassistant.helpers import entity_registry as er

    add_board(hass, "r2", state=report("Rack 2", rack_rows=7, cols=7), uid="v3")
    er.async_get(hass).add_entry(
        "sensor.winerackr2led_display_state_2",
        device_id="dev_r2",
        unique_id=UNIQUE_ID["v1"].format(mac=MACS["r2"].lower()),
    )
    setup(hass)
    assert statuses(hass) == {"r2": "ambiguous"}
    assert f"board_display_state_ambiguous_{KEY['r2']}" in issues(hass)
    assert directory(hass).racks["rack 2"].mode == "unknown"


# --- P1-2: unplaced boards and the start-up grace ---------------------------------


def test_an_unplaced_board_is_an_issue_only_after_start_up(hass):
    for name in ("1a", "1b", "r2"):
        add_board(hass, name, entity=False)
    unload = setup(hass)
    d = directory(hass)
    assert d.unplaced == set(KEY.values())
    assert {r.mode for r in d.racks.values()} == {"unknown"}
    assert not [i for i in issues(hass) if i.startswith("board_unplaced_")]
    assert [t[0] for t in hass.later if not t[2]] == [UNPLACED_GRACE]
    fire_timers(hass, UNPLACED_GRACE)
    assert {f"board_unplaced_{k}" for k in KEY.values()} <= issues(hass)
    unload()
    assert issues(hass) == set()


def test_unload_cancels_the_grace_timer(hass):
    unload = setup(hass)
    unload()
    assert all(t[2] for t in hass.later)


# --- P1-3: trusted placement in the directory --------------------------------------


def test_a_delayed_report_from_another_rack_does_not_move_a_board(hass):
    healthy(hass)
    setup(hass)
    before = dict(stored(hass))
    entity = "sensor.winerackr2led_display_state"
    hass.states._states[entity] = report(first=7)  # claims Rack 1 H-N
    hass.bus.deliver("state_changed", {"entity_id": entity})
    hass.settle()
    d = directory(hass)
    assert d.boards[KEY["r2"]].status == "unverified"
    assert d.boards[KEY["r2"]].location == "rack 2"
    assert d.racks["rack 1"].mode == "confirmed"
    assert d.racks["rack 2"].mode == "unknown"
    assert stored(hass) == {
        k: {**v, "suspect": k == KEY["r2"] or v.get("suspect", False)} for k, v in before.items()
    }, "only the doubt is new"


def test_a_vouched_relocation_is_stored(hass):
    healthy(hass)
    setup(hass)
    entity = "sensor.winerackr2led_display_state"
    hass.states._states[entity] = report(first=7)
    hass.bus.deliver("state_changed", {"entity_id": entity})
    hass.settle()
    vouch_all(hass)
    assert stored(hass)[KEY["r2"]]["location"] == "rack 1"


# --- P2-2: storage --------------------------------------------------------------


def _remove_1b(hass):
    from homeassistant.helpers import device_registry as dr

    dr.async_get(hass).remove("dev_1b")
    hass.bus.deliver("device_registry_updated", {"action": "remove"})
    hass.settle()


def test_forgetting_while_storage_fails_says_so_and_retries(hass):
    from homeassistant.exceptions import HomeAssistantError

    healthy(hass)
    setup(hass)
    _remove_1b(hass)
    hass.storage_write_fails = True
    with pytest.raises(HomeAssistantError) as raised:
        asyncio.run(async_forget_board(hass, KEY["1b"]))
    assert raised.value.translation_key == "board_forget_not_saved"
    assert KEY["1b"] in stored(hass), "not durable yet"
    assert f"board_missing_{KEY['1b']}" not in issues(hass), "forgotten in memory"
    hass.storage_write_fails = None
    fire_timers(hass, 10)
    assert KEY["1b"] not in stored(hass)
    hass.data.clear()  # restart: it stays forgotten
    setup(hass)
    assert KEY["1b"] not in directory(hass).boards


def test_a_failed_write_is_retried_with_back_off(hass):
    hass.storage_write_fails = True
    healthy(hass)
    setup(hass)
    assert STORAGE_KEY not in hass.storage_backend
    delays = []
    for _ in range(3):
        pending = [t for t in hass.later if not t[2] and t[0] != UNPLACED_GRACE]
        assert len(pending) == 1, "one retry at a time"
        delays.append(pending[0][0])
        fire_timers(hass, pending[0][0])
    assert delays == [10, 20, 40]
    hass.storage_write_fails = None
    fire_timers(hass, 80)
    assert stored(hass)[KEY["1b"]]["first_row"] == 7


def test_changes_while_a_write_is_queued_are_written_once_newest_last(hass):
    healthy(hass)
    setup(hass, vouch=False)
    for key, status in list(directory(hass).boards.items()):
        async_board_report_fresh(hass, key, status.report)  # several changes...
    assert len(hass.tasks) == 1, "...one queued write"
    hass.settle()
    assert len(stored(hass)) == 3
    saves = hass.storage_saves
    hass.settle()
    assert hass.storage_saves == saves


def test_a_reload_while_a_write_is_pending_keeps_the_newest_topology(hass):
    healthy(hass)
    unload = setup(hass)
    hass.storage_write_fails = True
    entity = "sensor.winerackr2led_display_state"
    hass.states._states[entity] = report(first=7)
    hass.bus.deliver("state_changed", {"entity_id": entity})
    vouch_all(hass)  # r2 moved to Rack 1 H-N; its write fails
    unload()  # ...and a final write is queued
    hass.storage_write_fails = None
    asyncio.run(async_setup_board_directory(hass, lambda: RACKS))  # reload first
    assert directory(hass).boards[KEY["r2"]].location == "rack 1", "handed over"
    hass.settle()  # the old directory's write now runs: it must not win
    assert stored(hass)[KEY["r2"]]["location"] == "rack 1"
    hass.data.pop("cellar_tracker_board_directory")


# --- re-review: a storage read that fails, a write that is in flight --------------


def test_a_failed_read_never_forgets_a_board_and_is_retried(hass):
    from homeassistant.helpers import device_registry as dr

    healthy(hass)
    setup(hass)()
    assert len(stored(hass)) == 3
    hass.data.clear()  # restart
    dr.async_get(hass).remove("dev_r2")  # rack 2 not back yet
    hass.storage_load_error = OSError("transient")
    setup(hass)
    d = directory(hass)
    assert not d.history_complete and not d.topology_complete
    assert d.racks["rack 2"].mode == "unknown", "it may have a board we cannot recall"
    hass.settle()
    assert len(stored(hass)) == 3, "no destructive write"
    retries = [t[0] for t in hass.later if not t[2] and t[0] != UNPLACED_GRACE]
    assert retries == [10]
    fire_timers(hass, 10)  # still failing: back off
    assert [t[0] for t in hass.later if not t[2] and t[0] != UNPLACED_GRACE] == [20]
    hass.storage_load_error = None
    fire_timers(hass, 20)
    d = directory(hass)
    assert d.history_complete
    assert d.boards[KEY["r2"]].status == "missing"
    assert f"board_missing_{KEY['r2']}" in issues(hass)
    assert set(stored(hass)) == set(KEY.values())


def test_forgetting_before_the_records_are_recovered_is_refused(hass):
    from homeassistant.exceptions import HomeAssistantError

    healthy(hass)
    setup(hass)()
    hass.data.clear()
    hass.storage_load_error = OSError("transient")
    setup(hass)
    _remove_1b(hass)
    with pytest.raises(HomeAssistantError):
        asyncio.run(async_forget_board(hass, KEY["1b"]))
    hass.settle()
    assert KEY["1b"] in stored(hass)


def test_a_reload_during_a_blocked_write_keeps_the_handed_over_state():
    """A write that is already inside async_save when the directory unloads
    must not clear the newer state the unload handed over."""

    async def scenario():
        hass = Hass()
        hass.async_create_task = lambda coro, *a, **k: asyncio.get_running_loop().create_task(coro)
        add_board(hass, "1a", state=report(first=0))
        unload = await async_setup_board_directory(hass, lambda: RACKS)
        persistence = hass.data["cellar_tracker_boards_store"]
        primary = persistence.store._stores[0]
        real_save = primary.async_save
        release = asyncio.Event()
        entered = asyncio.Event()
        calls = []

        async def blocked_save(data):
            calls.append(sorted(data))
            if len(calls) == 1:
                entered.set()
                await release.wait()
            await real_save(data)

        primary.async_save = blocked_save
        status = directory(hass).boards[KEY["1a"]]
        async_board_report_fresh(hass, KEY["1a"], status.report)  # snapshot A
        await entered.wait()  # A is inside async_save now
        add_board(hass, "1b", state=report(first=7))
        add_board(hass, "r2", state=report("Rack 2", rack_rows=7, cols=7))
        hass.bus.deliver("device_registry_updated", {"action": "create"})
        for key, st in list(directory(hass).boards.items()):
            if st.report is not None:
                async_board_report_fresh(hass, key, st.report)  # snapshot B
        deferred = []
        hass.async_create_task = lambda coro, *a, **k: deferred.append(coro)
        unload()  # hands B over; its last write is held back for now
        hass.async_create_task = lambda coro, *a, **k: asyncio.get_running_loop().create_task(coro)
        reload = asyncio.get_running_loop().create_task(
            async_setup_board_directory(hass, lambda: RACKS)
        )
        await asyncio.sleep(0)  # the reload now waits behind A
        release.set()  # A completes, then the reload loads
        unload_again = await reload
        for coro in deferred:  # the old directory's last write runs last
            await coro
        for _ in range(20):
            await asyncio.sleep(0)
        # B's trusted placements survived: in the directory and in storage
        assert set(statuses(hass).values()) == {"reporting"}
        boards = stored(hass)
        assert {k: boards[k]["location"] for k in KEY.values()} == {
            KEY["1a"]: "rack 1",
            KEY["1b"]: "rack 1",
            KEY["r2"]: "rack 2",
        }
        unload_again()

    asyncio.run(scenario())


# --- Home Assistant's real storage failure semantics (c001f73 review) ----------


@pytest.mark.parametrize("error", ["WriteError", "SerializationError"])
def test_a_write_home_assistant_swallows_is_not_durable(hass, error):
    """Store.async_save logs WriteError / SerializationError and returns
    normally: only reading the file back shows the write did not land."""
    hass.storage_write_fails = True  # either error: logged, swallowed
    healthy(hass)
    setup(hass)
    assert hass.storage_write_failures >= 1
    assert STORAGE_KEY not in hass.storage_backend
    assert directory_of(hass).dirty, "still dirty"
    assert [t[0] for t in hass.later if not t[2] and t[0] != UNPLACED_GRACE] == [10]
    hass.storage_write_fails = None
    fire_timers(hass, 10)
    assert not directory_of(hass).dirty
    assert stored(hass)[KEY["1b"]]["first_row"] == 7


def test_a_mirror_write_that_is_swallowed_is_not_durable_either(hass):
    hass.storage_write_fails = {MIRROR_KEY}
    healthy(hass)
    setup(hass)
    assert directory_of(hass).dirty
    hass.storage_write_fails = None
    fire_timers(hass, 10)
    assert stored(hass, MIRROR_KEY) == stored(hass)


def test_forget_is_not_acknowledged_when_home_assistant_swallows_the_write(hass):
    from homeassistant.exceptions import HomeAssistantError

    healthy(hass)
    setup(hass)
    _remove_1b(hass)
    hass.storage_write_fails = True
    with pytest.raises(HomeAssistantError) as raised:
        asyncio.run(async_forget_board(hass, KEY["1b"]))
    assert raised.value.translation_key == "board_forget_not_saved"
    assert KEY["1b"] in stored(hass)


def test_a_corrupt_store_is_recovered_from_its_mirror(hass):
    healthy(hass)
    setup(hass)()
    hass.data.clear()
    from homeassistant.helpers import device_registry as dr

    dr.async_get(hass).remove("dev_r2")
    hass.storage_corrupt = {STORAGE_KEY}
    setup(hass, vouch=False)
    hass.storage_corrupt = None
    d = directory(hass)
    assert d.history_complete
    assert d.boards[KEY["r2"]].status == "missing"
    assert not [i for i in issues(hass) if i.startswith("board_history_lost")]
    assert stored(hass)[KEY["r2"]]["location"] == "rack 2", "primary rewritten"


@pytest.mark.parametrize("damage", ["both corrupt", "corrupt, mirror absent"])
def test_lost_history_is_not_a_first_install(hass, damage):
    healthy(hass)
    setup(hass)()
    hass.data.clear()
    from homeassistant.helpers import device_registry as dr

    dr.async_get(hass).remove("dev_r2")
    if damage == "corrupt, mirror absent":
        del hass.storage_backend[MIRROR_KEY]
        hass.storage_corrupt = {STORAGE_KEY}
    else:
        hass.storage_corrupt = {STORAGE_KEY, MIRROR_KEY}
    setup(hass)
    hass.storage_corrupt = None
    d = directory(hass)
    assert not d.history_complete and not d.topology_complete
    assert d.racks["rack 2"].mode == "unknown", "its board may only be absent"
    assert "board_history_lost_store" in issues(hass)
    # It survives a restart: what was lost is recorded, not forgotten.
    hass.data.clear()
    setup(hass)
    assert not directory(hass).history_complete
    assert "board_history_lost_store" in issues(hass)
    # Only an explicit decision ends it.
    actions = services(hass)
    asyncio.run(actions.async_call(DOMAIN, "accept_board_history", {}))
    hass.settle()
    assert directory(hass).history_complete
    assert "board_history_lost_store" not in issues(hass)
    assert directory(hass).racks["rack 2"].mode == "legacy"
    hass.data.clear()
    setup(hass)
    assert directory(hass).history_complete


def test_a_malformed_record_marks_the_history_damaged(hass):
    healthy(hass)
    setup(hass)()
    for key in (STORAGE_KEY, MIRROR_KEY):
        hass.storage_backend[key]["boards"][KEY["r2"]]["first_row"] = "seven"
    hass.data.clear()
    setup(hass, vouch=False)
    d = directory(hass)
    assert not d.history_complete
    assert d.known[KEY["1b"]].first_row == 7, "the valid records are kept"
    assert "board_history_lost_store" in issues(hass)


def test_a_record_stored_before_the_h_field_still_loads_without_limits(hass):
    healthy(hass)
    setup(hass)()
    for key in (STORAGE_KEY, MIRROR_KEY):
        for record in hass.storage_backend[key]["boards"].values():
            record.pop("strand_ma"), record.pop("din_column")
    hass.data.clear()
    setup(hass, vouch=False)
    d = directory(hass)
    assert d.history_complete, "an older record is not damage"
    assert d.known[KEY["r2"]].first_row == 0 and d.known[KEY["r2"]].strand_ma is None
    assert d.boards[KEY["r2"]].status == "unverified", "until a fresh report says its limits"


def test_a_doubt_is_stored_and_must_be_a_flag(hass):
    healthy(hass)
    setup(hass)()
    for key in (STORAGE_KEY, MIRROR_KEY):
        hass.storage_backend[key]["boards"][KEY["r2"]]["suspect"] = True
    hass.data.clear()
    setup(hass, vouch=False)
    assert directory(hass).known[KEY["r2"]].suspect, "kept across a restart"
    assert directory(hass).boards[KEY["r2"]].status == "unverified"
    for key in (STORAGE_KEY, MIRROR_KEY):
        hass.storage_backend[key]["boards"][KEY["r2"]]["suspect"] = "yes"
    hass.data.clear()
    setup(hass, vouch=False)
    assert not directory(hass).history_complete


@pytest.mark.parametrize(
    "bad",
    [
        {"strand_ma": 750},
        {"din_column": 7},
        {"strand_ma": -1},
        {"strand_ma": 0, "din_column": 7},  # Gustav: -280 mA maximum illumination
        {"strand_ma": 1, "din_column": 7},  # -273 mA
        {"strand_ma": 39, "din_column": 7},  # below standing (40 LEDs)
        {"strand_ma": 750, "din_column": 3},  # neither end of the row
    ],
)
def test_half_a_limits_pair_marks_the_history_damaged(hass, bad):
    healthy(hass)
    setup(hass)()
    for key in (STORAGE_KEY, MIRROR_KEY):
        record = hass.storage_backend[key]["boards"][KEY["r2"]]
        record.pop("strand_ma"), record.pop("din_column")
        record.update(bad)
    hass.data.clear()
    setup(hass, vouch=False)
    assert not directory(hass).history_complete


@pytest.mark.parametrize("payload", [{"boards": []}, {"generation": "x", "boards": {}}, [1]])
def test_a_store_of_the_wrong_shape_is_damaged(hass, payload):
    hass.storage_backend = {}
    for key in (STORAGE_KEY, MIRROR_KEY):
        hass.storage_backend[key] = payload
    setup(hass)
    assert not directory(hass).history_complete


def test_a_first_install_is_complete(hass):
    add_board(hass, "r2", version="0.0.47 (ESPHome 2026.12.0)", entity=False)
    setup(hass)
    d = directory(hass)
    assert d.history_complete and d.topology_complete
    assert d.racks["rack 2"].mode == "legacy"
    assert issues(hass) == set()


def test_accepting_history_is_refused_while_the_store_is_unreadable(hass):
    from homeassistant.exceptions import HomeAssistantError

    hass.storage_load_error = OSError("transient")
    setup(hass)
    actions = services(hass)
    with pytest.raises(HomeAssistantError):
        asyncio.run(actions.async_call(DOMAIN, "accept_board_history", {}))


def test_recovering_the_history_alone_is_announced(hass):
    from homeassistant.helpers import dispatcher

    healthy(hass)
    setup(hass)()
    hass.data.clear()
    hass.storage_load_error = OSError("transient")
    setup(hass)  # every board seen and vouched for again
    assert not directory(hass).history_complete
    before = directory(hass)
    calls = []
    dispatcher.async_dispatcher_connect(hass, SIGNAL_BOARDS, lambda: calls.append(1))
    hass.storage_load_error = None
    fire_timers(hass, 10)
    after = directory(hass)
    assert (before.boards, before.racks, before.unplaced) == (
        after.boards,
        after.racks,
        after.unplaced,
    )
    assert after.history_complete
    assert calls == [1]


def directory_of(hass):
    return hass.data["cellar_tracker_board_directory"]


def test_a_half_written_change_undone_before_its_retry_is_still_written(hass):
    """A -> B (primary written, mirror failed) -> A: the copies disagree, so
    the directory stays dirty until both hold A again; a restart restores A."""
    healthy(hass)
    setup(hass)
    entity = "sensor.winerackr2led_display_state"
    original = hass.states._states[entity]

    def move(state):
        hass.states._states[entity] = state
        hass.bus.deliver("state_changed", {"entity_id": entity})
        hass.settle()
        vouch_all(hass)

    hass.storage_write_fails = {MIRROR_KEY}
    move(report(first=7))  # B: Rack 1 H-N
    # Seen before vouched for, B first wrote the doubt (Known.suspect); the
    # retry writes B itself.
    fire_timers(hass, 10)
    assert stored(hass)[KEY["r2"]]["location"] == "rack 1", "primary took B"
    assert stored(hass, MIRROR_KEY)[KEY["r2"]]["location"] == "rack 2"
    move(original)  # back to A before the retry
    assert directory_of(hass).dirty, "the copies disagree"
    hass.storage_write_fails = None
    fire_timers(hass)  # the retry, whatever its back-off has reached
    assert not directory_of(hass).dirty
    hass.data.clear()  # restart
    setup(hass, vouch=False)
    assert directory(hass).known[KEY["r2"]].location == "rack 2"


# --- re-review of db3ca2a: a doubt across a storage recovery ------------------------


def _known(key="k", **kw) -> Known:
    return Known(key, "winerack1aled", "reporting", **kw)


TRUSTED_1A = dict(
    location="rack 1", first_row=0, row_count=7, rack_rows=14, cols=13, strand_ma=1300, din_column=1
)


def test_reconciling_keeps_a_doubt_seen_without_the_stored_records():
    stored = {"k": _known(**TRUSTED_1A)}
    seen = {"k": _known(suspect=True)}
    out = _reconcile(stored, seen)["k"]
    assert out.suspect, "the doubt this run saw survives"
    assert out.strand_ma == 1300 and out.location == "rack 1", "placement kept, in doubt"


def test_reconciling_keeps_a_stored_doubt_when_the_board_was_only_seen_offline():
    stored = {"k": _known(**TRUSTED_1A, suspect=True)}
    seen = {"k": _known()}
    assert _reconcile(stored, seen)["k"].suspect


def test_reconciling_lets_a_fresh_placement_supersede_the_stored_one():
    stored = {"k": _known(**TRUSTED_1A, suspect=True)}
    fresh = _known(**{**TRUSTED_1A, "strand_ma": 1500})
    out = _reconcile(stored, {"k": fresh})["k"]
    assert out == fresh, "vouched for during the outage: newer than the stored record"


def report_1500(first=0) -> str:
    return format_report(
        Report("Rack 1", first, 7, 14, 13, 0x8FA21C04, 1, 0, 0, 0xB78AB558,
               100, 100, (255, 140, 40), False, strand_ma=1500, din_column=1)
    )  # fmt: skip


def _outage_reflash_1a(hass):
    """Stored: 1A at 1300 mA. Home Assistant restarts with the store
    unreadable and 1A reflashed to 1500 mA."""
    healthy(hass)
    setup(hass)()
    assert stored(hass)[KEY["1a"]]["strand_ma"] == 1300
    hass.data.clear()
    hass.storage_load_error = OSError("transient")
    hass.states._states["sensor.winerack1aled_display_state"] = report_1500()
    setup(hass, vouch=False)
    assert not directory(hass).history_complete
    assert directory(hass).known[KEY["1a"]].suspect


def _recover(hass):
    hass.storage_load_error = None
    fire_timers(hass, 10)
    assert directory(hass).history_complete


def _unavailable(hass, name):
    entity = f"sensor.winerack{name}led_display_state"
    hass.states._states[entity] = "unavailable"
    hass.bus.deliver("state_changed", {"entity_id": entity})
    hass.settle()


def test_a_reflash_seen_during_a_storage_outage_stays_in_doubt(hass):
    """Gustav's sequence: unreadable store, 1A reflashed to 1500 mA and in
    doubt, unavailable before its probe completes, the store readable again:
    the stored 1300 mA must not come back trusted."""
    _outage_reflash_1a(hass)
    _unavailable(hass, "1a")
    _recover(hass)
    known = directory(hass).known[KEY["1a"]]
    assert known.suspect and known.strand_ma == 1300
    status = directory(hass).boards[KEY["1a"]]
    assert status.suspect and status.status == "unavailable"
    hass.settle()
    assert stored(hass)[KEY["1a"]]["suspect"] is True, "persisted"
    hass.data.clear()
    setup(hass, vouch=False)
    assert directory(hass).known[KEY["1a"]].suspect, "and still there after a reload"


def test_a_fresh_confirmation_during_the_outage_supersedes_the_stored_limits(hass):
    _outage_reflash_1a(hass)
    vouch_all(hass)  # 1A's 1500 mA report vouched for while the store is unreadable
    _recover(hass)
    known = directory(hass).known[KEY["1a"]]
    assert not known.suspect and known.strand_ma == 1500
    hass.settle()
    assert stored(hass)[KEY["1a"]]["strand_ma"] == 1500
    assert not stored(hass)[KEY["1a"]].get("suspect")
    hass.data.clear()
    setup(hass, vouch=False)
    assert directory(hass).known[KEY["1a"]].strand_ma == 1500
    assert directory(hass).boards[KEY["1a"]].status == "reporting"
