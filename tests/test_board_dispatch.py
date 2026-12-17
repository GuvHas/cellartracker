"""Stage 4B: what a sequenced command is sent as (0.0.48).

Every command board_protocol builds becomes the ESPHome action the board
YAMLs declare for it, with exactly the variables they declare, of the
declared types.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from cellar_tracker.board_dispatch import action_call
from cellar_tracker.board_protocol import (
    Legacy,
    Levels,
    Locate,
    Manual,
    Open,
    Paint,
    Probe,
    SetLevels,
)

BOARDS = Path(__file__).parent.parent / "examples" / "esphome"
LV = Levels(60, 100, (255, 140, 40))
COMMANDS = [
    Paint(0x0A1B2C3D, 3, 4, "WU.", True, LV, session=7),
    Locate(0x0A1B2C3D, 5, 6, "WU.", "A2", (255, 255, 255), 90, LV, session=7),
    SetLevels(0x0A1B2C3D, 7, LV, session=7),
    Manual(0x0A1B2C3D, 8, True, session=7),
    Probe(0x0A1B2C3D, 123456),
    Open(0x0A1B2C3D, 654321),
]


def declared(path: Path) -> dict[str, dict[str, str]]:
    """Each action's variables and their types, as the YAML declares them."""
    text = path.read_text()
    out = {}
    for m in re.finditer(r"- action: (\w+)\n\s+variables:\n((?:\s+\w+: [\w\[\]]+\n)+)", text):
        out[m.group(1)] = dict(re.findall(r"(\w+): ([\w\[\]]+)", m.group(2)))
    return out


TYPES = {"string": str, "int": int, "bool": bool}


@pytest.mark.parametrize("board", ["winerack1aled", "winerack1bled", "winerack2led"])
@pytest.mark.parametrize("command", COMMANDS, ids=lambda c: type(c).__name__)
def test_every_command_is_an_action_the_board_declares(board, command):
    actions = declared(BOARDS / f"{board}.yaml")
    name, data = action_call(command)
    assert name in actions, name
    assert set(data) == set(actions[name])
    for key, kind in actions[name].items():
        value = data[key]
        assert type(value) is TYPES[kind], (key, value, kind)


def test_the_boot_is_eight_hex_digits_and_the_session_decimal():
    _, data = action_call(Paint(0x0000BEEF, 1, 1, ".", True, LV, session=12))
    assert data["boot"] == "0000beef"
    assert data["session"] == "12"


def test_the_locate_arguments():
    _, data = action_call(COMMANDS[1])
    assert (data["bin_id"], data["r"], data["g"], data["b"], data["seconds"]) == (
        "A2", 255, 255, 255, 90,
    )  # fmt: skip
    assert (data["level"], data["locate_level"]) == (60, 100)
    assert (data["ambient_r"], data["ambient_g"], data["ambient_b"]) == (255, 140, 40)


def test_legacy_actions_are_not_sent_this_way():
    with pytest.raises(TypeError):
        action_call(Legacy("light_rack", grid="."))


# --- older firmware: the controller's sends, made by the paint blueprint ------

LEGACY = [
    Legacy("replace_rack_levels", grid="WU.", levels=LV, op=3),
    Legacy("light_bin", bin="A2", colour=(255, 0, 0), seconds=90, op=3),
    Legacy("set_levels", levels=LV, op=4),
    Legacy("set_manual_control", manual=True),
]


@pytest.mark.parametrize("board", ["winerack1aled", "winerack1bled", "winerack2led"])
@pytest.mark.parametrize("action", LEGACY, ids=lambda a: a.action)
def test_every_legacy_send_is_an_action_the_board_declares(board, action):
    from cellar_tracker.board_dispatch import legacy_call

    actions = declared(BOARDS / f"{board}.yaml")
    call = legacy_call(action)
    assert call["action"] == action.action
    assert set(call["data"]) == set(actions[action.action])
    for key, kind in actions[action.action].items():
        assert type(call["data"][key]) is TYPES[kind], (key, call["data"][key], kind)


def test_a_sequenced_command_is_no_legacy_send():
    from cellar_tracker.board_dispatch import legacy_call

    with pytest.raises(TypeError):
        legacy_call(COMMANDS[0])
    with pytest.raises(ValueError):
        legacy_call(Legacy("light_row", row="A", states="W"))  # never one of the controller's
