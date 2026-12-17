"""The integration tells you when a rack controller needs re-flashing.

HACS updates the integration; it cannot touch the ESPHome configs in your
Device Builder. And Home Assistant's own Firmware update entity compares
ESPHome versions, not configs, so it never says that a cellartracker release
changed the boards. Each example node therefore declares
`esphome: project: name: guvhas.cellartracker`, with the release that last
changed it as the version. Home Assistant's ESPHome integration files such a
board under manufacturer "guvhas", model "cellartracker", with that version
first in its software version. The integration compares it with
FIRMWARE_VERSION and raises a Repairs issue per board that is behind.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import pathlib
import re

import pytest
import yaml

from cellar_tracker import async_setup_entry
from cellar_tracker.const import DOMAIN, FIRMWARE_VERSION, PROJECT_NAME
from cellar_tracker.firmware import (
    ISSUE_PREFIX,
    async_check_firmware,
    board_version,
    is_older,
)
from conftest import ConfigEntry, FakeBus, SetupHass

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
NODE_FILES = sorted((REPO_ROOT / "examples" / "esphome").glob("winerack*led.yaml"))
COMPONENT = REPO_ROOT / "custom_components" / "cellar_tracker"
REGISTRY_UPDATED = "device_registry_updated"


class Hass:
    def __init__(self):
        self.bus = FakeBus()
        self.device_registry = None
        self.issue_registry = None


@pytest.fixture
def hass():
    return Hass()


def board(hass, device_id, version, name=None, **kwargs):
    from homeassistant.helpers import device_registry as dr

    sw = None if version is None else f"{version} (ESPHome 2026.11.2)"
    return dr.async_get(hass).add(device_id, name=name or device_id, sw_version=sw, **kwargs)


def issues(hass):
    from homeassistant.helpers import issue_registry as ir

    return {
        issue_id: issue
        for (domain, issue_id), issue in ir.async_get(hass).issues.items()
        if domain == DOMAIN
    }


# --------------------------------------------------------------------------
# Versions
# --------------------------------------------------------------------------
def test_the_board_version_is_the_project_version():
    assert board_version("0.0.36 (ESPHome 2026.11.2)") == "0.0.36"
    assert board_version("0.0.36") == "0.0.36"
    assert board_version(None) is None
    assert board_version("") is None


@pytest.mark.parametrize(
    ("installed", "expected", "older"),
    [
        ("0.0.35", "0.0.36", True),
        ("0.0.36", "0.0.36", False),
        ("0.0.37", "0.0.36", False),
        ("0.0.9", "0.0.36", True),  # numbers, not text
        ("0.0.36", "0.0.36b", True),
        ("0.0.36b", "0.0.36", False),
        ("0.1.0", "0.0.36", False),
        ("not a version", "0.0.36", True),
    ],
)
def test_versions_compare_as_numbers(installed, expected, older):
    assert is_older(installed, expected) is older


# --------------------------------------------------------------------------
# Repairs issues
# --------------------------------------------------------------------------
def test_a_board_behind_the_integration_gets_an_issue(hass):
    device = board(hass, "dev1", "0.0.30", name="winerack2led")
    async_check_firmware(hass)

    (issue,) = issues(hass).values()
    assert issue.issue_id == f"{ISSUE_PREFIX}{device.id}"
    assert issue.translation_key == "firmware_outdated"
    assert issue.is_fixable is False
    assert issue.severity == "warning"
    assert issue.translation_placeholders == {
        "name": "winerack2led",
        "installed": "0.0.30",
        "expected": FIRMWARE_VERSION,
    }


def test_a_renamed_board_is_called_what_you_named_it(hass):
    board(hass, "dev1", "0.0.30", name="winerack2led", name_by_user="Rack 2 LEDs")
    async_check_firmware(hass)
    (issue,) = issues(hass).values()
    assert issue.translation_placeholders["name"] == "Rack 2 LEDs"


def test_a_board_on_the_current_firmware_gets_none(hass):
    board(hass, "dev1", FIRMWARE_VERSION)
    board(hass, "dev2", "99.0.0")
    async_check_firmware(hass)
    assert issues(hass) == {}


def test_a_board_that_reports_no_version_is_flagged(hass):
    board(hass, "dev1", None)
    async_check_firmware(hass)
    (issue,) = issues(hass).values()
    assert issue.translation_placeholders["installed"] == "unknown"


def test_other_esphome_devices_are_left_alone(hass):
    board(hass, "plug", None, manufacturer="espressif", model="esp32dev")
    board(hass, "other", "0.0.1", manufacturer="someone", model="cellartracker")
    board(hass, "other2", "0.0.1", manufacturer="guvhas", model="something-else")
    async_check_firmware(hass)
    assert issues(hass) == {}


def test_each_board_behind_gets_its_own_issue(hass):
    board(hass, "a", "0.0.30")
    board(hass, "b", "0.0.30")
    board(hass, "c", FIRMWARE_VERSION)
    async_check_firmware(hass)
    assert set(issues(hass)) == {f"{ISSUE_PREFIX}a", f"{ISSUE_PREFIX}b"}


def test_flashing_the_board_clears_its_issue(hass):
    device = board(hass, "dev1", "0.0.30")
    async_check_firmware(hass)
    device.sw_version = f"{FIRMWARE_VERSION} (ESPHome 2026.11.2)"
    async_check_firmware(hass)
    assert issues(hass) == {}


def test_removing_the_board_clears_its_issue(hass):
    board(hass, "dev1", "0.0.30")
    async_check_firmware(hass)
    hass.device_registry.devices.clear()
    async_check_firmware(hass)
    assert issues(hass) == {}


def test_other_integrations_issues_are_not_touched(hass):
    from homeassistant.helpers import issue_registry as ir

    ir.async_create_issue(hass, "esphome", f"{ISSUE_PREFIX}x", is_fixable=False)
    ir.async_create_issue(hass, DOMAIN, "something_else", is_fixable=False)
    async_check_firmware(hass)
    assert set(ir.async_get(hass).issues) == {
        ("esphome", f"{ISSUE_PREFIX}x"),
        (DOMAIN, "something_else"),
    }


# --------------------------------------------------------------------------
# Wired into the integration
# --------------------------------------------------------------------------
@pytest.fixture
def setup_hass(monkeypatch):
    import cellar_tracker

    class _Coordinator:
        racks: list = []

        async def async_config_entry_first_refresh(self):
            return None

    monkeypatch.setattr(cellar_tracker, "WineCellarData", lambda hass, entry: _Coordinator())
    # Putting the racks out at startup is another test's subject.
    monkeypatch.setattr(cellar_tracker, "async_at_started", lambda hass, action: lambda: None)
    return SetupHass()


def test_setup_checks_the_boards(setup_hass):
    board(setup_hass, "dev1", "0.0.30")
    asyncio.run(async_setup_entry(setup_hass, ConfigEntry()))
    assert set(issues(setup_hass)) == {f"{ISSUE_PREFIX}dev1"}


def test_a_board_that_reconnects_is_checked_again(setup_hass):
    """Re-flashing updates the board's device entry, which fires
    device_registry_updated: the issue goes without a restart."""
    device = board(setup_hass, "dev1", "0.0.30")
    asyncio.run(async_setup_entry(setup_hass, ConfigEntry()))
    device.sw_version = f"{FIRMWARE_VERSION} (ESPHome 2026.11.2)"
    setup_hass.bus.deliver(REGISTRY_UPDATED, {"action": "update", "device_id": "dev1"})
    assert issues(setup_hass) == {}


def test_unloading_stops_listening(setup_hass):
    entry = ConfigEntry()
    asyncio.run(async_setup_entry(setup_hass, entry))
    # The board directory's own and the power link's first (0.0.48: who owns
    # the racks is settled before anything is shown), then the firmware
    # check's.
    assert [kind for kind, _ in setup_hass.bus.listeners] == [
        REGISTRY_UPDATED,
        "entity_registry_updated",
        "state_changed",
        "state_changed",
        REGISTRY_UPDATED,  # the power link follows older boards itself (4B)
        "entity_registry_updated",
        "cellartracker_rack_sent",  # and the paint blueprint's confirmations
        "automation_reloaded",  # and older paint blueprints still in use
        REGISTRY_UPDATED,
    ]
    # The update listener is registered the same way but takes arguments;
    # what Home Assistant calls at unload are the argument-free callbacks.
    for unload in entry.unload_callbacks:
        if not inspect.signature(unload).parameters:
            unload()
    assert setup_hass.bus.listeners == []


# --------------------------------------------------------------------------
# The boards, the constant and the release notes agree
# --------------------------------------------------------------------------
class _Loader(yaml.SafeLoader):
    pass


_Loader.add_multi_constructor(
    "!",
    lambda loader, suffix, node: loader.construct_scalar(node),  # type: ignore[arg-type]
)


@pytest.mark.parametrize("node_file", NODE_FILES, ids=lambda p: p.stem)
def test_every_node_reports_the_firmware_version(node_file):
    project = yaml.load(node_file.read_text(), Loader=_Loader)["esphome"]["project"]
    assert project == {"name": PROJECT_NAME, "version": FIRMWARE_VERSION}


def test_the_project_name_is_what_home_assistant_splits():
    """Home Assistant's ESPHome integration splits it on the dot into
    manufacturer and model, so it must have exactly one."""
    assert re.fullmatch(r"[a-z0-9_-]+\.[a-z0-9_-]+", PROJECT_NAME)


def test_the_firmware_version_is_a_release_that_says_re_flash():
    """FIRMWARE_VERSION is the release that last changed a board. Its notes
    must tell people to re-flash, or the issue points at nothing."""
    notes = REPO_ROOT / "release_notes" / f"{FIRMWARE_VERSION}.md"
    assert notes.is_file()
    assert "re-flash" in notes.read_text().lower()


def test_the_firmware_version_is_not_ahead_of_the_integration():
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    assert not is_older(manifest["version"], FIRMWARE_VERSION)


@pytest.mark.parametrize("strings_file", ["strings.json", "translations/en.json"])
def test_the_issue_has_text(strings_file):
    issue = json.loads((COMPONENT / strings_file).read_text())["issues"]["firmware_outdated"]
    assert issue["title"]
    for placeholder in ("{name}", "{installed}", "{expected}"):
        assert placeholder in issue["description"]


def test_the_issue_links_to_the_readme_section():
    from cellar_tracker.firmware import LEARN_MORE_URL

    anchor = LEARN_MORE_URL.split("#", 1)[1]
    headings = re.findall(r"^#+ (.+)$", (REPO_ROOT / "README.md").read_text(), re.MULTILINE)
    assert anchor in {h.lower().replace(" ", "-") for h in headings}


def _unload(entry):
    for unload in entry.unload_callbacks:
        if not inspect.signature(unload).parameters:
            unload()


def test_unloading_takes_the_issues_with_it(setup_hass):
    """Removing or disabling the integration must not leave Repairs notices
    behind that nothing will ever clear."""
    board(setup_hass, "dev1", "0.0.30")
    entry = ConfigEntry()
    asyncio.run(async_setup_entry(setup_hass, entry))
    assert issues(setup_hass)
    _unload(entry)
    assert issues(setup_hass) == {}


def test_unloading_leaves_other_issues_alone(setup_hass):
    from homeassistant.helpers import issue_registry as ir

    entry = ConfigEntry()
    asyncio.run(async_setup_entry(setup_hass, entry))
    ir.async_create_issue(setup_hass, DOMAIN, "something_else", is_fixable=False)
    ir.async_create_issue(setup_hass, "esphome", f"{ISSUE_PREFIX}x", is_fixable=False)
    _unload(entry)
    assert set(ir.async_get(setup_hass).issues) == {
        (DOMAIN, "something_else"),
        ("esphome", f"{ISSUE_PREFIX}x"),
    }
