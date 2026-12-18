"""Stage 4B: commands reach the boards through their ESPHome actions (0.0.48).

The link's own dispatcher (board_dispatch.BoardDispatch) against mocked
ESPHome actions: each board's ``esphome.<node>_<action>`` runs the board
model and publishes its Display state, as the firmware does. Calls may fail,
be delayed (queued, not yet run), find the board gone, or outlive a reload.
"""

from __future__ import annotations

import types

import pytest
from test_board_directory import KEY
from test_board_link import Cellar

from cellar_tracker.board_power import RETRY_AFTER, Want
from cellar_tracker.board_protocol import (
    Levels,
    Locate,
    Manual,
    Open,
    Paint,
    Probe,
    SetLevels,
)
from conftest import FakeServices

LV = Levels(60, 100, (255, 140, 40))
DARK2 = "." * 49
ROW2 = "U" * 7 + "." * 42


def command_of(action, data):
    """The board_protocol command an ESPHome action call stands for."""
    boot = int(data["boot"], 16)
    if action in ("probe_v2", "open_v2"):
        return (Probe if action == "probe_v2" else Open)(boot, data["nonce"])
    session = int(data["session"])
    if action == "manual_v2":
        return Manual(boot, data["pseq"], data["manual"], session=session)
    levels = Levels(
        data["level"],
        data["locate_level"],
        (data["ambient_r"], data["ambient_g"], data["ambient_b"]),
    )
    if action == "levels_v2":
        return SetLevels(boot, data["lseq"], levels, session=session)
    if action == "locate_v2":
        return Locate(
            boot, data["pseq"], data["lseq"], data["grid"], data["bin_id"],
            (data["r"], data["g"], data["b"]), data["seconds"], levels, session=session,
        )  # fmt: skip
    return Paint(
        boot, data["pseq"], data["lseq"], data["grid"], data["replace"], levels, session=session
    )


class Esphome:
    """Each board's v2 actions, registered as the ESPHome integration does."""

    ACTIONS = ("paint_v2", "locate_v2", "levels_v2", "manual_v2", "probe_v2", "open_v2")

    def __init__(self, cellar: Cellar):
        self.cellar = cellar
        hass = cellar.hass
        hass.services = FakeServices(hass)
        entries = {}
        hass.config_entries = types.SimpleNamespace(async_get_entry=entries.get)
        from homeassistant.helpers import device_registry as dr

        self.raising: set[str] = set()
        #: Boards that take their commands but whose report is held back.
        self.silent: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        #: What each board was actually given: (board, command).
        self.given: list[tuple[str, object]] = []
        for name in cellar.models:
            entry_id = f"esphome_{name}"
            entries[entry_id] = types.SimpleNamespace(
                domain="esphome", data={"device_name": f"winerack{name}led"}
            )
            dr.async_get(hass).devices[f"dev_{name}"].config_entries = {entry_id}
            for action in self.ACTIONS:
                hass.services.async_register(
                    "esphome", f"winerack{name}led_{action}", self._handler(name, action)
                )

    def _handler(self, name, action):
        async def handle(call):
            self.calls.append((name, action))
            if name in self.raising:
                raise RuntimeError(f"winerack{name}led is not connected")
            board = self.cellar.models[name]
            command = command_of(action, call.data)
            self.given.append((name, command))
            board.accept(command)
            if name in self.silent:
                return
            # The firmware publishes; the outer settle runs what that starts.
            entity = f"sensor.winerack{name}led_display_state"
            self.cellar.hass.states._states[entity] = board.reports[-1]
            self.cellar.hass.bus.deliver("state_changed", {"entity_id": entity})

        return handle

    def register(self, name):
        for action in self.ACTIONS:
            self.cellar.hass.services.async_register(
                "esphome", f"winerack{name}led_{action}", self._handler(name, action)
            )

    def unregister(self, name):
        for action in self.ACTIONS:
            self.cellar.hass.services.registered.pop(("esphome", f"winerack{name}led_{action}"))


