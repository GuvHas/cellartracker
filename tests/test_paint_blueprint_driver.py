"""Stage 4B: the paint blueprint and who drives the rack (docs 8.6).

The real paint automation (tests/blueprint_runner.py) against the grid
sensor's ``driver`` attribute:

* ``boards`` - the integration calls the rack's 0.0.48 boards itself: the
  automation sends nothing, whatever triggers it;
* ``events`` - a rack of older boards: only the power controller's sends are
  made, every call in order on every board, and confirmed afterwards; a call
  that fails stops the run unconfirmed;
* ``blueprint`` or none (before 0.0.48) - as in 0.0.47 (the other tests).
"""

from __future__ import annotations

import asyncio
import pathlib

import pytest

pytest.importorskip("jinja2")

from blueprint_runner import Runner, World, load_blueprint  # noqa: E402

from cellar_tracker.board_dispatch import legacy_call  # noqa: E402
from cellar_tracker.board_protocol import Legacy, Levels  # noqa: E402
from cellar_tracker.const import EVENT_RACK_SEND, EVENT_RACK_SENT  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PAINT = load_blueprint(REPO_ROOT / "blueprints/automation/cellar_tracker/wine_rack_paint.yaml")
GRID = "sensor.rack_1_grid"
SYNC = "sensor.cellartracker_last_synchronised"
NODES = ("winerack1aled", "winerack1bled")
LIGHTS = ("light.wine_rack_1a_row_a", "light.wine_rack_1b_row_h")
CELLS = 14 * 13
LV = Levels(40, 90, (255, 140, 40))
ROW = "U" * 13 + "." * (CELLS - 13)


def make(driver):
    world = World()
    for node, light in zip(NODES, LIGHTS, strict=True):
        world.add_board(node, light)
    world.set(SYNC, "2026-12-17T12:00:00+00:00")
    attrs = {
        "location": "Rack 1",
        "picture": ROW,
        "revision": 3,
        "showing": "overview",
        "manual": False,
        "levels": {"overview": 40, "locate": 90, "ambient": [255, 140, 40], "revision": 1},
        "locator": None,
    }
    if driver is not None:
        attrs["driver"] = driver
    if driver == "events":
        attrs["send"] = 7  # the newest send (send_data's)
    world.set(GRID, ROW, **attrs)
    runner = Runner(
        world,
        PAINT,
        {
            "grid_sensor": GRID,
            "sync_sensor": SYNC,
            "nodes": ", ".join(NODES),
            "board_lights": list(LIGHTS),
        },
    )
    return world, runner


def send_data(op=7, actions=None):
    actions = actions or [
        Legacy("replace_rack_levels", grid=ROW, levels=LV, op=op),
        Legacy("light_bin", bin="A1", colour=(0, 0, 0), seconds=30, op=op),
    ]
    return {"location": "Rack 1", "op": op, "actions": [legacy_call(a) for a in actions]}


async def every_trigger(world, runner, *, send=True):
    await runner.state_change(GRID, ROW, "." * CELLS)
    await runner.attribute_change(
        GRID, levels={"overview": 20, "locate": 90, "ambient": [255, 140, 40], "revision": 2}
    )
    await runner.state_change(SYNC, "a", "b")
    await runner.state_change(LIGHTS[0], "unavailable", "off")
    await runner.homeassistant_start()
    await runner.event(
        "cellartracker_rack_locate",
        {"location": "Rack 1", "bin": "A1", "revision": 3, "picture": ROW, "seconds": 30},
    )
    await runner.event(
        "cellartracker_rack_paint", {"location": "Rack 1", "grid": ROW, "revision": 3}
    )
    await runner.event(
        "cellartracker_rack_manual", {"location": "Rack 1", "manual": False, "revision": 3}
    )
    if send:
        await runner.event(EVENT_RACK_SEND, send_data())
    await world.advance(30)
    await runner.settle()


def test_a_rack_the_boards_drive_gets_nothing_from_the_blueprint():
    world, runner = make("boards")
    asyncio.run(every_trigger(world, runner))
    assert world.calls == []
    assert world.fired == []


def test_an_older_rack_gets_only_the_controllers_sends_in_order_on_every_board():
    world, runner = make("events")
    asyncio.run(every_trigger(world, runner))
    assert world.sent() == [
        (f"esphome.{node}_{action}", data)
        for node in NODES
        for action, data in (
            (
                "replace_rack_levels",
                legacy_call(Legacy("replace_rack_levels", grid=ROW, levels=LV))["data"],
            ),
            ("light_bin", legacy_call(Legacy("light_bin", bin="A1", seconds=30))["data"]),
        )
    ]
    assert world.fired == [(EVENT_RACK_SENT, {"location": "Rack 1", "op": 7})]


