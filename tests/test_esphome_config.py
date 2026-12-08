"""Every example node is a configuration ESPHome accepts.

The rest of the suite checks the nodes' YAML by reading it. This asks ESPHome
itself, so a key that was renamed or removed upstream, a bad pin or a
substitution that no longer resolves fails here instead of in your Device
Builder. See tests/esphome_config.py for how, and why it can skip.
"""

from __future__ import annotations

import pathlib

import pytest
from esphome_config import NODE_FILES, requires_esphome, resolved, run

pytestmark = requires_esphome


def test_there_are_nodes_to_validate():
    assert [f.name for f in NODE_FILES] == [
        "winerack1aled.yaml",
        "winerack1bled.yaml",
        "winerack2led.yaml",
    ]


@pytest.mark.parametrize("node_file", NODE_FILES, ids=lambda p: p.stem)
def test_esphome_accepts_the_node(node_file: pathlib.Path):
    result = run(node_file)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Configuration is valid!" in result.stderr + result.stdout


@pytest.mark.parametrize("node_file", NODE_FILES, ids=lambda p: p.stem)
def test_the_resolved_config_is_the_node_it_came_from(node_file: pathlib.Path):
    assert resolved(node_file)["esphome"]["name"] == node_file.stem
