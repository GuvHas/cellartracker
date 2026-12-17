"""Stage 4A: the power controller's lifecycle in Home Assistant (0.0.48).

board_link follows the board directory (discovery), each reporting board's
Display state (reports, boot freshness, sessions), availability, and the
integration's own lifecycle (setup, reload, unload) - and sends nothing to
any board: command dispatch stays disconnected until stage 4B. Probes and
opens go to an injected sender that only these tests connect.
"""

from __future__ import annotations

import pytest
from test_board_directory import KEY, RACKS, Hass, add_board
from test_board_directory import setup as setup_directory

from cellar_tracker.board_directory import SIGNAL_BOARDS, directory
from cellar_tracker.board_link import (
    TICK,
    async_setup_board_link,
    board_link,
    board_specs,
    strand_limit_ma,
)
from cellar_tracker.board_power import BoardPower, BoardSpec
from cellar_tracker.board_protocol import BoardModel, Open, Probe
from cellar_tracker.board_report import parse_report
from cellar_tracker.racks import Rack

RACK1, RACK2 = Rack("Rack 1", 14, 13), Rack("Rack 2", 7, 7)
LOCATE = (150, 120, 0)
SPEC_1A = BoardSpec("1A", RACK1, 0, 7, 1300.0, LOCATE)
SPEC_1B = BoardSpec("1B", RACK1, 7, 7, 1300.0, LOCATE)
SPEC_R2 = BoardSpec("R2", RACK2, 0, 7, 750.0, LOCATE)
BOOT = 0x8FA21C04


def model(spec: BoardSpec, boot: int = BOOT) -> BoardModel:
    return BoardModel(
        spec.rack.location, spec.first_row, spec.row_count, spec.rack.rows,
        spec.rack.cols, boot, (255, 140, 40), LOCATE,
    )  # fmt: skip


def own(ctrl: BoardPower, key: str, board: BoardModel, now: float = 0.0) -> None:
    """Probe, establish and open, as stage 4B's sending will."""
    ctrl.report(key, parse_report(board.reports[-1]), now)
    for _ in range(3):
        for k, command in ctrl.step(now):
            if k == key and isinstance(command, (Probe, Open)):
                board.accept(command)
        ctrl.report(key, parse_report(board.reports[-1]), now)
    assert ctrl.session_owned(key)


# --- the pure controller: reconfiguring keeps what it may -------------------


def test_reconfigure_keeps_an_unchanged_board_and_resets_a_moved_one():
    ctrl = BoardPower([SPEC_1A, SPEC_1B], 14.0)
    a, b = model(SPEC_1A), model(SPEC_1B, BOOT + 1)
    own(ctrl, "1A", a)
    own(ctrl, "1B", b)
    assert ctrl.range("1A").high == 0.0 and ctrl.range("1B").high == 0.0
    moved = BoardSpec("1B", RACK1, 6, 8, 1300.0, LOCATE)
    ctrl.reconfigure([SPEC_1A, moved])
    assert ctrl.range("1A").high == 0.0, "1A unchanged: what it reported still holds"
    assert ctrl.range("1B").high * 1000 == pytest.approx(moved.max_illumination_ma)


def test_reconfigure_forgets_a_removed_board_entirely():
    ctrl = BoardPower([SPEC_1A, SPEC_R2], 14.0)
    r2 = model(SPEC_R2)
    own(ctrl, "R2", r2)
    ctrl.reconfigure([SPEC_1A])
    assert "R2" not in ctrl.board_keys()
    assert ctrl.reports.current("R2") is None
    assert ctrl.sessions.owned("R2") is None
    ctrl.reconfigure([SPEC_1A, SPEC_R2])
    assert ctrl.range("R2").high * 1000 == pytest.approx(SPEC_R2.max_illumination_ma)
    assert not ctrl.session_owned("R2"), "back: established and opened afresh"


def test_reconfigure_sets_the_budget_and_external_reservation():
    ctrl = BoardPower([SPEC_1A], 14.0)
    ctrl.reconfigure([SPEC_1A], budget_a=12.0, external_a=1.5)
    assert ctrl.budget_a == 12.0 and ctrl.external_a == 1.5


