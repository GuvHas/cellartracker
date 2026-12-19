"""Stage 4A: the power controller's lifecycle in Home Assistant (0.0.48).

board_link follows the board directory (discovery), each reporting board's
Display state (reports, boot freshness, sessions), availability, and the
integration's own lifecycle (setup, reload, unload) - and sends nothing to
any board: command dispatch stays disconnected until stage 4B. Probes and
opens go to an injected sender that only these tests connect.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_board_directory import KEY, RACKS, Hass, add_board
from test_board_directory import setup as setup_directory

from cellar_tracker.board_directory import SIGNAL_BOARDS, directory
from cellar_tracker.board_link import (
    TICK,
    async_setup_board_link,
    board_link,
    board_specs,
    full_white_row_ma,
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
        spec.rack.cols, boot, (255, 140, 40), LOCATE, int(spec.strand_ma),
        FIRMWARE_DIN.get(spec.key, 1),
    )  # fmt: skip


#: The shipped boards' din_column.
FIRMWARE_DIN = {"1A": 1, "1B": 1, "R2": 7}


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

    def __init__(self, *, boards=("1a", "1b", "r2"), connect=True, disabled=(), specs=None):
        self.hass = Hass()
        self.clock = Clock()
        self.racks = list(RACKS)
        specs = {**NAMES, **(specs or {})}
        self.models = {name: model(specs[name], BOOTS[name]) for name in boards}
        self.sent: list[tuple[str, object]] = []
        for name in boards:
            add_board(
                self.hass, name, state=self.models[name].reports[-1],
                entity_disabled=name in disabled,
            )  # fmt: skip
        self.unload_directory = setup_directory(self.hass, lambda: self.racks, vouch=False)
        self.unload = self.link_up(connect)

    def link_up(self, connect=True):
        return async_setup_board_link(
            self.hass, lambda: self.racks, lambda: 14.0,
            self.send if connect else None, self.clock,
        )  # fmt: skip

    def reload(self, connect=True):
        self.unload()
        self.unload_directory()
        self.unload_directory = setup_directory(self.hass, lambda: self.racks, vouch=False)
        self.unload = self.link_up(connect)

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
    assert ctrl.spec(KEY["r2"]).din_column == 7, "as its fresh report says"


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
    assert ctrl.external_a * 1000 == pytest.approx(7 * 74 * 61), "its rows, at full white"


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


def test_full_white_includes_standing_current():
    assert full_white_row_ma(13) == 74 * 61
    assert full_white_row_ma(7) == 40 * 61
    assert full_white_row_ma(4) == 23 * 61, "the 1403 mA of a 23-LED row"


def test_a_legacy_rack_is_one_legacy_spec_over_all_its_rows():
    from cellar_tracker.board_topology import Directory, RackStatus

    result = Directory(
        racks={
            "rack 2": RackStatus("rack 2", "legacy", frozenset(), frozenset(), ()),
            "rack 1": RackStatus("rack 1", "unknown", frozenset(), frozenset(range(14)), ()),
        }
    )
    specs, external = board_specs(result, RACKS)
    assert [(s.key, s.legacy, s.row_count, s.din_column, s.strand_ma) for s in specs] == [
        ("rack:rack 2", True, 7, None, 40 * 61)
    ], "older firmware reports no limit: full white"
    assert external * 1000 == pytest.approx(14 * 74 * 61), "rack 1's rows, no board yet"


def legacy_rack_2(*older):
    """Rack 2 settled as legacy; ``older``: (firmware or None if the board is
    gone, ...) for each older board the directory knows."""
    from cellar_tracker.board_topology import LEGACY, BoardStatus, Directory, Known, RackStatus

    known, boards = {}, {}
    for n, firmware in enumerate(older):
        key = f"mac:older{n}"
        known[key] = Known(key, f"older{n}", LEGACY)
        if firmware is not None:
            boards[key] = BoardStatus(key, f"older{n}", "legacy", LEGACY, firmware=firmware)
    return Directory(
        boards=boards,
        known=known,
        racks={
            "rack 2": RackStatus("rack 2", "legacy", frozenset(), frozenset(), ()),
            "rack 1": RackStatus("rack 1", "unknown", frozenset(), frozenset(range(14)), ()),
        },
    )


@pytest.mark.parametrize(
    ("older", "strand"),
    [
        (("0.0.47", "0.0.40"), 750),  # the shipped limit since 0.0.40
        (("0.0.47", "0.0.39"), 40 * 61),  # one board without a limiter
        (("0.0.47", None), 40 * 61),  # one board gone: its firmware unknown
        (("0.0.47", "custom"), 40 * 61),  # a version that cannot be read
    ],
)
def test_older_boards_with_the_strand_limiter_reserve_within_it(older, strand):
    """Older firmware reports no limit, but every release from 0.0.40 caps
    each strand at the example YAML's limit (1300 mA for a 74-LED row, 750
    for a 40-LED one). Which rack an older board drives is unknown, so the
    cap applies only while every older board the directory knows is present
    on such a release."""
    specs, _ = board_specs(legacy_rack_2(*older), RACKS)
    assert [(s.key, s.strand_ma, s.strand_known) for s in specs] == [
        ("rack:rack 2", strand, False)
    ], "the cap bounds the most; the least stays the standing current"


def test_mixed_firmware_rack2_older_while_rack1_reports():
    cellar = Cellar(boards=("1a", "1b"))
    add_older(cellar, "r2", "on")  # connected (stage 4B: real availability)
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


# --- stage 4A review: trusted limits, unplaced boards, distrust, disabled ----

from cellar_tracker.board_topology import BoardStatus, Directory, RackStatus  # noqa: E402


def test_trusted_limits_and_feed_columns_come_from_the_fresh_reports():
    cellar = Cellar()
    cellar.owned_all()
    ctrl = cellar.link.ctrl
    assert (ctrl.spec(KEY["1a"]).strand_ma, ctrl.spec(KEY["1a"]).din_column) == (1300, 1)
    assert (ctrl.spec(KEY["r2"]).strand_ma, ctrl.spec(KEY["r2"]).din_column) == (750, 7)


def test_an_unknown_strand_limit_is_full_white_with_standing_current():
    result = Directory(
        boards={
            "b": BoardStatus("b", "b", "unavailable", "reporting", "rack 2", frozenset(range(7)))
        },
        racks={"rack 2": RackStatus("rack 2", "unknown", frozenset(), frozenset(range(7)), ())},
    )
    specs, external = board_specs(result, [RACK2])
    assert specs[0].strand_ma == full_white_row_ma(7) == 40 * 61
    assert specs[0].din_column is None and not specs[0].strand_known
    assert specs[0].max_ma == 7 * 40 * 61
    assert external == 0.0


def unplaced_directory(report=None) -> Directory:
    status = BoardStatus("u", "u", "unverified", "reporting", report=report)
    return Directory(
        boards={"u": status},
        racks={"rack 2": RackStatus("rack 2", "unknown", frozenset(), frozenset(range(7)), ())},
        unplaced=frozenset({"u"}),
    )


def test_an_unverified_report_never_lowers_an_unplaced_boards_reservation():
    small = parse_report(model(BoardSpec("x", RACK2, 0, 1, 750.0)).reports[-1])
    _, without = board_specs(unplaced_directory(), [RACK2])
    _, claimed = board_specs(unplaced_directory(small), [RACK2])
    assert claimed == without
    # Its rows unknown, and the board itself at the largest board maximum.
    assert without * 1000 == pytest.approx(2 * 7 * full_white_row_ma(7))


def test_a_known_1a_unplaced_by_a_racks_change_keeps_its_reservation():
    cellar = Cellar()
    cellar.owned_all()
    cellar.racks[0] = Rack("Rack 1", 14, 12)  # resized: 1A's placement no longer fits
    cellar.hass.bus.deliver("entity_registry_updated", {"action": "update"})
    cellar.hass.settle()
    ctrl = cellar.link.ctrl
    assert KEY["1a"] in directory(cellar.hass).unplaced
    held = ctrl.external_a
    smaller = model(BoardSpec("1A", Rack("Rack 1", 14, 12), 0, 1, 750.0), BOOTS["1a"] + 1)
    cellar.models["1a"] = smaller  # a delayed report claiming one row
    cellar.publish("1a")
    assert ctrl.external_a >= held, "never lowered by an unverified report"
    assert ctrl.external_a * 1000 >= 14 * full_white_row_ma(13)


def at_max(ctrl, key, spec) -> bool:
    return ctrl.range(key).high * 1000 == pytest.approx(spec.max_illumination_ma)


def held_as_unplaced(ctrl, key, others) -> bool:
    """No longer costed from its reports: reserved as an unplaced board (the
    largest board maximum) and its rows at full white."""
    largest = 14 * 74 * 61
    return (
        key not in ctrl.board_keys()
        and reserved_ma(ctrl) >= others_ma(ctrl, *others) + largest - 1e-6
    )


def test_a_malformed_report_puts_a_dark_board_at_its_maximum_at_once():
    cellar = Cellar()
    cellar.owned_all()
    ctrl, key = cellar.link.ctrl, KEY["1a"]
    assert ctrl.range(key).high == 0.0, "1A dark, as reported"
    others = (KEY["1b"], KEY["r2"])
    cellar.set_state("1a", "v1|garbage")  # one state change
    assert held_as_unplaced(ctrl, key, others)
    cellar.publish("1a")  # valid again: recovered through a fresh probe and open
    assert key not in ctrl.board_keys() or at_max(ctrl, key, ctrl.spec(key)), (
        "not on the strength of one report"
    )
    cellar.ticks(20)
    assert ctrl.session_owned(key) and ctrl.range(key).high == 0.0


def test_an_ambiguous_display_state_puts_the_board_at_its_maximum():
    from homeassistant.helpers import entity_registry as er

    cellar = Cellar()
    cellar.owned_all()
    ctrl, key = cellar.link.ctrl, KEY["1a"]
    er.async_get(cellar.hass).add_entry(
        "sensor.winerack1aled_display_state_2", device_id="dev_1a",
        unique_id=f"{KEY['1a'][4:]}-text_sensor-display_state",
    )  # fmt: skip
    cellar.hass.bus.deliver("entity_registry_updated", {"action": "create"})
    cellar.hass.settle()
    assert directory(cellar.hass).boards[key].status == "ambiguous"
    assert held_as_unplaced(ctrl, key, (KEY["1b"], KEY["r2"]))


@pytest.mark.parametrize("how", ["wrong_dimensions", "unknown_location", "unverified"])
def test_incompatible_or_unverified_geometry_puts_the_board_at_its_maximum(how):
    cellar = Cellar()
    cellar.owned_all()
    ctrl, key = cellar.link.ctrl, KEY["r2"]
    shape = {
        "wrong_dimensions": BoardSpec("X", Rack("Rack 2", 7, 6), 0, 7, 750.0),
        "unknown_location": BoardSpec("R2", Rack("Rack 9", 7, 7), 0, 7, 750.0),
        "unverified": BoardSpec("R2", RACK2, 0, 3, 750.0),
    }[how]
    cellar.models["r2"] = model(shape, BOOTS["r2"])  # same boot: an odd report
    cellar.models["r2"].counter = 99
    cellar.models["r2"]._publish()
    cellar.publish("r2")
    assert directory(cellar.hass).boards[key].status == how
    assert held_as_unplaced(ctrl, key, (KEY["1a"], KEY["1b"]))
    assert ctrl.range(KEY["1a"]).high == 0.0, "1A unaffected"


def probes_to(cellar, key, since=0):
    return [c for k, c in cellar.sent[since:] if k == key]


def test_a_board_disabled_at_startup_with_a_valid_cached_report_stays_offline():
    cellar = Cellar(disabled=("1b",))
    cellar.ticks(20)
    ctrl, key = cellar.link.ctrl, KEY["1b"]
    assert probes_to(cellar, key) == []
    assert key not in cellar.link._reachable
    assert not ctrl.session_owned(key)
    assert directory(cellar.hass).boards[key].status == "disabled"


def test_a_disabled_board_whose_cached_state_changes_stays_offline():
    cellar = Cellar(disabled=("1b",))
    cellar.models["1b"] = model(SPEC_1B, BOOTS["1b"] + 5)
    cellar.publish("1b")
    cellar.ticks(20)
    assert probes_to(cellar, KEY["1b"]) == []
    assert KEY["1b"] not in cellar.link._reachable


def test_disabling_a_board_while_its_probe_is_outstanding_stops_the_probes():
    from homeassistant.helpers import entity_registry as er

    cellar = Cellar()
    cellar.owned_all()
    cellar.models["1b"] = model(SPEC_1B, BOOTS["1b"] + 5)  # restarted: a candidate
    cellar.publish("1b")
    entity = er.async_get(cellar.hass).entities["sensor.winerack1bled_display_state"]
    entity.disabled_by = "user"
    cellar.hass.bus.deliver("entity_registry_updated", {"action": "update"})
    cellar.hass.settle()
    since = len(cellar.sent)
    cellar.ticks(60)
    assert probes_to(cellar, KEY["1b"], since) == []
    assert cellar.link.ctrl.delivery(KEY["1b"]) == "offline"


def test_a_reload_while_a_board_stays_disabled_keeps_it_offline():
    cellar = Cellar(disabled=("1b",))
    cellar.ticks(20)
    cellar.reload()
    cellar.ticks(20)
    assert probes_to(cellar, KEY["1b"]) == []
    assert KEY["1b"] not in cellar.link._reachable


def reserved_ma(ctrl) -> float:
    return ctrl.reserved_a() * 1000


def others_ma(ctrl, *keys) -> float:
    """What the other boards hold reserved, standing current included."""
    return sum(ctrl.range(k).high * 1000 + ctrl.spec(k).standing_ma for k in keys)


def reflash(cellar, name, spec, boot_step=11):
    cellar.models[name] = model(spec, BOOTS[name] + boot_step)
    cellar.publish(name)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (1300.0, 1500.0),  # the old maximum would underestimate the new board
        (1500.0, 750.0),  # a lower claim must not release anything early
    ],
)
def test_a_reflash_with_other_limits_is_reserved_conservatively(before, after):
    cellar = Cellar(specs={"1a": replace(SPEC_1A, strand_ma=before)})
    cellar.owned_all()
    ctrl, key = cellar.link.ctrl, KEY["1a"]
    assert ctrl.spec(key).strand_ma == before
    reflash(cellar, "1a", replace(SPEC_1A, strand_ma=after))
    assert directory(cellar.hass).boards[key].status == "unverified"
    floor = others_ma(ctrl, KEY["1b"], KEY["r2"]) + 7 * max(before, after, 74 * 61)
    assert reserved_ma(ctrl) >= floor - 1e-6, "full white until fresh evidence"
    cellar.ticks(20)  # probed, fresh: the new limit is trusted
    assert directory(cellar.hass).boards[key].status == "reporting"
    assert ctrl.spec(key).strand_ma == after


@pytest.mark.parametrize("change", ["rows", "feed"])
def test_a_reflash_with_other_geometry_or_feed_is_reserved_conservatively(change):
    cellar = Cellar()
    cellar.owned_all()
    ctrl, key = cellar.link.ctrl, KEY["r2"]
    held = reserved_ma(ctrl)
    new = BoardSpec("X", RACK2, 0, 5, 750.0) if change == "rows" else SPEC_R2
    cellar.models["r2"] = model(new, BOOTS["r2"] + 3)
    if change == "feed":
        cellar.models["r2"] = replace(cellar.models["r2"], din_column=1, reports=[])
        cellar.models["r2"]._publish()
    cellar.publish("r2")
    assert directory(cellar.hass).boards[key].status == "unverified"
    assert reserved_ma(ctrl) >= held
    assert reserved_ma(ctrl) >= others_ma(ctrl, KEY["1a"], KEY["1b"]) + 7 * 40 * 61 - 1e-6


# --- hardware doubt survives availability changes (Gustav, 15:26Z) ----------

LARGEST = 14 * 74 * 61  # every row of rack 1 at full white


def doubted(cellar, key, others) -> bool:
    ctrl = cellar.link.ctrl
    return (
        key not in ctrl.board_keys()
        and reserved_ma(ctrl) >= others_ma(ctrl, *others) + LARGEST - 1e-6
    )


def reflashed_1a():
    cellar = Cellar()
    cellar.owned_all()
    reflash(cellar, "1a", replace(SPEC_1A, strand_ma=1500.0))
    assert directory(cellar.hass).boards[KEY["1a"]].status == "unverified"
    return cellar


OTHERS_1A = (KEY["1b"], KEY["r2"])


@pytest.mark.parametrize("how", ["unavailable", "disabled", "missing", "reload"])
def test_hardware_doubt_survives_the_board_going_offline(how):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    cellar = reflashed_1a()
    if how in ("unavailable", "reload"):
        cellar.set_state("1a", "unavailable")
    elif how == "disabled":
        er.async_get(cellar.hass).entities[
            "sensor.winerack1aled_display_state"
        ].disabled_by = "user"
        cellar.hass.bus.deliver("entity_registry_updated", {"action": "update"})
        cellar.hass.settle()
    else:
        dr.async_get(cellar.hass).remove("dev_1a")
        cellar.hass.bus.deliver("device_registry_updated", {"action": "remove"})
        cellar.hass.settle()
    if how == "reload":
        cellar.reload()
    assert doubted(cellar, KEY["1a"], OTHERS_1A), "no new evidence: no release"


def test_hardware_doubt_survives_a_delayed_report_of_the_old_configuration():
    cellar = reflashed_1a()
    old = model(SPEC_1A, BOOTS["1a"])  # the 1300 mA boot, a late report of it
    old.counter = 50
    old._publish()
    cellar.set_state("1a", old.reports[-1])
    assert directory(cellar.hass).boards[KEY["1a"]].status == "unverified"
    assert doubted(cellar, KEY["1a"], OTHERS_1A)


def test_fresh_confirmation_of_the_new_configuration_releases_the_doubt():
    cellar = reflashed_1a()
    cellar.set_state("1a", "unavailable")
    cellar.publish("1a")  # back, still the 1500 mA boot
    assert doubted(cellar, KEY["1a"], OTHERS_1A)
    cellar.ticks(20)  # probed and answered: fresh
    ctrl = cellar.link.ctrl
    assert directory(cellar.hass).boards[KEY["1a"]].status == "reporting"
    assert ctrl.spec(KEY["1a"]).strand_ma == 1500.0
    assert reserved_ma(ctrl) < others_ma(ctrl, *OTHERS_1A) + LARGEST


def test_an_ordinary_offline_board_keeps_its_reservation_without_doubt():
    cellar = Cellar()
    cellar.owned_all()
    ctrl = cellar.link.ctrl
    held = ctrl.range(KEY["1a"])
    cellar.set_state("1a", "unavailable")
    cellar.reload()
    ctrl = cellar.link.ctrl
    assert KEY["1a"] in ctrl.board_keys() and ctrl.spec(KEY["1a"]).strand_ma == 1300.0
    assert ctrl.delivery(KEY["1a"]) == "offline"
    assert held.high <= ctrl.range(KEY["1a"]).high


# --- stage 4B: older firmware's real availability ---------------------------------
#
# A rack the directory settles as legacy is reachable only while every board of
# older firmware the directory knows is present, enabled and connected (one of
# its device's enabled entities holds a state other than unavailable). Which
# older board drives which rack is not known (no report, never inferred from a
# name), so one unreachable older board makes every legacy rack unreachable.


def legacy_cellar(*, light_state="on", second=False):
    cellar = Cellar(boards=("1a", "1b"))
    add_older(cellar, "r2", light_state)
    if second:
        add_older(cellar, "1b", "on", mac="AA:00:00:00:00:B2")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()  # rack 1 placed: rack 2 is the legacy rack
    return cellar


def add_older(cellar, name, light_state, *, mac=None):
    from homeassistant.helpers import entity_registry as er
    from test_board_directory import MACS

    if mac is not None:
        MACS[f"old{name}"] = mac
        name = f"old{name}"
    device = add_board(cellar.hass, name, version="0.0.47 (ESPHome 2026.12.0)", entity=False)
    light = f"light.winerack{name}led_row_a"
    er.async_get(cellar.hass).add_entry(light, device_id=device, unique_id=f"{name}-light-row_a")
    if light_state is not None:
        cellar.hass.states._states[light] = light_state
    return light


def set_light(cellar, name, state):
    light = f"light.winerack{name}led_row_a"
    if state is None:
        cellar.hass.states._states.pop(light, None)
    else:
        cellar.hass.states._states[light] = state
    cellar.hass.bus.deliver("state_changed", {"entity_id": light})
    cellar.hass.settle()


LEGACY_R2 = "rack:rack 2"


def add_entity(cellar, entity_id, device, state, *, platform="esphome", attributes=None):
    import types

    from homeassistant.helpers import entity_registry as er

    er.async_get(cellar.hass).add_entry(
        entity_id, device_id=device, unique_id=f"{entity_id}-uid", platform=platform
    )
    cellar.hass.states._states[entity_id] = types.SimpleNamespace(
        state=state, attributes=attributes or {}
    )
    cellar.hass.bus.deliver("entity_registry_updated", {"action": "create"})
    cellar.hass.settle()


def test_an_unrelated_entity_of_an_older_board_is_no_evidence():
    """Gustav: a template or other integration's entity on the device says
    nothing about the ESPHome connection."""
    cellar = legacy_cellar(light_state="unavailable")
    add_entity(cellar, "sensor.r2_note", "dev_r2", "fine", platform="template")
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline"


def test_an_unknown_state_is_no_evidence():
    cellar = legacy_cellar(light_state="unknown")
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline"


def test_a_restored_state_before_esphome_connects_is_no_evidence():
    """At start-up Home Assistant shows the last state, marked restored,
    until the integration has the entity again."""
    cellar = legacy_cellar(light_state="unavailable")
    add_entity(cellar, "light.winerackr2led_row_b", "dev_r2", "on", attributes={"restored": True})
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline"
    set_light(cellar, "r2", "on")  # ESPHome connected: its light is live
    assert cellar.link.ctrl.delivery(LEGACY_R2) != "offline"


def test_an_older_board_that_is_connected_makes_its_legacy_rack_reachable():
    cellar = legacy_cellar()
    assert cellar.link.ctrl.delivery(LEGACY_R2) != "offline"


@pytest.mark.parametrize("state", ["unavailable", None])
def test_an_older_board_that_is_not_connected_leaves_the_legacy_rack_offline(state):
    cellar = legacy_cellar(light_state=state)
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline"


def test_an_older_board_going_away_and_coming_back_is_followed():
    cellar = legacy_cellar()
    set_light(cellar, "r2", "unavailable")
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline"
    set_light(cellar, "r2", "off")
    assert cellar.link.ctrl.delivery(LEGACY_R2) != "offline", "off is connected"


def test_an_older_board_with_no_entities_is_not_reachable():
    cellar = Cellar(boards=("1a", "1b"))
    add_board(cellar.hass, "r2", version="0.0.47 (ESPHome 2026.12.0)", entity=False)
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline"


def test_a_disabled_older_board_leaves_the_legacy_rack_offline():
    cellar = legacy_cellar()
    from homeassistant.helpers import device_registry as dr

    dr.async_get(cellar.hass).devices["dev_r2"].disabled_by = "user"
    cellar.hass.bus.deliver("device_registry_updated", {"action": "update"})
    cellar.hass.settle()
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline"


def test_a_removed_older_board_leaves_the_legacy_rack_offline():
    cellar = legacy_cellar()
    from homeassistant.helpers import device_registry as dr

    dr.async_get(cellar.hass).remove("dev_r2")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "remove"})
    cellar.hass.settle()
    assert "rack:rack 2" not in cellar.link.ctrl.board_keys() or (
        cellar.link.ctrl.delivery(LEGACY_R2) == "offline"
    )


def test_one_unreachable_older_board_makes_every_legacy_rack_unreachable():
    cellar = legacy_cellar(second=True)
    assert cellar.link.ctrl.delivery(LEGACY_R2) != "offline"
    set_light(cellar, "old1b", "unavailable")
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline", "it may be rack 2's"


def test_a_reload_while_an_older_board_is_unavailable_keeps_it_offline():
    cellar = legacy_cellar()
    set_light(cellar, "r2", "unavailable")
    cellar.reload()
    assert cellar.link.ctrl.delivery(LEGACY_R2) == "offline"
    set_light(cellar, "r2", "on")
    assert cellar.link.ctrl.delivery(LEGACY_R2) != "offline"


def test_an_unloaded_link_ignores_older_boards():
    cellar = legacy_cellar()
    link = cellar.link
    cellar.unload()
    set_light(cellar, "r2", "unavailable")
    assert link.ctrl.delivery(LEGACY_R2) != "offline", "nothing reached the closed link"