def live() -> tuple[Cellar, Esphome]:
    cellar = Cellar(connect=False)  # no injected sender: the real dispatcher
    esphome = Esphome(cellar)
    cellar.owned_all()
    return cellar, esphome


def want_r2(cellar, grid=ROW2):
    cellar.link.ctrl.want("Rack 2", Want(grid, None, LV))


R2 = KEY["r2"]


def test_boards_are_established_and_opened_through_their_esphome_actions():
    cellar, esphome = live()
    sent = {(name, action) for name, action in esphome.calls}
    for name in ("1a", "1b", "r2"):
        assert (name, "probe_v2") in sent and (name, "open_v2") in sent
    assert {a for _, a in esphome.calls} <= {"probe_v2", "open_v2"}, "nothing asked yet"


def test_a_wanted_picture_is_sent_and_confirmed():
    cellar, esphome = live()
    want_r2(cellar)
    cellar.ticks(3)
    assert cellar.models["r2"].grid == ROW2.upper()
    assert cellar.link.ctrl.delivery(R2) == "confirmed"
    assert ("r2", "paint_v2") in esphome.calls


def test_no_sequenced_command_before_the_session_is_owned():
    cellar = Cellar(connect=False)
    esphome = Esphome(cellar)
    want_r2(cellar)
    cellar.ticks(1)
    firsts = [a for n, a in esphome.calls if n == "r2"]
    assert firsts and firsts[0] == "probe_v2"
    before_open = firsts[: firsts.index("open_v2")] if "open_v2" in firsts else firsts
    assert set(before_open) <= {"probe_v2"}


def test_a_failing_call_keeps_the_reservation_and_is_sent_again():
    cellar, esphome = live()
    esphome.raising.add("r2")
    want_r2(cellar)
    cellar.ticks(2)
    ctrl = cellar.link.ctrl
    assert cellar.link.dispatch.failed >= 1
    assert ctrl.delivery(R2) == "pending"
    assert ctrl.range(R2).high > 0.0, "the picture that may have landed stays reserved"
    esphome.raising.clear()
    cellar.ticks(int(RETRY_AFTER) + 2)
    assert ctrl.delivery(R2) == "confirmed", "the retry got through"


def test_a_board_whose_actions_are_gone_keeps_its_reservation():
    cellar, esphome = live()
    esphome.unregister("r2")
    want_r2(cellar)
    cellar.ticks(2)
    assert cellar.link.dispatch.failed >= 1
    assert cellar.link.ctrl.delivery(R2) == "pending"
    assert cellar.link.ctrl.range(R2).high > 0.0


def test_a_delayed_call_for_a_lost_session_is_dropped_not_sent():
    cellar, esphome = live()
    want_r2(cellar)
    cellar.clock.now += 1.0
    cellar.link.send_due()  # queued, not yet run
    # Meanwhile another controller opens a session on rack 2.
    board = cellar.models["r2"]
    board.accept(Open(board.boot, 999))
    cellar.publish("r2")  # this run's session is lost
    calls = len(esphome.calls)
    cellar.hass.settle()
    assert cellar.link.dispatch.dropped >= 1
    assert ("r2", "paint_v2") not in esphome.calls[calls:]
    assert board.grid != ROW2.upper()


def test_a_reload_drops_every_queued_call():
    cellar, esphome = live()
    want_r2(cellar)
    cellar.clock.now += 1.0
    cellar.link.send_due()  # queued
    old = cellar.link
    cellar.unload()
    calls = len(esphome.calls)
    cellar.hass.settle()
    assert esphome.calls[calls:] == [], "an unloaded link sends nothing"
    assert old.dispatch.closed


def test_a_board_going_unavailable_while_its_call_waits():
    cellar, esphome = live()
    want_r2(cellar)
    cellar.clock.now += 1.0
    cellar.link.send_due()
    esphome.raising.add("r2")  # ESPHome cannot reach it any more
    cellar.set_state("r2", "unavailable")  # the queued call runs, and fails
    ctrl = cellar.link.ctrl
    assert ctrl.delivery(R2) == "offline"
    assert ctrl.range(R2).high > 0.0, "everything it may hold stays reserved"


