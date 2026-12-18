"""Tell the user when a rack controller is behind the release they installed.

HACS updates this integration, but the ESPHome configs live in the user's
Device Builder and are re-flashed by hand. Home Assistant's own Firmware update
entity compares ESPHome versions, not configs, so it never says a cellartracker
release changed the boards. Each example node declares
``esphome: project: name: guvhas.cellartracker`` with the release that last
changed it; the ESPHome integration files such a board under manufacturer
``guvhas`` and model ``cellartracker`` with that version first in its software
version. A board reporting an older one gets a Repairs issue, which goes away
by itself once the board is re-flashed and reconnects.

Boards flashed before the project version existed report no project at all and
are not found; the release notes that introduce it say to re-flash.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, FIRMWARE_VERSION, PROJECT_NAME

ISSUE_PREFIX = "firmware_outdated_"
TRANSLATION_KEY = "firmware_outdated"
LEARN_MORE_URL = "https://github.com/GuvHas/cellartracker#updating-the-rack-controllers"

_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)([a-z]?)$")


def board_version(sw_version: str | None) -> str | None:
    """The project version out of "<version> (ESPHome <esphome version>)"."""
    if not sw_version:
        return None
    return sw_version.split(" (", 1)[0].strip() or None


def _key(version: str) -> tuple[int, int, int, str] | None:
    match = _VERSION.match(version.strip())
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3]), match[4]


def version_key(version: str) -> tuple[int, int, int, str] | None:
    """A release as comparable numbers, or None when it cannot be read."""
    return _key(version)


def is_older(installed: str, expected: str) -> bool:
    """Whether `installed` is behind `expected`. Unreadable counts as behind."""
    have, want = _key(installed), _key(expected)
    if have is None or want is None:
        return True
    return have < want


@callback
def async_check_firmware(hass: HomeAssistant) -> None:
    """Raise or clear one Repairs issue per rack controller."""
    manufacturer, model = PROJECT_NAME.split(".", 1)
    wanted: set[str] = set()
    for device in dr.async_get(hass).devices.values():
        if device.manufacturer != manufacturer or device.model != model:
            continue
        installed = board_version(device.sw_version)
        if installed is not None and not is_older(installed, FIRMWARE_VERSION):
            continue
        issue_id = f"{ISSUE_PREFIX}{device.id}"
        wanted.add(issue_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            learn_more_url=LEARN_MORE_URL,
            translation_key=TRANSLATION_KEY,
            translation_placeholders={
                "name": device.name_by_user or device.name or device.id,
                "installed": installed or "unknown",
                "expected": FIRMWARE_VERSION,
            },
        )
    _async_delete_issues(hass, keep=wanted)


@callback
def _async_delete_issues(hass: HomeAssistant, keep: set[str]) -> None:
    """Delete this integration's firmware issues, except those in `keep`."""
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(ISSUE_PREFIX) and issue_id not in keep:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def async_setup_firmware_check(hass: HomeAssistant) -> Callable[[], None]:
    """Check now and whenever a device changes.

    Returns what to call on unload: it stops listening and takes the issues
    with it, so removing or disabling the integration leaves no notice behind
    that nothing would ever clear.
    """
    async_check_firmware(hass)

    @callback
    def _device_changed(_event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        async_check_firmware(hass)

    stop_listening = hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _device_changed)

    @callback
    def _unload() -> None:
        stop_listening()
        _async_delete_issues(hass, keep=set())

    return _unload
