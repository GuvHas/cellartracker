"""The rack blueprints, run: what each request actually sends to the boards.

These tests execute the paint automation and the controls script with
tests/blueprint_runner.py, over boards that can be up or down and a clock that
only moves when a test moves it. They are about order and count - which
action, to which board, how many times, and whether a newer request survives
an older one - which reading the YAML cannot show.
"""

from __future__ import annotations

import asyncio
import pathlib

import pytest

pytest.importorskip("jinja2")

from blueprint_runner import Runner, World, load_blueprint  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PAINT = load_blueprint(REPO_ROOT / "blueprints/automation/cellar_tracker/wine_rack_paint.yaml")
CONTROLS = load_blueprint(REPO_ROOT / "blueprints/script/cellar_tracker/wine_rack_controls.yaml")

GRID_SENSOR = "sensor.rack_1_grid"
SYNC_SENSOR = "sensor.cellartracker_last_synchronised"
LOCATION = "Rack 1"
CELLS = 182
OVERVIEW = ("RUPAN." * 31)[:CELLS]
HIGHLIGHT = ("R" + "." * 12) * 14
NODES = ("winerack1aled", "winerack1bled")
LIGHTS = ("light.wine_rack_1a_row_a", "light.wine_rack_1b_row_h")


def run(coro):
    return asyncio.run(coro)


def world() -> World:
    w = World()
    w.set(
        GRID_SENSOR,
        OVERVIEW,
        location=LOCATION,
        showing="overview",
        highlight_grid=None,
    )
    w.set(SYNC_SENSOR, "2026-12-15T12:00:00+00:00")
    for node, light in zip(NODES, LIGHTS, strict=True):
        w.add_board(node, light)
    return w


def paint(w: World) -> Runner:
    return Runner(
        w,
        PAINT,
        {
            "grid_sensor": GRID_SENSOR,
            "sync_sensor": SYNC_SENSOR,
            "nodes": ", ".join(NODES),
            "board_lights": list(LIGHTS),
        },
    )


def controls(w: World) -> Runner:
    return Runner(w, CONTROLS, {"grid_sensor": GRID_SENSOR, "nodes": ", ".join(NODES)})


def per_board(action: str) -> list[str]:
    return [f"esphome.{node}_{action}" for node in NODES]


# =============================================================================
# One call per board for a picture asked for on purpose
# =============================================================================


def test_a_dashboard_highlight_is_one_replace_rack_per_board():
    async def scenario():
        w = world()
        automation = paint(w)
        await automation.event(
            "cellartracker_rack_paint", {"location": LOCATION, "grid": HIGHLIGHT, "highlight": True}
        )
        await automation.settle()
        return w

    w = run(scenario())
    assert w.actions() == per_board("replace_rack_levels")
    assert all(data["grid"] == HIGHLIGHT for _, data in w.sent())


def test_a_dashboard_overview_sends_no_clear_first():
    async def scenario():
        w = world()
        automation = paint(w)
        await automation.event(
            "cellartracker_rack_paint", {"location": LOCATION, "grid": OVERVIEW, "highlight": False}
        )
        await automation.settle()
        return w

    w = run(scenario())
    assert not [a for a in w.actions() if a.endswith("_clear_all")]
    assert w.actions() == per_board("replace_rack_levels")


def test_another_racks_request_sends_nothing():
    async def scenario():
        w = world()
        automation = paint(w)
        await automation.event(
            "cellartracker_rack_paint", {"location": "Rack 2", "grid": "R" * 49, "highlight": True}
        )
        await automation.settle()
        return w

    assert run(scenario()).actions() == []


def test_a_background_sync_keeps_a_locator_with_light_rack():
    async def scenario():
        w = world()
        automation = paint(w)
        await automation.state_change(SYNC_SENSOR, "2026-12-15T12:00:00+00:00", "later")
        await automation.settle()
        return w

    w = run(scenario())
    assert w.actions() == per_board("light_rack_levels")
    assert all(data["grid"] == OVERVIEW for _, data in w.sent())


# The controls script asks the integration, for its own rack, and paints
# nothing itself: the integration paints through this automation, so the
# power budget always knows the picture (Gustav's review of PR #58).