def test_a_board_without_a_spec_still_has_its_boot_and_session_followed():
    """An unplaced board's reports establish its boot (the directory trusts a
    placement only from an established boot), before it has a spec."""
    ctrl = BoardPower([], 14.0)
    r2 = model(SPEC_R2)
    ctrl.report("R2", parse_report(r2.reports[-1]), 0.0)
    assert ctrl.reports.candidate("R2") is not None
    for boot, nonce in ctrl.reports.probes_due("R2", 0.0):
        r2.accept(Probe(boot, nonce))
    ctrl.report("R2", parse_report(r2.reports[-1]), 0.0)
    assert ctrl.reports.current("R2") is not None, "established"
    ctrl.reconfigure([SPEC_R2])
    assert ctrl.range("R2").high * 1000 == pytest.approx(SPEC_R2.max_illumination_ma)


# --- in Home Assistant -------------------------------------------------------

NAMES = {"1a": SPEC_1A, "1b": SPEC_1B, "r2": SPEC_R2}
BOOTS = {"1a": 0x1A1A1A1A, "1b": 0x1B1B1B1B, "r2": 0x02020202}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Cellar:
    """Home Assistant with the directory, the link and three board models
    whose Display state is the newest report each published."""

    def __init__(self, *, boards=("1a", "1b", "r2"), connect=True):
        self.hass = Hass()
        self.clock = Clock()
        self.models = {name: model(NAMES[name], BOOTS[name]) for name in boards}
        self.sent: list[tuple[str, object]] = []
        for name in boards:
            add_board(self.hass, name, state=self.models[name].reports[-1])
        self.unload_directory = setup_directory(self.hass, vouch=False)
        self.unload = self.link_up(connect)

    def link_up(self, connect=True):
        return async_setup_board_link(
            self.hass, lambda: RACKS, lambda: 14.0,
            self.send if connect else None, self.clock,
        )  # fmt: skip

    @property
    def link(self):
        return board_link(self.hass)

    def send(self, key, command):
        self.sent.append((key, command))
        name = next(n for n, k in KEY.items() if k == key)
        self.models[name].accept(command)
        self.publish(name)

    def publish(self, name):
        entity = f"sensor.winerack{name}led_display_state"
        self.hass.states._states[entity] = self.models[name].reports[-1]
        self.hass.bus.deliver("state_changed", {"entity_id": entity})
        self.hass.settle()

    def set_state(self, name, state):
        entity = f"sensor.winerack{name}led_display_state"
        self.hass.states._states[entity] = state
        self.hass.bus.deliver("state_changed", {"entity_id": entity})
        self.hass.settle()

    def ticks(self, n=10, seconds=TICK):
        for _ in range(n):
            self.clock.now += seconds
            due = [t for t in self.hass.later if not t[2] and t[0] == TICK]
            for timer in due:
                self.hass.later.remove(timer)
                timer[1](None)
            self.hass.settle()

    def owned_all(self):
        self.ticks(20)
        for name in self.models:
            assert self.link.ctrl.session_owned(KEY[name]), name


def live_timers(hass):
    return [t for t in hass.later if not t[2] and t[0] == TICK]


def state_listeners(hass):
    return [kind for kind, _ in hass.bus.listeners if kind == "state_changed"]


def test_boards_are_established_opened_and_placed_through_the_link():
    cellar = Cellar()
    cellar.owned_all()
    ctrl = cellar.link.ctrl
    assert sorted(ctrl.board_keys()) == sorted(KEY.values()), "placed from fresh reports"
    assert {s.status for s in directory(cellar.hass).boards.values()} == {"reporting"}
    assert ctrl.external_a == 0.0, "every row on a placed board"
    assert ctrl.spec(KEY["r2"]).din_column is None, "feed end never inferred"
    assert ctrl.spec(KEY["1a"]).strand_ma == 1300.0
    assert ctrl.spec(KEY["r2"]).strand_ma == 750.0


def test_nothing_is_sent_to_a_board_in_home_assistant_yet():
    cellar = Cellar(connect=False)
    cellar.ticks(30)
    assert cellar.sent == []
    assert all(m.reports[-1] == m.reports[0] for m in cellar.models.values())
    assert not any(cellar.link.ctrl.session_owned(k) for k in KEY.values())
    assert cellar.link.ctrl.board_keys() == [], "unplaced until a boot is established"
    assert cellar.link.ctrl.external_a > 0, "and reserved outside the boards"


