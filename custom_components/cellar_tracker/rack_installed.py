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
A copy that is missing or behind is written again at setup, through the
same retry and Repairs. A store that cannot be read at all marks nothing -
every rack installed and reserved at its maximum - says so
(rack_boards_lost), is never written over, and is read again (10 s doubling
to 5 min, and at every reload) until it can be; choices the person makes
meanwhile are applied on top of what it holds. A store read whole-but-lost
(corrupt, damaged) marks nothing too, and is written again only when the
person makes a choice: a reload never acknowledges a loss (Gustav's
re-review of PR 61).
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
        #: What both copies were last read back holding; None when unknown
        #: (a copy is missing, behind or may disagree): write both again.
        self.durable: frozenset[str] | None = None
        self.generation = 0
        #: The store has not been read (yet, or could not be): what it holds
        #: is unknown, so nothing is written over it until a read succeeds.
        self.unreadable = True
        #: Choices the person made while the store was unreadable, applied
        #: on top of what the read finds (location_key -> installed).
        self.decisions: dict[str, bool] = {}
        self.lock = asyncio.Lock()
        self.retry_in = SAVE_RETRY
        self.cancel_retry: Callable[[], None] | None = None
        self.load_retry_in = SAVE_RETRY
        self.cancel_load: Callable[[], None] | None = None
        #: An entry is set up: retries may be scheduled. Cleared on unload,
        #: so a retry already running then schedules no next one.
        self.running = False

    @property
    def dirty(self) -> bool:
        return not self.unreadable and self.absent != self.durable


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
    if marks.unreadable:
        marks.decisions[key] = value
    now = marks.absent
    new = now - {key} if value else now | {key}
    if new == now:
        return False
    marks.absent = new
    async_dispatcher_send(hass, SIGNAL_RACK_INSTALLED)
    return True


async def async_setup_installed(hass: HomeAssistant) -> Callable[[], None]:
    """Read the marks once per Home Assistant run (a reload keeps memory,
    and reads again only a store that could not be read), then write back
    a copy that is missing or behind, or a change still waiting; returns
    what stops the retries."""
    marks = _marks(hass)
    if marks is None:
        marks = hass.data[_DATA] = _Marks(hass)
    marks.running = True
    if marks.unreadable:
        await _load(hass, marks)
    elif marks.dirty:
        await _save(hass, marks)

    @callback
    def _stop() -> None:
        marks.running = False
        for cancel in (marks.cancel_retry, marks.cancel_load):
            if cancel is not None:
                cancel()
        marks.cancel_retry = marks.cancel_load = None

    return _stop


async def _load(hass: HomeAssistant, marks: _Marks) -> None:
    """Read the store. Unreadable: keep every rack installed (plus the
    person's own choices), write nothing, read again later. Lost or damaged:
    the same, but nothing is written until the person decides again.

    Under the same lock as every write, and only while still unread: a read
    retry and a reload that overlap recover once, and a recovery that
    finishes late can never apply an older store over a newer choice
    (Gustav's re-review of 2516902)."""
    async with marks.lock:
        if not marks.unreadable:
            return  # recovered meanwhile: what is in memory is newer
        if marks.cancel_load is not None:
            marks.cancel_load()
            marks.cancel_load = None
        try:
            loaded = await marks.store.load(_parse)
        except Unreadable as err:
            _LOGGER.warning("Could not read which racks have their boards installed: %s", err)
            _issue(hass, ISSUE_LOST, {"reason": "unreadable"})
            _load_later(hass, marks)
            return
        marks.unreadable = False
        marks.load_retry_in = SAVE_RETRY
        marks.generation = max(marks.generation, loaded.generation)
        # Taken after the read: a choice made while it ran is applied too.
        decisions, marks.decisions = marks.decisions, {}
        before = marks.absent
        if loaded.lost:
            _LOGGER.warning(
                "Which racks have their boards installed was lost (%s): every rack is installed",
                loaded.reason,
            )
            _issue(hass, ISSUE_LOST, {"reason": loaded.reason or "unknown"})
            # Nothing to write back: only a choice the person makes is.
            marks.durable = frozenset()
            found: frozenset[str] = frozenset()
        else:
            ir.async_delete_issue(hass, DOMAIN, ISSUE_LOST)
            found = loaded.value or frozenset()
            marks.durable = None if loaded.restore else found
        for key, value in decisions.items():
            found = found - {key} if value else found | {key}
        marks.absent = found
        if found != before:
            async_dispatcher_send(hass, SIGNAL_RACK_INSTALLED)
        if not marks.dirty:
            # Every choice made while unread is already what the store holds.
            ir.async_delete_issue(hass, DOMAIN, ISSUE_NOT_SAVED)
            return
        saved = await _write(hass, marks)
    if saved:
        await _after_save(hass, marks)


def _load_later(hass: HomeAssistant, marks: _Marks) -> None:
    if not marks.running:
        return  # unloaded: the next setup reads again

    async def _retry(_now: Any) -> None:
        marks.cancel_load = None
        if marks.unreadable:
            await _load(hass, marks)

    marks.cancel_load = async_call_later(hass, marks.load_retry_in, _retry)
    marks.load_retry_in = min(marks.load_retry_in * 2, SAVE_RETRY_MAX)


async def _save(hass: HomeAssistant, marks: _Marks) -> bool:
    """Write the marks as they are now; True once both copies read them back."""
    if marks.unreadable:
        # Unread history is never written over: the read retry saves the
        # person's choices once it has recovered what is there.
        _issue(hass, ISSUE_NOT_SAVED, {"racks": _names(marks.absent)})
        return False
    async with marks.lock:
        saved = await _write(hass, marks)
    if not saved:
        return False
    return await _after_save(hass, marks)


async def _write(hass: HomeAssistant, marks: _Marks) -> bool:
    """One write of the marks as they are now. Hold marks.lock."""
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
    return True


async def _after_save(hass: HomeAssistant, marks: _Marks) -> bool:
    for issue_id in (ISSUE_NOT_SAVED, ISSUE_LOST):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    if marks.dirty:  # changed again while this write ran
        return await _save(hass, marks)
    return True


def _retry_later(hass: HomeAssistant, marks: _Marks) -> None:
    if marks.cancel_retry is not None or not marks.running:
        return  # one at a time; unloaded: the next setup saves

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