def test_a_failing_call_stops_the_send_unconfirmed():
    world, runner = make("events")
    world.board_available(NODES[1], False)

    async def go():
        await runner.event(EVENT_RACK_SEND, send_data())
        await world.advance(1)
        for _ in range(50):
            await asyncio.sleep(0)

    asyncio.run(go())
    assert runner.errors, "the failed call is the run's error"
    assert world.fired == []


@pytest.mark.parametrize(
    "actions",
    [
        None,
        "replace_rack_levels",
        [],
        [{"action": "clear_all", "data": {}}],
        [{"action": "light_bin"}],
        [{"action": "set_levels", "data": "level=100"}],
        [{"action": "paint_v2", "data": {}}],
    ],
)
def test_a_malformed_send_is_not_made(actions):
    world, runner = make("events")

    async def go():
        await runner.event(EVENT_RACK_SEND, {"location": "Rack 1", "op": 7, "actions": actions})
        await world.advance(1)
        await runner.settle()

    asyncio.run(go())
    assert world.calls == [] and world.fired == []


def test_a_send_for_another_rack_is_not_made():
    world, runner = make("events")

    async def go():
        await runner.event(EVENT_RACK_SEND, {**send_data(), "location": "Rack 2"})
        await runner.settle()

    asyncio.run(go())
    assert world.calls == [] and world.fired == []


@pytest.mark.parametrize("driver", [None, "blueprint", "boards"])
def test_a_send_to_a_rack_that_is_not_an_older_rack_is_not_made(driver):
    world, runner = make(driver)

    async def go():
        await runner.event(EVENT_RACK_SEND, send_data())
        await runner.settle()

    asyncio.run(go())
    assert world.calls == [] and world.fired == []


@pytest.mark.parametrize("driver", [None, "blueprint"])
def test_without_a_driver_the_blueprint_paints_as_before(driver):
    world, runner = make(driver)
    asyncio.run(every_trigger(world, runner, send=False))
    assert world.calls, "0.0.47 behaviour"


def test_a_run_held_up_while_a_newer_send_went_out_makes_no_more_calls():
    """Gustav's 19:39Z P1-2: send 6 stalls after its call to 1A; Lights off
    (send 7) goes out and is confirmed; send 6 must not go on to light 1B."""
    world, runner = make("events")
    world.set_attr(GRID, send=6)
    world.call_latency = lambda call: (
        10.0 if call.action.startswith("esphome.winerack1aled") else 0.0
    )
    dark = "." * CELLS

    async def go():
        await runner.event(EVENT_RACK_SEND, send_data(op=6))
        await world.advance(1)  # 1A's call made, the run waits on it
        world.call_latency = 0.0
        world.set_attr(GRID, send=7)
        await runner.event(
            EVENT_RACK_SEND,
            send_data(op=7, actions=[Legacy("replace_rack_levels", grid=dark, levels=LV, op=7)]),
        )
        await world.advance(20)
        await runner.settle()

    asyncio.run(go())
    calls = [(a.split("_", 1)[0], d.get("grid")) for a, d in world.sent()]
    assert calls == [
        ("esphome.winerack1aled", ROW),  # send 6, before send 7 existed
        ("esphome.winerack1aled", dark),
        ("esphome.winerack1bled", dark),
    ]
    assert world.fired == [(EVENT_RACK_SENT, {"location": "Rack 1", "op": 7})]


def test_manual_control_stops_a_run_it_replaces():
    world, runner = make("events")
    world.set_attr(GRID, send=6)
    world.call_latency = 5.0

    async def go():
        await runner.event(EVENT_RACK_SEND, send_data(op=6))
        await world.advance(1)
        world.set_attr(GRID, send=8)
        manual = [Legacy("set_manual_control", manual=True, op=8)]
        await runner.event(EVENT_RACK_SEND, send_data(op=8, actions=manual))
        await world.advance(30)
        await runner.settle()

    asyncio.run(go())
    sent = [a.rsplit("_", 1)[-1] if "manual" not in a else "manual" for a, _ in world.sent()]
    assert sent.count("manual") == 2
    assert len(world.sent()) == 3, "send 6 made only the call it had started"