def test_esphome_starting_after_cellartracker_is_discovered():
    cellar = Cellar(boards=())
    # No board has ever been seen: both racks settle as before 0.0.48.
    assert cellar.link.ctrl.board_keys() == ["rack:rack 1", "rack:rack 2"]
    cellar.models["r2"] = model(SPEC_R2, BOOTS["r2"])
    add_board(cellar.hass, "r2")  # the device and its entity, no state yet
    cellar.hass.bus.deliver("entity_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.publish("r2")  # ESPHome connects: the first report
    cellar.ticks(20)
    ctrl = cellar.link.ctrl
    assert ctrl.session_owned(KEY["r2"])
    assert sorted(ctrl.board_keys()) == [KEY["r2"], "rack:rack 1"], "rack 2 confirmed"
    assert ctrl.range(KEY["r2"]).high == 0.0, "costed from its boot picture: dark"


def test_a_reload_leaves_one_listener_one_timer_and_one_link():
    cellar = Cellar()
    cellar.owned_all()
    listeners = len(state_listeners(cellar.hass))
    signals = len(cellar.hass.data["_dispatcher"][SIGNAL_BOARDS])
    old = cellar.link
    for _ in range(3):
        cellar.unload()
        cellar.unload_directory()
        assert live_timers(cellar.hass) == []
        cellar.unload_directory = setup_directory(cellar.hass, vouch=False)
        cellar.unload = cellar.link_up()
    assert old.closed and cellar.link is not old
    assert len(state_listeners(cellar.hass)) == listeners
    assert len(cellar.hass.data["_dispatcher"][SIGNAL_BOARDS]) == signals
    assert len(live_timers(cellar.hass)) == 1


def test_a_second_setup_without_unload_closes_the_first():
    cellar = Cellar()
    first = cellar.link
    cellar.link_up()
    assert first.closed
    assert len(live_timers(cellar.hass)) == 1


def test_callbacks_of_an_unloaded_link_do_nothing():
    cellar = Cellar()
    cellar.owned_all()
    old = cellar.link
    tick, changed = old._tick, old._state_changed
    cellar.models["r2"] = model(SPEC_R2, BOOTS["r2"] + 1)  # restarted: a probe falls due
    cellar.publish("r2")
    assert old.ctrl.reports.candidate(KEY["r2"]) is not None
    cellar.unload()
    cellar.unload = cellar.link_up(connect=False)
    new = cellar.link
    before = len(cellar.sent)
    cellar.clock.now += 60
    tick(None)
    changed(types_event("sensor.winerack1aled_display_state"))
    old.sync()
    assert len(cellar.sent) == before, "the old link sends nothing"
    assert live_timers(cellar.hass) == [t for t in live_timers(cellar.hass) if t[1] == new._tick]


def types_event(entity_id):
    import types

    return types.SimpleNamespace(data={"entity_id": entity_id})


def test_losing_the_session_puts_the_board_at_its_maximum_at_once():
    cellar = Cellar()
    cellar.owned_all()
    ctrl, key = cellar.link.ctrl, KEY["1a"]
    assert ctrl.range(key).high * 1000 < SPEC_1A.max_illumination_ma
    board = cellar.models["1a"]
    board.accept(Open(board.boot, 424242))  # another controller
    cellar.publish("1a")  # one state change, no tick
    assert not ctrl.session_owned(key)
    assert ctrl.range(key).high * 1000 == pytest.approx(SPEC_1A.max_illumination_ma)
    assert ctrl.range(KEY["1b"]).high * 1000 < SPEC_1B.max_illumination_ma, "1B unaffected"


@pytest.mark.parametrize("how", ["unavailable", "disabled", "removed"])
def test_an_unreachable_board_is_offline_and_keeps_its_reservation(how):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    cellar = Cellar()
    cellar.owned_all()
    ctrl, key = cellar.link.ctrl, KEY["1b"]
    held = ctrl.range(key)
    if how == "unavailable":
        cellar.set_state("1b", "unavailable")
    elif how == "disabled":
        er.async_get(cellar.hass).entities[
            "sensor.winerack1bled_display_state"
        ].disabled_by = "user"
        cellar.hass.bus.deliver("entity_registry_updated", {"action": "update"})
        cellar.hass.settle()
    else:
        dr.async_get(cellar.hass).remove("dev_1b")
        cellar.hass.bus.deliver("device_registry_updated", {"action": "remove"})
        cellar.hass.settle()
    assert key in ctrl.board_keys(), "still reserved: never forgotten silently"
    assert ctrl.delivery(key) == "offline"
    assert ctrl.range(key) == held
    sent = len(cellar.sent)
    cellar.ticks(30)
    assert all(k != key for k, _ in cellar.sent[sent:]), "nothing sent to it"
    assert ctrl.delivery(KEY["1a"]) != "offline"


def test_a_board_back_from_unavailable_is_followed_again():
    cellar = Cellar()
    cellar.owned_all()
    cellar.set_state("1b", "unavailable")
    cellar.models["1b"] = model(SPEC_1B, BOOTS["1b"] + 7)  # it restarted
    cellar.publish("1b")
    assert cellar.link.ctrl.delivery(KEY["1b"]) != "offline"
    cellar.ticks(20)
    assert cellar.link.ctrl.session_owned(KEY["1b"])
    assert cellar.link.ctrl.sessions.owned(KEY["1b"])[0] == BOOTS["1b"] + 7


def test_a_forgotten_board_leaves_the_controller():
    import asyncio

    from homeassistant.helpers import device_registry as dr

    from cellar_tracker.board_directory import async_forget_board

    cellar = Cellar()
    cellar.owned_all()
    dr.async_get(cellar.hass).remove("dev_1b")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "remove"})
    cellar.hass.settle()
    assert asyncio.run(async_forget_board(cellar.hass, KEY["1b"]))
    cellar.hass.settle()
    ctrl = cellar.link.ctrl
    assert KEY["1b"] not in ctrl.board_keys()
    assert ctrl.sessions.owned(KEY["1b"]) is None
    assert ctrl.external_a * 1000 == pytest.approx(7 * (1300 + 74)), "its rows, at their maximum"


