"""The board YAML wires the sequenced protocol (0.0.48) the way the spec says.

What each sequenced action decides is take_v2, compiled and run against
tests/board_protocol_vectors.txt by tests/cpp/test_board_protocol.cpp. These
tests hold the YAML around it to docs/board-protocol.md: the four actions and
their arguments, the Display state sensor and when it publishes, the boot id,
and every legacy action counted.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

EXAMPLES = pathlib.Path(__file__).resolve().parent.parent / "examples" / "esphome"
NODE_FILES = sorted(EXAMPLES.glob("winerack*led.yaml"))


class _Loader(yaml.SafeLoader):
    pass


for _tag in ("!secret", "!lambda", "!include", "!input"):
    _Loader.add_constructor(_tag, lambda loader, node: loader.construct_scalar(node))


def _load(path: pathlib.Path) -> dict:
    return yaml.load(path.read_text(), Loader=_Loader)


NODES = {path.stem: _load(path) for path in NODE_FILES}
PUBLISH = {"script.execute": "publish_display_state"}

V2_ACTIONS = {
    "paint_v2": {
        "boot": "string",
        "session": "string",
        "pseq": "int",
        "lseq": "int",
        "grid": "string",
        "replace": "bool",
        "level": "int",
        "locate_level": "int",
        "ambient_r": "int",
        "ambient_g": "int",
        "ambient_b": "int",
    },
    "locate_v2": {
        "boot": "string",
        "session": "string",
        "pseq": "int",
        "lseq": "int",
        "grid": "string",
        "bin_id": "string",
        "r": "int",
        "g": "int",
        "b": "int",
        "seconds": "int",
        "level": "int",
        "locate_level": "int",
        "ambient_r": "int",
        "ambient_g": "int",
        "ambient_b": "int",
    },
    "levels_v2": {
        "boot": "string",
        "session": "string",
        "lseq": "int",
        "level": "int",
        "locate_level": "int",
        "ambient_r": "int",
        "ambient_g": "int",
        "ambient_b": "int",
    },
    "manual_v2": {"boot": "string", "session": "string", "pseq": "int", "manual": "bool"},
    "probe_v2": {"boot": "string", "nonce": "int"},
    "open_v2": {"boot": "string", "nonce": "int"},
}

LEGACY_ACTIONS = (
    "light_rack",
    "replace_rack",
    "light_rack_levels",
    "replace_rack_levels",
    "light_row",
    "light_bin",
    "clear_all",
    "set_manual_control",
    "set_levels",
)


def _actions(node: dict) -> dict[str, dict]:
    return {a["action"]: a for a in node["api"]["actions"]}


def _text(value: object) -> str:
    return yaml.safe_dump(value, width=10_000)


def _global(node: dict, gid: str) -> dict:
    (found,) = [g for g in node["globals"] if g["id"] == gid]
    return found


def _script(node: dict, sid: str) -> dict:
    (found,) = [s for s in node["script"] if s["id"] == sid]
    return found


@pytest.mark.parametrize("name", sorted(NODES))
@pytest.mark.parametrize("action", sorted(V2_ACTIONS))
def test_each_sequenced_action_takes_the_arguments_the_spec_names(name, action):
    declared = _actions(NODES[name])[action]
    assert declared["variables"] == V2_ACTIONS[action]


@pytest.mark.parametrize("name", sorted(NODES))
@pytest.mark.parametrize("action", sorted(V2_ACTIONS))
def test_each_sequenced_action_decides_through_take_v2_and_always_answers(name, action):
    """take_v2 makes the decision; the action publishes whatever the verdict,
    so every delivery is acknowledged (spec section 2)."""
    steps = _actions(NODES[name])[action]["then"]
    body = _text(steps)
    assert "${take_v2}" in body
    assert "take_v2(" in body
    assert steps[-1] == PUBLISH
    # a probe or an open changes nothing drawn: nothing to render or time
    assert ({"script.execute": "after_v2"} in steps) == (action not in ("probe_v2", "open_v2"))
    for variable in V2_ACTIONS[action]:
        assert variable in body


@pytest.mark.parametrize("name", sorted(NODES))
@pytest.mark.parametrize("action", LEGACY_ACTIONS)
def test_every_legacy_action_is_counted_and_published(name, action):
    """Spec section 7: an unsequenced action leaves the numbers alone, adds
    one to the report's legacy count and publishes - only once it was taken
    (a refused one changes nothing)."""
    body = _text(_actions(NODES[name])[action]["then"])
    assert "id(legacy_count)" in body
    assert "publish_display_state" in body


@pytest.mark.parametrize("name", sorted(NODES))
def test_the_display_state_sensor_is_diagnostic(name):
    (sensor,) = [s for s in NODES[name]["text_sensor"] if s.get("id") == "display_state"]
    assert sensor["name"] == "Display state"
    assert sensor["platform"] == "template"
    assert sensor["entity_category"] == "diagnostic"


@pytest.mark.parametrize("name", sorted(NODES))
@pytest.mark.parametrize(
    ("gid", "kind", "initial"),
    [
        ("boot_id", "uint32_t", "0"),
        ("report_counter", "uint32_t", "0"),
        ("report_published", "bool", "false"),
        ("picture_seq", "uint32_t", "0"),
        ("levels_seq", "uint32_t", "0"),
        ("legacy_count", "uint32_t", "0"),
        ("refused_count", "uint32_t", "0"),
        ("picture_sent", "bool", "false"),
        ("locate_seq", "uint32_t", "0"),
        ("probe_nonce", "uint32_t", "0"),
        ("session_id", "uint32_t", "0"),
        ("session_nonce", "uint32_t", "0"),
        ("locate_session", "uint32_t", "0"),
    ],
)
def test_the_protocol_state_starts_over_with_each_boot(name, gid, kind, initial):
    glob = _global(NODES[name], gid)
    assert (glob["type"], str(glob["initial_value"]), glob["restore_value"]) == (
        kind,
        initial,
        False,
    )


@pytest.mark.parametrize("name", sorted(NODES))
def test_a_board_boots_with_a_random_id_dark_cells_and_a_first_report(name):
    boot = NODES[name]["esphome"]["on_boot"]
    body = _text(boot)
    assert "random_uint32()" in body and "id(boot_id)" in body
    assert "id(cell_state)" in body and "'.'" in body
    assert "publish_display_state" in body


@pytest.mark.parametrize("name", sorted(NODES))
def test_the_report_is_built_by_the_tested_lambdas(name):
    body = _text(_script(NODES[name], "publish_display_state")["then"])
    for block in ("${report_crc32}", "${picture_text}", "${report_text}"):
        assert block in body
    for state in (
        "id(boot_id)",
        "id(report_counter)",
        "id(picture_seq)",
        "id(levels_seq)",
        "id(picture_sent)",
        "id(locate_seq)",
        "id(legacy_count)",
        "id(refused_count)",
        "id(probe_nonce)",
        "id(session_id)",
        "id(session_nonce)",
        "id(locate_session)",
        "id(display_state).publish_state",
        "safe_reboot",
    ):
        assert state in body


@pytest.mark.parametrize("name", sorted(NODES))
def test_a_hold_that_runs_out_is_reported(name):
    steps = _script(NODES[name], "hold_locator")["then"]
    assert steps[-1] == PUBLISH


@pytest.mark.parametrize("name", sorted(NODES))
def test_a_legacy_locate_is_not_mistaken_for_a_sequenced_one(name):
    body = _text(_actions(NODES[name])["light_bin"]["then"])
    assert "id(locate_seq) = 0" in body
    assert "id(locate_session) = 0" in body


@pytest.mark.parametrize("name", sorted(NODES))
def test_a_full_session_counter_restarts_the_board(name):
    body = _text(_actions(NODES[name])["open_v2"]["then"])
    assert "kV2Reboot" in body and "App.safe_reboot()" in body


@pytest.mark.parametrize("name", sorted(NODES))
@pytest.mark.parametrize("action", ["paint_v2", "locate_v2", "levels_v2", "manual_v2"])
def test_every_sequenced_command_hands_its_session_to_take_v2(name, action):
    body = _text(_actions(NODES[name])[action]["then"])
    assert "session};" in "".join(body.split()), "the command carries the session"