def test_each_command_is_sent_once_retries_aside():
    cellar, esphome = live()
    for grid in (ROW2, DARK2, ROW2):
        want_r2(cellar, grid)
        cellar.ticks(1)
    cellar.ticks(3)
    given = [c for n, c in esphome.given if n == "r2" and not isinstance(c, (Probe, Open))]
    assert given, "something was painted"
    assert len(given) == len(set(given)), "no command twice"
    assert cellar.link.dispatch.failed == 0 and cellar.link.ctrl.retries == 0
    assert cellar.link.ctrl.delivery(R2) == "confirmed"


@pytest.mark.parametrize("name", ["1a", "1b"])
def test_rack1_boards_get_their_own_node(name):
    cellar, esphome = live()
    cellar.link.ctrl.want("Rack 1", Want("U" * 182, None, LV))
    cellar.ticks(3)
    assert (name, "paint_v2") in esphome.calls


# --- Gustav, 17:51Z: revalidated right before each call ----------------------------

from cellar_tracker.board_power import WantLocator  # noqa: E402

LOCATED = (255, 255, 255)


def queue(cellar, grid=None, *, locator=None, levels=LV, dt=0.1):
    """Ask rack 2 for something and let the link decide, without running the
    calls yet (they wait in the queue, as behind a slow call)."""
    cellar.clock.now += dt
    cellar.link.ctrl.want("Rack 2", Want(grid or ROW2, locator, levels))
    cellar.link.send_due()


def given_to(esphome, name, since=0):
    return [c for n, c in esphome.given[since:] if n == name]


def test_a_picture_superseded_while_queued_is_dropped_and_lights_off_goes():
    cellar, esphome = live()
    since = len(esphome.given)
    queue(cellar, ROW2)
    queue(cellar, "W" * 7 + "." * 42)
    queue(cellar, DARK2)  # lights off
    cellar.hass.settle()
    paints = [c for c in given_to(esphome, "r2", since) if isinstance(c, Paint)]
    assert [p.grid for p in paints] == [DARK2], "only the newest picture is sent"
    assert cellar.models["r2"].grid == DARK2


def test_levels_and_picture_are_superseded_separately():
    cellar, esphome = live()
    since = len(esphome.given)
    queue(cellar, ROW2)  # picture and levels
    queue(cellar, ROW2, levels=Levels(30, 100, (255, 140, 40)))  # levels only
    cellar.hass.settle()
    sent = given_to(esphome, "r2", since)
    assert any(isinstance(c, Paint) and c.grid == ROW2 for c in sent), "picture still needed"
    assert any(isinstance(c, SetLevels) and c.levels.level == 30 for c in sent)
    cellar.ticks(2)
    assert cellar.link.ctrl.delivery(R2) == "confirmed"


def test_a_locator_that_ran_out_in_the_queue_is_never_started():
    cellar, esphome = live()
    since = len(esphome.given)
    until = cellar.clock.now + 2.0
    queue(cellar, ROW2, locator=WantLocator("A2", LOCATED, until, 1))
    cellar.clock.now += 3.0  # the call waited past the hold
    cellar.hass.settle()
    assert not [c for c in given_to(esphome, "r2", since) if isinstance(c, Locate)]
    assert cellar.models["r2"].locator is None


def test_a_queued_locator_is_sent_with_the_hold_it_has_left():
    cellar, esphome = live()
    since = len(esphome.given)
    until = cellar.clock.now + 60.0
    queue(cellar, ROW2, locator=WantLocator("A2", LOCATED, until, 1), dt=0.0)
    cellar.clock.now += 10.0
    cellar.hass.settle()
    (locate,) = [c for c in given_to(esphome, "r2", since) if isinstance(c, Locate)]
    assert locate.seconds == 50