def script_calls(**fields):
    async def scenario():
        w = world()
        script = controls(w)
        await script.run_script(**fields)
        await script.settle()
        return w

    return run(scenario()).sent()


def test_the_controls_scripts_overview_asks_the_integration_for_its_rack():
    assert script_calls(command="overview") == [
        ("cellar_tracker.show_overview", {"location": LOCATION})
    ]


def test_the_controls_scripts_off_asks_the_integration_for_its_rack():
    assert script_calls(command="off") == [
        ("cellar_tracker.turn_off_racks", {"location": LOCATION})
    ]


def test_the_controls_scripts_locator_asks_the_integration():
    assert script_calls(command="locate", bin=" a2 ", seconds=30) == [
        (
            "cellar_tracker.locate_bottle",
            {"location": LOCATION, "bin": "a2", "seconds": 30, "colour": [0, 0, 0]},
        )
    ]


def test_the_controls_scripts_locator_keeps_its_colour():
    calls = script_calls(command="locate", bin="A2", colour=[0, 0, 255])
    assert calls[0][1]["colour"] == [0, 0, 255]
    assert calls[0][1]["seconds"] == 120


def test_a_located_bin_is_lit_in_the_colour_asked_for():
    async def scenario():
        w = world()
        automation = paint(w)
        await automation.event(
            "cellartracker_rack_locate",
            {"location": LOCATION, "bin": "A2", "seconds": 30, "colour": [0, 0, 255]},
        )
        await automation.settle()
        return w

    bins = [data for action, data in run(scenario()).sent() if action.endswith("_light_bin")]
    assert bins and all((d["r"], d["g"], d["b"]) == (0, 0, 255) for d in bins)


@pytest.mark.parametrize("colour", [None, [0, 0, 999], "blue", [1, 2]])
def test_a_locate_without_a_usable_colour_uses_the_boards_own(colour):
    async def scenario():
        w = world()
        automation = paint(w)
        data = {"location": LOCATION, "bin": "A2", "seconds": 30}
        if colour is not None:
            data["colour"] = colour
        await automation.event("cellartracker_rack_locate", data)
        await automation.settle()
        return w

    bins = [data for action, data in run(scenario()).sent() if action.endswith("_light_bin")]
    assert bins and all((d["r"], d["g"], d["b"]) == (0, 0, 0) for d in bins)


# =============================================================================
# Background repaints, and requests that a newer one has replaced
# =============================================================================


@pytest.mark.parametrize(
    ("showing", "sent"),
    [("overview", True), (None, True), ("highlight", False), ("off", False)],
)
def test_a_sync_repaints_only_over_the_overview(showing, sent):
    """A sync must not light a rack that went dark, nor wipe a highlight
    someone is looking at. Before ``showing`` existed it always repainted."""

    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, showing=showing)
        automation = paint(w)
        await automation.state_change(SYNC_SENSOR, "before", "after")
        await automation.state_change(GRID_SENSOR, "before", "after")
        await automation.settle()
        return w

    assert run(scenario()).actions() == (per_board("light_rack_levels") * 2 if sent else [])


def test_a_request_a_newer_one_has_replaced_sends_nothing():
    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, revision=7)
        automation = paint(w)
        event = {"location": LOCATION, "grid": HIGHLIGHT, "highlight": True}
        await automation.event("cellartracker_rack_paint", {**event, "revision": 6})
        await automation.event(
            "cellartracker_rack_locate",
            {"location": LOCATION, "bin": "A1", "seconds": 5, "revision": 6},
        )
        await automation.settle()
        assert w.actions() == []
        await automation.event("cellartracker_rack_paint", {**event, "revision": 7})
        await automation.settle()
        return w

    assert run(scenario()).actions() == per_board("replace_rack_levels")


@pytest.mark.parametrize("picture", ["R" * (CELLS - 1), "X" * CELLS, 42])
def test_a_board_coming_back_is_sent_no_picture_that_does_not_fit(picture):
    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, picture=picture, revision=1)
        automation = paint(w)
        w.board_available(NODES[0], False)
        await automation.state_change(LIGHTS[0], "on", "unavailable")
        w.board_available(NODES[0], True)
        await automation.state_change(LIGHTS[0], "unavailable", "off")
        await w.advance(30)
        await automation.settle()
        return w

    assert run(scenario()).actions() == []


