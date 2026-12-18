"""Stage 4B: an older rack's actions go to the paint blueprint as sends.

The power controller decides what an older board (0.0.47 firmware) is sent;
the link fires each send as one ``cellartracker_rack_send`` event, numbered,
and the paint blueprint makes the calls and confirms with
``cellartracker_rack_sent``. Only that confirmation starts the two seconds
(docs/board-protocol.md 8.6; Gustav 2026-12-17 17:51Z item 5).
"""

from __future__ import annotations

import math

import pytest
from test_board_link import legacy_cellar

from cellar_tracker.board_dispatch import legacy_call
from cellar_tracker.board_power import Want
from cellar_tracker.board_protocol import Legacy, Levels
from cellar_tracker.const import EVENT_RACK_SEND, EVENT_RACK_SENT

LV = Levels(60, 100, (255, 140, 40))
ROW2 = "U" * 7 + "." * 42
ALL2 = "W" * 49
R2 = "rack:rack 2"


def sends(cellar):
    return [data for kind, data in cellar.hass.bus.events if kind == EVENT_RACK_SEND]


def ask(cellar, grid, manual=False):
    cellar.link.ctrl.want("Rack 2", Want(grid, None, LV, manual=manual))
    cellar.link.send_due()
    cellar.hass.settle()


def confirm(cellar, data, **override):
    cellar.hass.bus.deliver(
        EVENT_RACK_SENT, {"location": data["location"], "op": data["op"], **override}
    )
    cellar.hass.settle()


def settled(cellar, grid):
    """Ask for ``grid`` and confirm every send until the rack has it."""
    ask(cellar, grid)
    for _ in range(4):
        for data in sends(cellar):
            confirm(cellar, data)
        cellar.ticks(6)
    assert cellar.link.ctrl.awaiting(R2) is None


def test_a_send_is_one_numbered_event_with_the_calls_to_make():
    cellar = legacy_cellar()
    ask(cellar, ROW2)
    (data,) = sends(cellar)
    assert data["location"] == "Rack 2"
    assert isinstance(data["op"], int) and data["op"] > 0
    assert data["actions"] and all(set(a) == {"action", "data"} for a in data["actions"])
    grids = [a["data"].get("grid") for a in data["actions"]]
    assert "." * 49 in grids or ROW2 in grids


def test_the_actions_are_the_controllers_own_mapped_for_the_board():
    cellar = legacy_cellar()
    settled(cellar, "." * 49)
    cellar.hass.bus.events.clear()
    ask(cellar, ROW2)
    (data,) = sends(cellar)
    assert data["actions"] == [legacy_call(Legacy("replace_rack_levels", grid=ROW2, levels=LV))]


def test_only_the_blueprints_confirmation_settles_a_send():
    cellar = legacy_cellar()
    settled(cellar, ALL2)
    bright = cellar.link.ctrl.range(R2).high
    cellar.hass.bus.events.clear()
    ask(cellar, ROW2)
    (data,) = sends(cellar)
    cellar.ticks(8)
    assert cellar.link.ctrl.range(R2).high == pytest.approx(bright), "unconfirmed"
    confirm(cellar, data)
    cellar.ticks(3)
    assert cellar.link.ctrl.range(R2).high < bright


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "7"},
        {"op": None},
        {"op": 1.5},
        {"location": "Rack 1"},
        {"location": None},
        {"op": -1},
    ],
)
def test_a_malformed_or_foreign_confirmation_settles_nothing(bad):
    cellar = legacy_cellar()
    settled(cellar, ALL2)
    bright = cellar.link.ctrl.range(R2).high
    cellar.hass.bus.events.clear()
    ask(cellar, ROW2)
    (data,) = sends(cellar)
    confirm(cellar, data, **bad)
    cellar.ticks(8)
    assert cellar.link.ctrl.range(R2).high == pytest.approx(bright)


def test_a_confirmation_meant_for_the_run_before_a_reload_settles_nothing():
    """The blueprint may still be sending for the run before a reload: its
    numbers match nothing in the new run."""
    cellar = legacy_cellar()
    ask(cellar, ROW2)
    (old,) = sends(cellar)
    cellar.reload()
    cellar.owned_all()
    cellar.hass.bus.events.clear()
    ask(cellar, ROW2)
    (new,) = sends(cellar)
    assert new["op"] != old["op"]
    confirm(cellar, old)
    assert cellar.link.ctrl.awaiting(R2) is not None


def test_an_unloaded_link_fires_nothing_and_ignores_confirmations():
    cellar = legacy_cellar()
    ask(cellar, ROW2)
    (data,) = sends(cellar)
    link = cellar.link
    cellar.unload()
    cellar.hass.bus.events.clear()
    link.ctrl.want("Rack 2", Want(ALL2, None, LV))
    link.send_due()
    assert sends(cellar) == []
    assert not [kind for kind, _ in cellar.hass.bus.listeners if kind == EVENT_RACK_SENT]