def test_unloading_takes_the_contested_issue_with_it():
    cellar = Cellar()
    cellar.owned_all()
    board = cellar.models["r2"]
    for i in range(3):
        cellar.clock.now += 10
        board.accept(Open(board.boot, 900 + i))
        cellar.publish("r2")
        cellar.ticks(12)
    from test_board_directory import issues

    assert f"board_session_contested_{KEY['r2']}" in issues(cellar.hass)
    assert not cellar.link.sessions.increases_allowed()
    cellar.unload()
    assert f"board_session_contested_{KEY['r2']}" not in issues(cellar.hass)


# --- specs from the directory (pure) -----------------------------------------


def test_strand_limits_are_the_shipped_firmware_by_row_length():
    assert strand_limit_ma(RACK1) == 1300.0
    assert strand_limit_ma(RACK2) == 750.0
    assert strand_limit_ma(Rack("Rack 3", 5, 4)) == 23 * 60, "unknown length: full white"


def test_a_legacy_rack_is_one_legacy_spec_over_all_its_rows():
    from cellar_tracker.board_topology import Directory, RackStatus

    result = Directory(
        racks={
            "rack 2": RackStatus("rack 2", "legacy", frozenset(), frozenset(), ()),
            "rack 1": RackStatus("rack 1", "unknown", frozenset(), frozenset(range(14)), ()),
        }
    )
    specs, external = board_specs(result, RACKS)
    assert [(s.key, s.legacy, s.row_count, s.din_column) for s in specs] == [
        ("rack:rack 2", True, 7, None)
    ]
    assert external * 1000 == pytest.approx(14 * (1300 + 74)), "rack 1's rows, no board yet"


def test_mixed_firmware_rack2_older_while_rack1_reports():
    cellar = Cellar(boards=("1a", "1b"))
    add_board(cellar.hass, "r2", version="0.0.47 (ESPHome 2026.12.0)", entity=False)
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()
    ctrl = cellar.link.ctrl
    assert sorted(ctrl.board_keys()) == sorted([KEY["1a"], KEY["1b"], "rack:rack 2"])
    legacy = ctrl.spec("rack:rack 2")
    assert legacy.legacy and legacy.row_count == 7 and legacy.din_column is None
    assert ctrl.delivery("rack:rack 2") == "unknown", "nothing sent: at its maximum"
    assert ctrl.range("rack:rack 2").high * 1000 == pytest.approx(legacy.max_illumination_ma)
    assert all(k != "rack:rack 2" for k, _ in cellar.sent), "no probe to older firmware"
