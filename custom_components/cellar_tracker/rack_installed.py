"""Whether each rack's boards are installed (0.0.49).

The integration cannot tell an unpowered board from one that dropped off
Wi-Fi with its LEDs lit, so it keeps a rack whose boards it cannot reach
reserved at their maximum. For a rack whose boards are not there yet that is
wrong, and it holds back every other rack. The rack's **Boards installed**
switch says so: off, the rack reserves nothing and is sent nothing - unless a
reporting board places itself on it, which is proof that it is there
(board_link.board_accounting).

Kept in the integration's own storage, read before the board link starts, so
the first reservation after a restart already leaves the rack out. Keyed by
the rack's Location as compared (racks.location_key). Every rack is
installed unless marked otherwise.

Saved through VerifiedStore (a primary and a mirror, each read back), not a
plain Store: Home Assistant's async_save swallows write errors, and a lost
"installed again" would bring a rack back at 0 A after a restart (Gustav,
2026-12-19). A save that did not take is shown in Repairs
(rack_boards_not_saved) and retried, 10 s doubling to 5 min, until it lands.
A file that cannot be read whole marks nothing - every rack installed and
reserved at its maximum - and says so (rack_boards_lost).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from .board_store import Unreadable, VerifiedStore
from .const import DOMAIN
from .racks import location_key

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.rack_boards"
MIRROR_KEY = f"{DOMAIN}.rack_boards_mirror"
STORAGE_VERSION = 1
#: Sent when a rack is marked installed or not.
SIGNAL_RACK_INSTALLED = f"{DOMAIN}_rack_installed"
#: Retry of a save that did not take: first after this, doubling to the max.
SAVE_RETRY = 10
SAVE_RETRY_MAX = 300

ISSUE_NOT_SAVED = "rack_boards_not_saved"
ISSUE_LOST = "rack_boards_lost"
LEARN_MORE_URL = "https://github.com/GuvHas/cellartracker#confirmed-board-state"

_DATA = f"{DOMAIN}_racks_not_installed"


class _Marks:
    """The marks of this Home Assistant run, kept across entry reloads."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.store = VerifiedStore(hass, STORAGE_VERSION, STORAGE_KEY, MIRROR_KEY)
        self.absent: frozenset[str] = frozenset()
        #: What both copies were last read back holding; None when unknown.
        self.durable: frozenset[str] | None = None
        self.generation = 0
        self.lock = asyncio.Lock()
        self.retry_in = SAVE_RETRY
        self.cancel_retry: Callable[[], None] | None = None

    @property
    def dirty(self) -> bool:
        return self.absent != self.durable


def _marks(hass: HomeAssistant) -> _Marks | None:
    marks: _Marks | None = hass.data.get(_DATA)
    return marks


def _parse(raw: dict[str, Any]) -> tuple[frozenset[str], bool]:
    marked = raw.get("not_installed")
    if not isinstance(marked, list) or not all(isinstance(m, str) for m in marked):
        return frozenset(), False  # damaged: nothing salvaged, every rack installed
    return frozenset(location_key(m) for m in marked), True


def absent(hass: HomeAssistant) -> frozenset[str]:
    """The racks (location_key) marked as having no boards installed."""
    marks = _marks(hass)
    return frozenset() if marks is None else marks.absent


def installed(hass: HomeAssistant, location: str) -> bool:
    return location_key(location) not in absent(hass)


@callback
def set_installed(hass: HomeAssistant, location: str, value: bool) -> bool:
    """Mark a rack in memory; True when that changed anything (then signalled)."""
    marks = _marks(hass)
    if marks is None:
        marks = hass.data[_DATA] = _Marks(hass)
    key = location_key(location)
    now = marks.absent
    new = now - {key} if value else now | {key}
    if new == now:
        return False
    marks.absent = new
    async_dispatcher_send(hass, SIGNAL_RACK_INSTALLED)
    return True


async def async_setup_installed(hass: HomeAssistant) -> Callable[[], None]:
    """Read the marks once per Home Assistant run (a reload keeps memory)
    and save any change still waiting; returns what stops the retry."""
    marks = _marks(hass)
    if marks is None:
        marks = hass.data[_DATA] = _Marks(hass)
        await _load(hass, marks)
    elif marks.dirty:
        await _save(hass, marks)

    @callback
    def _stop() -> None:
        if marks.cancel_retry is not None:
            marks.cancel_retry()
            marks.cancel_retry = None

    return _stop


async def _load(hass: HomeAssistant, marks: _Marks) -> None:
    try:
        loaded = await marks.store.load(_parse)
    except Unreadable as err:
        _LOGGER.warning("Could not read which racks have their boards installed: %s", err)
        _issue(hass, ISSUE_LOST, {"reason": "unreadable"})
        return
    marks.generation = loaded.generation
    if loaded.lost:
        _LOGGER.warning(
            "Which racks have their boards installed was lost (%s): every rack is installed",
            loaded.reason,
        )
        _issue(hass, ISSUE_LOST, {"reason": loaded.reason or "unknown"})
        return
    marks.absent = loaded.value or frozenset()
    marks.durable = None if loaded.restore else marks.absent


async def _save(hass: HomeAssistant, marks: _Marks) -> bool:
    """Write the marks as they are now; True once both copies read them back."""
    async with marks.lock:
        snapshot = marks.absent
        if snapshot == marks.durable:
            return True
        marks.generation += 1  # never reused, even if this write fails
        marks.durable = None  # the copies may disagree from here
        payload = {"generation": marks.generation, "not_installed": sorted(snapshot)}
        if not await marks.store.save(payload):
            _issue(hass, ISSUE_NOT_SAVED, {"racks": _names(snapshot)})
            _retry_later(hass, marks)
            return False
        marks.durable = snapshot
        marks.retry_in = SAVE_RETRY
    for issue_id in (ISSUE_NOT_SAVED, ISSUE_LOST):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    if marks.dirty:  # changed again while this write ran
        return await _save(hass, marks)
    return True


def _retry_later(hass: HomeAssistant, marks: _Marks) -> None:
    if marks.cancel_retry is not None:
        return

    async def _retry(_now: Any) -> None:
        marks.cancel_retry = None
        await _save(hass, marks)

    marks.cancel_retry = async_call_later(hass, marks.retry_in, _retry)
    marks.retry_in = min(marks.retry_in * 2, SAVE_RETRY_MAX)


def _names(snapshot: frozenset[str]) -> str:
    return ", ".join(sorted(snapshot)) or "none"


def _issue(hass: HomeAssistant, issue_id: str, placeholders: dict[str, str]) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        learn_more_url=LEARN_MORE_URL,
        translation_key=issue_id,
        translation_placeholders=placeholders,
    )


async def async_store_installed(hass: HomeAssistant, location: str, value: bool) -> None:
    """Mark a rack and save the marks (a save that does not take is retried
    and shown in Repairs; the switch follows memory at once)."""
    if set_installed(hass, location, value):
        marks = _marks(hass)
        assert marks is not None
        await _save(hass, marks)