def test_a_bin_that_is_not_a_bin_is_not_sent():
    async def scenario():
        w = world()
        automation = paint(w)
        for bad in ("A1; drop", "AA1", "1A", 7):
            await automation.event("cellartracker_rack_locate", {"location": LOCATION, "bin": bad})
        await automation.settle()
        return w

    assert run(scenario()).actions() == []


@pytest.mark.parametrize("command", ["locate", "overview", "off"])
def test_the_controls_script_leaves_a_rack_under_manual_control_alone(command):
    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, manual=True)
        script = controls(w)
        await script.run_script(command=command, bin="A1")
        await script.settle()
        return w

    assert run(scenario()).actions() == []


# =============================================================================
# Ambient: the overview in the rack's style (0.0.47)
# =============================================================================

AMBIENT = "W" * CELLS


def ambient_world() -> World:
    w = world()
    w.set_attr(GRID_SENSOR, overview=AMBIENT)
    return w


def test_a_new_style_repaints_the_overview_without_ending_a_locator():
    """Ambient picked: the integration sends the overview in the new style
    through the power budget, as a paint that keeps a running locator."""

    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, overview=AMBIENT, revision=3)
        automation = paint(w)
        await automation.event(
            "cellartracker_rack_paint",
            {
                "location": LOCATION,
                "grid": AMBIENT,
                "highlight": False,
                "revision": 3,
                "keep_locator": True,
            },
        )
        await automation.settle()
        return w

    w = run(scenario())
    assert w.actions() == per_board("light_rack_levels")
    assert all(data["grid"] == AMBIENT for _, data in w.sent())


def test_a_new_style_alone_paints_nothing_by_itself():
    """Only the integration's event paints it, so the budget sees it first."""

    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, overview=OVERVIEW)
        automation = paint(w)
        await automation.attribute_change(GRID_SENSOR, overview=AMBIENT)
        await automation.settle()
        return w

    assert run(scenario()).actions() == []


def test_other_attributes_changing_paint_nothing():
    """to: null stays: a revision or a locator is not a reason to repaint."""

    async def scenario():
        w = ambient_world()
        automation = paint(w)
        await automation.attribute_change(GRID_SENSOR, revision=7, locator={"bin": "A1"})
        await automation.settle()
        return w

    assert run(scenario()).actions() == []


def test_a_sync_repaints_the_picture_the_budget_allowed():
    """Gustav's review of d31b460: a sync must not send around the budget.
    It repaints the picture the boards were allowed (``picture``), not the
    overview asked for, which may still be waiting for room."""

    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, overview=OVERVIEW, picture="." * CELLS)
        automation = paint(w)
        await automation.state_change(SYNC_SENSOR, "2026-12-15T12:00:00+00:00", "later")
        await automation.settle()
        return w

    w = run(scenario())
    assert w.actions() == per_board("light_rack_levels")
    assert all(data["grid"] == "." * CELLS for _, data in w.sent())


def test_a_sync_in_ambient_paints_warm_white():
    async def scenario():
        w = ambient_world()
        w.set_attr(GRID_SENSOR, picture=AMBIENT)
        automation = paint(w)
        await automation.state_change(SYNC_SENSOR, "2026-12-15T12:00:00+00:00", "later")
        await automation.settle()
        return w

    w = run(scenario())
    assert w.actions() == per_board("light_rack_levels")
    assert all(data["grid"] == AMBIENT for _, data in w.sent())


def test_an_ambient_overview_from_the_dashboard_is_sent():
    async def scenario():
        w = ambient_world()
        automation = paint(w)
        await automation.event(
            "cellartracker_rack_paint", {"location": LOCATION, "grid": AMBIENT, "highlight": False}
        )
        await automation.settle()
        return w

    w = run(scenario())
    assert w.actions() == per_board("replace_rack_levels")
    assert all(data["grid"] == AMBIENT for _, data in w.sent())