def test_a_queued_call_to_a_board_gone_offline_is_dropped():
    cellar, esphome = live()
    since = len(esphome.given)
    queue(cellar, ROW2)
    entity = "sensor.winerackr2led_display_state"
    cellar.hass.states._states[entity] = "unavailable"
    cellar.hass.bus.deliver("state_changed", {"entity_id": entity})
    cellar.hass.settle()
    assert not [c for c in given_to(esphome, "r2", since) if isinstance(c, Paint)]
    assert cellar.link.dispatch.dropped >= 1
    assert cellar.link.ctrl.range(R2).high > 0.0, "still reserved"


def test_a_slow_board_never_holds_up_the_others():
    """Each board has its own queue: rack 2's call still waiting does not
    keep 1A's from going."""
    cellar, esphome = live()
    since = len(esphome.given)
    cellar.clock.now += 0.1
    cellar.link.ctrl.want("Rack 2", Want(ROW2, None, LV))
    cellar.link.ctrl.want("Rack 1", Want("U" * 182, None, LV))
    cellar.link.send_due()
    waiting = [t for t in cellar.hass.tasks if t.cr_frame.f_locals.get("key") == R2]
    assert waiting, "rack 2 has its own queue"
    for task in waiting:  # rack 2's ESPHome call hangs
        cellar.hass.tasks.remove(task)
        task.close()
    cellar.hass.settle()
    assert [c for c in given_to(esphome, "1a", since) if isinstance(c, Paint)]
    assert given_to(esphome, "1b", since), "1B got what it was admitted"


# --- who drives a rack (docs 8.6) ---------------------------------------------------


def test_a_rack_with_reporting_boards_is_driven_by_the_boards():
    cellar, _ = live()
    assert cellar.link.driver("Rack 1") == "boards"
    assert cellar.link.driver("Rack 2") == "boards"


def test_a_rack_with_only_older_boards_is_driven_through_events():
    from test_board_link import legacy_cellar

    cellar = legacy_cellar()
    assert cellar.link.driver("Rack 1") == "boards"
    assert cellar.link.driver("Rack 2") == "events"


def test_mixed_firmware_on_one_rack_is_driven_by_its_reporting_board_only():
    """1A on 0.0.48, 1B older: rack 1 is the boards' (the blueprint sends it
    nothing, so it never paints 1A), 1B is left alone and its rows stay
    reserved at full white until it reports."""
    from test_board_link import add_older

    cellar = Cellar(boards=("1a", "r2"))
    add_older(cellar, "1b", "on")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()
    link = cellar.link
    assert link.driver("Rack 1") == "boards"
    assert link.ctrl.external_a * 1000 >= 7 * 13 * 6 * 61 * 0.9, "1B's rows held at full white"


def test_with_no_rack_board_known_the_racks_stay_with_the_blueprint():
    cellar = Cellar(boards=())
    assert cellar.link.driver("Rack 1") is None


def test_the_room_left_by_manual_racks_is_what_the_controller_reserves_for_them():
    cellar, _ = live()
    link = cellar.link
    held = link.reserved_for(["Rack 2"])
    spec = link.ctrl.spec(R2)
    assert held == pytest.approx(spec.standing_ma / 1000 + link.ctrl.range(R2).high)


# --- an action from outside the controller on a board it drives ----------------


def test_an_outside_action_on_a_driven_board_is_raised_for_ten_minutes():
    """An older paint blueprint (or an automation) still painting a 0.0.48
    board: its report counts the action, and Repairs says so."""
    from test_board_directory import issues

    from cellar_tracker.board_protocol import Legacy

    cellar, _ = live()
    board = cellar.models["1a"]
    board.accept(Legacy("light_rack", grid="W" * 182))
    cellar.publish("1a")
    cellar.ticks(1)
    assert "board_outside_actions" in issues(cellar.hass)
    cellar.ticks(597)  # ten minutes after the report, less a tick
    assert "board_outside_actions" in issues(cellar.hass)
    cellar.ticks(3)
    assert "board_outside_actions" not in issues(cellar.hass)


# --- who drives while the board history is uncertain (Gustav 19:39Z P1-3) -------


def unreadable_cellar(monkeypatch, boards=()):
    import test_board_link

    original = test_board_link.Hass.__init__

    def broken_store(self):
        original(self)
        self.storage_load_error = OSError("disk")

    monkeypatch.setattr(test_board_link.Hass, "__init__", broken_store)
    return Cellar(boards=boards)


