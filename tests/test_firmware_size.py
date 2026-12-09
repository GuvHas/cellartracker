"""The firmware build check's verdict on a compile log.

CI compiles each node with `esphome compile` (GitHub's runners can download the
ESP toolchain; this repository's other jobs only validate). ESPHome ends a
build with PlatformIO-style lines, on either toolchain:

    RAM:   [====      ]  26.5% (used 47932 bytes from 180736 bytes)
    Flash: [===       ]  48.4% (used 888511 bytes from 1835008 bytes)

tests/firmware_size.py reads them and fails the job when the image would leave
too little room in its OTA slot, or when the lines are missing - a build check
that cannot find its numbers must not pass quietly.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml
from firmware_size import FLASH_LIMIT, RAM_LIMIT, SizeError, check, parse

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
NODE_FILES = sorted((REPO_ROOT / "examples" / "esphome").glob("winerack*led.yaml"))

LOG = """\
INFO Compiling app...
Linking .pioenvs/winerack2led/firmware.elf
RAM:   [==        ]  17.0% (used 55704 bytes from 327680 bytes)
Flash: [======    ]  58.6% (used 1075493 bytes from 1835008 bytes)
INFO Successfully compiled program.
"""


def test_reads_both_lines():
    sizes = parse(LOG)
    assert sizes["flash"] == (1075493, 1835008)
    assert sizes["ram"] == (55704, 327680)


def test_a_build_with_room_passes():
    used = check(LOG)
    assert used["flash"] == pytest.approx(0.586, abs=0.001)
    assert used["ram"] == pytest.approx(0.17, abs=0.001)


def test_the_last_report_counts():
    """A log can hold an earlier build's lines (a retried step); the final
    image is the one that ships."""
    earlier = LOG.replace("1075493", "1800000")
    assert parse(earlier + LOG)["flash"] == (1075493, 1835008)


def test_too_little_room_for_the_next_update_fails():
    full = LOG.replace("used 1075493 bytes", f"used {int(1835008 * (FLASH_LIMIT + 0.01))} bytes")
    with pytest.raises(SizeError, match="Flash"):
        check(full)


def test_too_much_static_ram_fails():
    """Static RAM is what is left for the heap, which an OTA upload and the
    API both need at the same time."""
    full = LOG.replace("used 55704 bytes", f"used {int(327680 * (RAM_LIMIT + 0.01))} bytes")
    with pytest.raises(SizeError, match="RAM"):
        check(full)


@pytest.mark.parametrize("missing", ["Flash:", "RAM:"])
def test_a_log_without_the_numbers_fails(missing):
    log = "\n".join(line for line in LOG.splitlines() if not line.startswith(missing))
    with pytest.raises(SizeError, match="no .* line"):
        check(log)


def test_the_limits_leave_real_headroom():
    assert 0.5 <= FLASH_LIMIT <= 0.85
    assert 0.5 <= RAM_LIMIT <= 0.85


def test_ci_compiles_every_node_and_checks_its_size():
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())
    job = workflow["jobs"]["firmware"]
    assert sorted(job["strategy"]["matrix"]["node"]) == [f.stem for f in NODE_FILES]
    script = "\n".join(step.get("run", "") for step in job["steps"])
    assert "esphome compile" in script
    assert "tests/firmware_size.py" in script