def test_a_board_coming_back_in_ambient_gets_warm_white():
    async def scenario():
        w = ambient_world()
        w.set_attr(GRID_SENSOR, picture=AMBIENT, revision=3)
        automation = paint(w)
        w.board_available(NODES[0], False)
        w.board_available(NODES[0], True)
        await automation.state_change(LIGHTS[0], "unavailable", "off")
        await automation.settle()
        await w.advance(10)
        await automation.settle()
        return w

    w = run(scenario())
    replaced = [data for action, data in w.sent() if action.endswith("_replace_rack_levels")]
    assert replaced and all(data["grid"] == AMBIENT for data in replaced)


# =============================================================================
# Levels: brightness, locator brightness, Ambient's colour (0.0.47)
# =============================================================================


def levels(overview, revision, locate=100, ambient=(255, 140, 40)):
    return {"overview": overview, "locate": locate, "ambient": list(ambient), "revision": revision}


def sent_levels(data):
    return (
        int(data["level"]),
        int(data["locate_level"]),
        int(data["ambient_r"]),
        int(data["ambient_g"]),
        int(data["ambient_b"]),
    )


def test_new_levels_rescale_every_board_and_send_no_picture():
    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, levels=levels(100, 1), manual=False)
        automation = paint(w)
        await automation.attribute_change(GRID_SENSOR, levels=levels(40, 2, locate=70))
        await automation.settle()
        return w

    w = run(scenario())
    assert w.actions() == per_board("set_levels")
    assert all(sent_levels(data) == (40, 70, 255, 140, 40) for _, data in w.sent())


def test_new_levels_under_manual_control_send_nothing():
    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, levels=levels(100, 1), manual=True)
        automation = paint(w)
        await automation.attribute_change(GRID_SENSOR, levels=levels(40, 2))
        await automation.settle()
        return w

    assert run(scenario()).actions() == []


def test_newer_levels_during_a_run_win_on_every_board():
    """A slider moved again while the first boards are being told: the old
    run stops, and no board is left with the older level."""

    async def scenario():
        w = world()
        w.call_latency = 1.0
        w.set_attr(GRID_SENSOR, levels=levels(100, 1), manual=False)
        automation = paint(w)
        await automation.attribute_change(GRID_SENSOR, levels=levels(40, 2))
        await w.advance(0.5)
        await automation.attribute_change(GRID_SENSOR, levels=levels(80, 3))
        await w.advance(10)
        await automation.settle()
        return w

    w = run(scenario())
    last = {}
    for action, data in w.sent():
        last[action] = sent_levels(data)[0]
    assert last == {action: 80 for action in per_board("set_levels")}


def test_every_picture_goes_with_the_levels_the_sensor_shows_when_it_is_sent():
    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, levels=levels(30, 4, ambient=(200, 90, 10)))
        automation = paint(w)
        await automation.event(
            "cellartracker_rack_paint", {"location": LOCATION, "grid": HIGHLIGHT, "highlight": True}
        )
        await automation.settle()
        return w

    w = run(scenario())
    assert w.actions() == per_board("replace_rack_levels")
    assert all(sent_levels(data) == (30, 100, 200, 90, 10) for _, data in w.sent())


def test_a_board_coming_back_gets_the_latest_levels_with_each_picture():
    """Newer levels landing between the two recovery sends: the second send
    carries them, so the board ends at the newest."""

    async def scenario():
        w = world()
        w.set_attr(GRID_SENSOR, picture=OVERVIEW, revision=3, levels=levels(50, 1), manual=False)
        automation = paint(w)
        w.board_available(NODES[0], False)
        w.board_available(NODES[0], True)
        await automation.state_change(LIGHTS[0], "unavailable", "off")
        await w.advance(3)
        await automation.settle()
        w.set_attr(GRID_SENSOR, levels=levels(20, 2))
        await w.advance(10)
        await automation.settle()
        return w

    w = run(scenario())
    pictures = [sent_levels(d)[0] for a, d in w.sent() if a.endswith("_replace_rack_levels")]
    assert pictures[0] == 50 and pictures[-1] == 20


def test_without_levels_an_older_integration_paints_at_full():
    async def scenario():
        w = world()
        automation = paint(w)
        await automation.event(
            "cellartracker_rack_paint", {"location": LOCATION, "grid": HIGHLIGHT, "highlight": True}
        )
        await automation.settle()
        return w

    w = run(scenario())
    assert all(sent_levels(data) == (100, 100, 255, 140, 40) for _, data in w.sent())