def test_an_unreadable_history_with_no_board_seen_yet_never_falls_back(monkeypatch):
    """Home Assistant starting with the board store unreadable and ESPHome
    not connected yet: no board is known, but that proves nothing. The racks
    stay with the controller (conservatively reserved), not the 0.0.47 path."""
    cellar = unreadable_cellar(monkeypatch)
    from cellar_tracker.board_directory import directory_tracker

    assert not directory_tracker(cellar.hass).history_complete
    assert cellar.link.driver("Rack 1") == "boards"
    assert cellar.link.driver("Rack 2") == "boards"
    assert cellar.link.ctrl.external_a > 14.0, "every row at full white"


def test_the_racks_stay_driven_once_the_history_is_read_and_the_boards_appear(monkeypatch):
    from test_board_directory import add_board

    cellar = unreadable_cellar(monkeypatch)
    cellar.hass.storage_load_error = None
    for name in ("1a", "1b", "r2"):
        from test_board_link import BOOTS, NAMES, model

        cellar.models[name] = model(NAMES[name], BOOTS[name])
        add_board(cellar.hass, name, state=cellar.models[name].reports[-1])
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    from test_board_directory import fire_timers

    fire_timers(cellar.hass, 10)  # the store is read again
    cellar.ticks(30)
    from cellar_tracker.board_directory import directory_tracker

    assert directory_tracker(cellar.hass).history_complete
    assert cellar.link.driver("Rack 1") == "boards"


def test_a_complete_history_with_no_board_keeps_the_0_0_47_path():
    cellar = Cellar(boards=())
    from cellar_tracker.board_directory import directory_tracker

    assert directory_tracker(cellar.hass).history_complete
    assert cellar.link.driver("Rack 1") is None


# --- stale handshakes (Gustav 19:39Z P2-1) ---------------------------------------


def test_a_delayed_duplicate_open_after_ownership_is_dropped():
    """The board opens a new session for every open it accepts, the same
    nonce included: a retry queued behind the open that succeeded would take
    the session this run just got."""
    cellar, esphome = live()
    owned = cellar.link.ctrl.sessions.owned(R2)
    (opened,) = [c for n, c in esphome.given if n == "r2" and isinstance(c, Open)][-1:]
    calls = len(esphome.calls)
    cellar.link.dispatch.send(R2, opened)  # the duplicate, still queued
    cellar.hass.settle()
    assert esphome.calls[calls:] == []
    assert cellar.link.ctrl.sessions.owned(R2) == owned
    assert cellar.models["r2"].session == owned[1]


def test_an_obsolete_probe_is_dropped():
    cellar, esphome = live()
    (probe,) = [c for n, c in esphome.given if n == "r2" and isinstance(c, Probe)][-1:]
    calls = len(esphome.calls)
    cellar.link.dispatch.send(R2, probe)  # answered long ago
    cellar.hass.settle()
    assert esphome.calls[calls:] == []


def test_a_pending_open_still_goes():
    cellar = Cellar(connect=False)
    esphome = Esphome(cellar)
    cellar.ticks(1)
    opens = [c for n, c in esphome.given if isinstance(c, Open)]
    probes = [c for n, c in esphome.given if isinstance(c, Probe)]
    assert opens or probes, "handshakes go while they are the current attempt"
    cellar.owned_all()


# --- a call that never returns (Gustav 19:39Z P2-2) -------------------------------