def test_the_next_send_waits_for_the_confirmation():
    cellar = legacy_cellar()
    settled(cellar, ALL2)
    cellar.hass.bus.events.clear()
    ask(cellar, ROW2)
    (first,) = sends(cellar)
    other = "." * 7 + "U" * 7 + "." * 35  # Lights off would not wait (re-review P2)
    ask(cellar, other)
    assert len(sends(cellar)) == 1
    confirm(cellar, first)
    assert [a["data"]["grid"] for a in sends(cellar)[-1]["actions"]] == [other]


def test_lights_off_goes_while_an_earlier_send_waits_and_the_older_run_is_superseded():
    cellar = legacy_cellar()
    settled(cellar, ALL2)
    cellar.hass.bus.events.clear()
    ask(cellar, ROW2)
    (first,) = sends(cellar)
    ask(cellar, "." * 49)
    assert len(sends(cellar)) == 2
    dark = sends(cellar)[-1]
    assert [a["data"]["grid"] for a in dark["actions"]] == ["." * 49]
    assert dark["op"] != first["op"], "a new number: the older run stops at its next call"


def test_the_sink_hears_each_send_before_the_event():
    cellar = legacy_cellar()
    heard = []

    def sink(location, op, actions):
        heard.append((location, op, actions, len(sends(cellar))))

    cellar.link.legacy_sink = sink
    ask(cellar, ROW2)
    (data,) = sends(cellar)
    ((location, op, actions, fired_before),) = heard
    assert (location, op, fired_before) == ("Rack 2", data["op"], 0)
    assert [legacy_call(a) for a in actions] == data["actions"]


def test_manual_control_is_numbered_but_its_confirmation_settles_nothing():
    """Numbered so that a blueprint run it supersedes stops calling; under
    Manual control everything sent stays reserved whatever is confirmed."""
    cellar = legacy_cellar()
    settled(cellar, ROW2)
    before = cellar.link.ctrl.range(R2)
    cellar.hass.bus.events.clear()
    ask(cellar, ROW2, manual=True)
    (data,) = sends(cellar)
    assert data["op"] > 0
    assert data["actions"] == [legacy_call(Legacy("set_manual_control", manual=True))]
    confirm(cellar, data)
    cellar.ticks(10)
    assert cellar.link.ctrl.range(R2) == before
    assert not math.isnan(cellar.link.ctrl.range(R2).high)


# --- the round trip through the real paint blueprint ---------------------------


class Blueprint:
    """The paint automation for rack 2 (one older board), fed the link's
    sends; its confirmations go back on the link's bus."""

    def __init__(self, cellar):
        import pathlib

        from blueprint_runner import Runner, World, load_blueprint

        root = pathlib.Path(__file__).resolve().parent.parent
        paint = load_blueprint(root / "blueprints/automation/cellar_tracker/wine_rack_paint.yaml")
        self.cellar = cellar
        self.world = World()
        self.world.add_board("winerack2led", "light.winerack2led_row_a")
        self.world.set("sensor.sync", "x")
        self.world.set("sensor.rack_2_grid", "." * 49, location="Rack 2", driver="events")
        self.runner = Runner(
            self.world,
            paint,
            {
                "grid_sensor": "sensor.rack_2_grid",
                "sync_sensor": "sensor.sync",
                "nodes": "winerack2led",
                "board_lights": ["light.winerack2led_row_a"],
            },
        )
        self.world.on_event = lambda kind, data: cellar.hass.bus.deliver(kind, data)
        self.taken = 0

    def run(self):
        """Make every send the link fired since last time."""
        import asyncio

        pending = sends(self.cellar)[self.taken :]
        self.taken += len(pending)

        async def go():
            for data in pending:
                # rack_power shows the newest send before its event is fired
                self.world.set_attr("sensor.rack_2_grid", send=data["op"])
                await self.runner.event(EVENT_RACK_SEND, data)
            for _ in range(50):
                await asyncio.sleep(0)

        asyncio.run(go())
        self.cellar.hass.settle()


def test_a_send_round_trip_through_the_real_blueprint():
    cellar = legacy_cellar()
    bp = Blueprint(cellar)
    ask(cellar, ALL2)
    for _ in range(4):
        bp.run()
        cellar.ticks(6)
    assert cellar.link.ctrl.awaiting(R2) is None
    grids = [d["grid"] for a, d in bp.world.sent() if a.endswith("replace_rack_levels")]
    assert grids[-1] == ALL2
    assert all(a.startswith("esphome.winerack2led_") for a, _ in bp.world.sent())