def test_a_call_that_never_returns_times_out_and_holds_up_no_other_board(monkeypatch):
    import asyncio

    from cellar_tracker import board_dispatch

    monkeypatch.setattr(board_dispatch, "CALL_TIMEOUT", 0.2)
    cellar, esphome = live()
    loop_times: dict[str, float] = {}
    hung = esphome._handler

    def handler(name, action):
        inner = hung(name, action)

        async def handle(call):
            if name == "r2" and action == "paint_v2":
                loop_times["r2"] = asyncio.get_running_loop().time()
                await asyncio.Event().wait()  # never returns
            if name == "1a" and action == "paint_v2":
                loop_times["1a"] = asyncio.get_running_loop().time()
            await inner(call)

        return handle

    for name in ("1a", "r2"):
        cellar.hass.services.async_register(
            "esphome", f"winerack{name}led_paint_v2", handler(name, "paint_v2")
        )
    cellar.clock.now += 1.0
    cellar.link.ctrl.want("Rack 2", Want(ROW2, None, LV))
    cellar.link.ctrl.want("Rack 1", Want("U" * 182, None, LV))
    cellar.link.send_due()
    tasks = list(cellar.hass.tasks)
    cellar.hass.tasks.clear()

    async def together():
        await asyncio.gather(*tasks)

    asyncio.run(together())
    assert loop_times["1a"] < loop_times["r2"] + 0.2, "1A was not held up by rack 2"
    dispatch = cellar.link.dispatch
    assert dispatch.timed_out == 1
    assert cellar.link.ctrl.outstanding(R2), "its outcome is unknown: still reserved"


def test_the_call_history_is_bounded():
    from cellar_tracker.board_dispatch import HISTORY

    cellar, esphome = live()
    for i in range(HISTORY + 20):
        want_r2(cellar, ROW2 if i % 2 else DARK2)
        cellar.ticks(1)
    dispatch = cellar.link.dispatch
    assert len(dispatch.calls) == HISTORY
    assert dispatch.made > HISTORY


def test_superseded_work_does_not_pile_up_behind_a_slow_board():
    from cellar_tracker.board_dispatch import MAX_QUEUED

    cellar, esphome = live()
    for i in range(3 * MAX_QUEUED):
        queue(cellar, ROW2 if i % 2 else DARK2)
    assert len(cellar.link.dispatch._queues[R2]) <= MAX_QUEUED
    cellar.hass.settle()
    assert given_to(esphome, "r2")[-1].grid == (ROW2 if (3 * MAX_QUEUED - 1) % 2 else DARK2)


# --- what the dispatcher tells the controller's diagnostics (stage 5, 8.7) ------


def test_a_call_made_is_counted_and_timed_from_the_call():
    cellar, esphome = live()
    want_r2(cellar)
    cellar.ticks(3)
    h = cellar.link.ctrl.health(R2, cellar.clock.now)
    assert h["delivery"] == "confirmed"
    assert h["sent"] >= 1
    assert h["last_confirmation_ms"] is not None and h["last_confirmation_ms"] < 5000


def test_a_failing_call_is_a_dispatch_failure_with_its_reason():
    cellar, esphome = live()
    esphome.raising.add("r2")
    want_r2(cellar)
    cellar.ticks(2)
    h = cellar.link.ctrl.health(R2, cellar.clock.now)
    assert h["pending_reason"] == "dispatch_failed"
    assert h["last_failure_reason"] == "call_failed"
    assert h["failed"] >= 1


def test_a_missing_action_is_a_dispatch_failure_with_its_reason():
    cellar, esphome = live()
    esphome.unregister("r2")
    want_r2(cellar)
    cellar.ticks(2)
    h = cellar.link.ctrl.health(R2, cellar.clock.now)
    assert h["pending_reason"] == "dispatch_failed"
    assert h["last_failure_reason"] == "no_action"


# --- review of 09d111f, P2-2: every queue drop reaches the board's diagnostics


def dropped(cellar):
    return cellar.link.ctrl.health(R2, cellar.clock.now)["dropped"]


def test_a_command_superseded_in_the_queue_is_counted_for_its_board():
    cellar, esphome = live()
    before = cellar.link.dispatch.dropped
    queue(cellar, ROW2)
    queue(cellar, "W" * 7 + "." * 42)
    queue(cellar, DARK2)
    cellar.hass.settle()
    assert cellar.link.dispatch.dropped > before
    assert dropped(cellar) == cellar.link.dispatch.dropped - before
    h = cellar.link.ctrl.health(R2, cellar.clock.now)
    assert h["slow_confirmations"] == 0


def test_a_locator_that_ran_out_in_the_queue_is_counted_for_its_board():
    cellar, esphome = live()
    queue(cellar, ROW2, locator=WantLocator("A2", LOCATED, cellar.clock.now + 2.0, 1))
    cellar.clock.now += 3.0
    cellar.hass.settle()
    assert dropped(cellar) >= 1


def test_a_call_dropped_for_a_board_gone_offline_is_counted_for_it():
    cellar, esphome = live()
    queue(cellar, ROW2)
    entity = "sensor.winerackr2led_display_state"
    cellar.hass.states._states[entity] = "unavailable"
    cellar.hass.bus.deliver("state_changed", {"entity_id": entity})
    cellar.hass.settle()
    assert dropped(cellar) >= 1


def test_a_full_queue_counts_every_drop_for_its_board():
    from cellar_tracker.board_dispatch import MAX_QUEUED

    cellar, esphome = live()
    before = cellar.link.dispatch.dropped
    for i in range(3 * MAX_QUEUED):
        queue(cellar, ROW2 if i % 2 else DARK2)
    cellar.hass.settle()
    assert dropped(cellar) == cellar.link.dispatch.dropped - before


def test_calls_that_failed_for_a_missing_action_are_not_queued():
    """Re-review of 58e9c4d: 62 s of a missing ESPHome action. Every
    attempt completed as a failure: none is queued, none was sent; the
    failure counts from the first failed call; the reservation stays."""
    cellar, esphome = live()
    sent = cellar.link.ctrl.health(R2, cellar.clock.now)["sent"]  # probe and open
    esphome.unregister("r2")
    want_r2(cellar)
    cellar.ticks(1)
    first = cellar.link.ctrl.health(R2, cellar.clock.now)["last_failure_at"]
    cellar.ticks(61)
    h = cellar.link.ctrl.health(R2, cellar.clock.now)
    assert h["sent"] == sent, "no call made since"
    assert h["failed"] >= 2
    assert h["queued"] == 0 and h["unanswered"] == 0
    assert h["queued_since"] is None
    assert h["pending_reason"] == "dispatch_failed"
    assert h["failing_since"] == first
    assert cellar.link.ctrl.range(R2).high > 0.0, "kept reserved"


def test_a_resolved_dispatch_failure_raises_nothing_for_a_later_request():
    """Re-review of c9600dc, P2, with the Repairs lifecycle: A called and
    taken, its report held back; its retry fails (no ESPHome action); A's
    report arrives: confirmed. At 90 s B cannot be called either: Repairs
    comes 60 s after B's own failure, not at once from the old one."""
    from test_board_unconfirmed import raised

    cellar, esphome = live()
    esphome.silent.add("r2")
    want_r2(cellar)
    cellar.ticks(1)
    esphome.unregister("r2")
    cellar.ticks(6)  # the same-number retry fails: no action
    assert cellar.link.ctrl.health(R2, cellar.clock.now)["pending_reason"] == "dispatch_failed"
    esphome.register("r2")
    esphome.silent.discard("r2")
    cellar.publish("r2")  # A's report, late
    assert cellar.link.ctrl.delivery(R2) == "confirmed"
    assert cellar.link.ctrl.health(R2, cellar.clock.now)["pending_reason"] is None
    cellar.ticks(83)
    assert not raised(cellar)
    esphome.unregister("r2")  # B cannot be called
    want_r2(cellar, "W" * 7 + "." * 42)
    cellar.ticks(1)
    h = cellar.link.ctrl.health(R2, cellar.clock.now)
    assert h["pending_reason"] == "dispatch_failed"
    failed = h["failing_since"]
    assert failed is not None and failed >= cellar.clock.now - 1, "B's own failure"
    while cellar.clock.now < failed + 59:
        cellar.ticks(1)
        assert not raised(cellar), cellar.clock.now - failed
    cellar.ticks(2)
    assert raised(cellar)
    esphome.register("r2")
    cellar.ticks(70)
    assert cellar.link.ctrl.delivery(R2) == "confirmed"
    assert not raised(cellar), "cleared once confirmed"