def test_a_board_that_refuses_the_call_leaves_the_send_reserved_and_resent():
    cellar = legacy_cellar()
    bp = Blueprint(cellar)
    ask(cellar, ALL2)
    for _ in range(4):
        bp.run()
        cellar.ticks(6)
    bright = cellar.link.ctrl.range(R2).high
    bp.world.board_available("winerack2led", False)  # Home Assistant still shows it
    ask(cellar, ROW2)
    bp.run()
    bp.runner.errors.clear()
    cellar.ticks(8)
    assert cellar.link.ctrl.awaiting(R2) is not None
    assert cellar.link.ctrl.range(R2).high == pytest.approx(bright)
    bp.world.board_available("winerack2led", True)
    for _ in range(10):
        bp.run()
        cellar.ticks(6)
    assert cellar.link.ctrl.awaiting(R2) is None
    assert cellar.link.ctrl.range(R2).high < bright
    ops = [d["op"] for d in sends(cellar)]
    assert len(set(ops)) == len(ops), "a resend is a new send"


# --- Repairs --------------------------------------------------------------------


def test_sends_unconfirmed_for_a_minute_are_raised_and_cleared_by_a_confirmation():
    from test_board_directory import issues

    cellar = legacy_cellar()
    ask(cellar, ROW2)
    cellar.ticks(59)
    assert "rack_sends_unconfirmed" not in issues(cellar.hass)
    cellar.ticks(2)
    assert "rack_sends_unconfirmed" in issues(cellar.hass)
    for data in sends(cellar):
        confirm(cellar, data)
    cellar.ticks(1)
    assert "rack_sends_unconfirmed" not in issues(cellar.hass)


def test_unloading_takes_the_unconfirmed_issue_with_it():
    from test_board_directory import issues

    cellar = legacy_cellar()
    ask(cellar, ROW2)
    cellar.ticks(61)
    assert "rack_sends_unconfirmed" in issues(cellar.hass)
    cellar.unload()
    assert "rack_sends_unconfirmed" not in issues(cellar.hass)


def test_a_send_superseded_by_manual_control_raises_nothing_once_manual_is_confirmed():
    """Gustav's re-review of dbda525 (P3): Lights off goes unconfirmed, then
    Manual control is sent and confirmed. Manual superseded the dark send's
    run, so nothing waits any more and no Repairs issue is raised - while
    everything stays reserved. A Manual send never confirmed is raised."""
    from test_board_directory import issues

    cellar = legacy_cellar()
    settled(cellar, ALL2)
    bright = cellar.link.ctrl.range(R2).high
    cellar.hass.bus.events.clear()
    ask(cellar, "." * 49)
    cellar.ticks(1)
    ask(cellar, "." * 49, manual=True)
    (manual,) = [d for d in sends(cellar) if d["actions"][0]["action"] == "set_manual_control"]
    assert cellar.link.ctrl.awaiting(R2) is not None, "Manual itself waits until confirmed"
    confirm(cellar, manual)
    assert cellar.link.ctrl.awaiting(R2) is None
    cellar.ticks(3600)
    assert "rack_sends_unconfirmed" not in issues(cellar.hass)
    assert cellar.link.ctrl.range(R2).high == pytest.approx(bright), "all kept reserved"


def test_an_unconfirmed_manual_control_is_raised_then_cleared():
    from test_board_directory import issues

    cellar = legacy_cellar()
    settled(cellar, ALL2)
    cellar.hass.bus.events.clear()
    ask(cellar, "." * 49)
    ask(cellar, "." * 49, manual=True)
    cellar.ticks(61)
    assert "rack_sends_unconfirmed" in issues(cellar.hass)
    manual = [d for d in sends(cellar) if d["actions"][0]["action"] == "set_manual_control"]
    confirm(cellar, manual[-1])
    cellar.ticks(1)
    assert "rack_sends_unconfirmed" not in issues(cellar.hass)


def test_confirmed_manual_control_shows_no_resend_that_will_never_come():
    """Review of 09d111f, P3-1: the same supersession rule as awaiting()
    holds for the retry diagnostics; reservations are unchanged."""
    cellar = legacy_cellar()
    settled(cellar, ALL2)
    bright = cellar.link.ctrl.range(R2).high
    cellar.hass.bus.events.clear()
    ask(cellar, "." * 49)
    cellar.ticks(1)
    ask(cellar, "." * 49, manual=True)
    (manual,) = [d for d in sends(cellar) if d["actions"][0]["action"] == "set_manual_control"]
    confirm(cellar, manual)
    cellar.ticks(3600)
    h = cellar.link.ctrl.health(R2, cellar.clock.now)
    assert h["manual_delivery"] == "confirmed"
    assert h["awaiting_since"] is None
    assert h["next_resend_at"] is None
    assert h["pending_reason"] is None
    assert cellar.link.ctrl.range(R2).high == pytest.approx(bright), "all kept reserved"
