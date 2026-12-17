"""Discover the rack boards and keep track of them (0.0.48, phase 3).

Finds each board through the device registry - the ESPHome project's
manufacturer and model, as the firmware check does - its Display state entity
through the entity registry, and that entity's state; board_topology.classify
decides what each board is and which rows of each rack are confirmed-capable
or unknown. What is learned about each board (capability, last-known rows)
is kept in the integration's storage, so a board that disappears keeps its
rows reserved after a restart until it is forgotten on purpose
(``cellar_tracker.forget_board``). Repairs issues follow the directory: each
is raised while its cause lasts and deleted once it is gone.

A board's placement is only trusted from a report the boot-freshness
tracker vouches for (``async_board_report_fresh``, called from phase 4 on);
any other report leaves it where it was trusted to be (board_topology).

Storage is transactional: what is known becomes durable only once a write
succeeds; a failed write is retried with back-off; writes are serialized
across reloads, and a reloaded directory starts from the unloaded one's
newest state, so an older write can never overwrite a newer directory.

Listens to device and entity registry updates and to state changes of the
Display state entities only. Unload stops every listener and timer and takes
the issues with it. Nothing here sends anything to a board, and the power
controller does not read it yet.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from .board_report import Report
from .board_store import Loaded, Unreadable, VerifiedStore
from .board_topology import Board, Directory, Known, RackShape, classify, identity
from .const import DOMAIN, PROJECT_NAME
from .firmware import board_version
from .racks import Rack

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.boards"
#: A second copy: Home Assistant swallows write errors and turns a corrupt
#: file into "nothing stored", so one copy cannot tell loss from absence.
MIRROR_KEY = f"{DOMAIN}.boards_mirror"
STORAGE_VERSION = 1
SIGNAL_BOARDS = f"{DOMAIN}_boards"
LEARN_MORE_URL = "https://github.com/GuvHas/cellartracker/blob/main/docs/board-protocol.md"

_DATA = f"{DOMAIN}_board_directory"
#: The store, its write lock and any state an unload handed over. Kept for
#: Home Assistant's run, like the lighting store (rack_settings.py), so that
#: writes stay in order across reloads.
_PERSISTENCE = f"{DOMAIN}_boards_store"

#: Seconds after setup before a board that is still unplaced is an issue:
#: ESPHome connects and creates entities in the first moments of a start.
UNPLACED_GRACE = 300
#: Retry of a failed write: first after this, doubling to SAVE_RETRY_MAX.
SAVE_RETRY = 10
SAVE_RETRY_MAX = 300

#: Translation keys of the issues this module raises; an issue id is the kind,
#: "_", and the board's key or the rack's slug.
ISSUE_KINDS = (
    "board_missing",
    "board_reporting_disabled",
    "board_invalid_report",
    "board_unknown_location",
    "board_wrong_dimensions",
    "board_display_state_ambiguous",
    "board_unplaced",
    "board_history_lost",
    "rack_rows_overlap",
    "rack_rows_missing",
)

#: The Display state text sensor as the firmware declares it
#: (``id: display_state``, ``name: Display state``).
_ENTITY_TYPE = "text_sensor"
_OBJECT_ID = "display_state"
_NAME = "Display state"
_SUB_DEVICE = re.compile(r"@\d+$")


def _plain_mac(mac: str) -> str:
    return mac.lower().replace(":", "").replace("-", "")


def is_display_state(unique_id: Any, mac: str | None) -> bool:
    """Whether an ESPHome unique id is a board's own Display state sensor.

    The three formats aioesphomeapi builds (build_device_unique_id):
    v1 ``<mac>-text_sensor-display_state``, v2 ``<mac>-text_sensor-Display
    state``, v3 ``<mac>/0/text_sensor/Display state``. Entities of a
    sub-device (v1/v2 ``@<id>``, v3 a device id other than 0) are not the
    board's. Where the device has a MAC, the unique id must carry the same.
    """
    text = str(unique_id)
    if "/" in text:
        parts = text.split("/", 3)
        if len(parts) != 4:
            return False
        uid_mac, device, kind, name = parts
        if (device, kind, name) != ("0", _ENTITY_TYPE, _NAME):
            return False
    else:
        parts = text.split("-", 2)
        if len(parts) != 3:
            return False
        uid_mac, kind, name = parts
        if kind != _ENTITY_TYPE or _SUB_DEVICE.search(name) or name not in (_OBJECT_ID, _NAME):
            return False
    return mac is None or _plain_mac(uid_mac) == _plain_mac(mac)


def directory(hass: HomeAssistant) -> Directory | None:
    """The boards as last classified, or None while not set up."""
    tracker: BoardDirectory | None = hass.data.get(_DATA)
    return tracker.result if tracker is not None else None


_OPTIONAL_INT = ("first_row", "row_count", "rack_rows", "cols")
_OPTIONAL_STR = ("location", "device_id")
_FIELDS = {"key", "name", "capability", "sequenced", *_OPTIONAL_INT, *_OPTIONAL_STR}


def _record(key: Any, value: Any) -> Known | None:
    """One stored record, only if every field is what it should be."""
    if not isinstance(key, str) or not isinstance(value, dict) or not set(value) <= _FIELDS:
        return None
    if value.get("key") != key or not isinstance(value.get("name"), str):
        return None
    if value.get("capability") not in ("reporting", "legacy"):
        return None
    if not isinstance(value.get("sequenced", False), bool):
        return None
    for name in _OPTIONAL_INT:
        number = value.get(name)
        if number is not None and (
            isinstance(number, bool) or not isinstance(number, int) or number < 0
        ):
            return None
    if any(value.get(n) is not None and not isinstance(value[n], str) for n in _OPTIONAL_STR):
        return None
    placement = [value.get(n) for n in ("location", *_OPTIONAL_INT)]
    if any(v is None for v in placement) and any(v is not None for v in placement):
        return None  # a placement is whole or absent
    return Known(**value)


def _parse(payload: dict[str, Any]) -> tuple[dict[str, Known], bool]:
    """The records of a stored payload, and whether all of it was valid."""
    boards = payload.get("boards")
    whole = isinstance(boards, dict) and isinstance(payload.get("lost", False), bool)
    out: dict[str, Known] = {}
    for key, value in (boards if isinstance(boards, dict) else {}).items():
        record = _record(key, value)
        if record is None:
            _LOGGER.warning("The stored record for rack board %s is unusable", key)
            whole = False
        else:
            out[key] = record
    return out, whole


def _kind(issue_id: str) -> str | None:
    for kind in sorted(ISSUE_KINDS, key=len, reverse=True):
        if issue_id.startswith(f"{kind}_"):
            return kind
    return None


#: Whether the stored history is known: whole, lost (corrupt or damaged,
#: recorded until accepted), or unreadable (a load raised: retried).
COMPLETE, LOST, UNREADABLE = "complete", "lost", "unreadable"


class _Persistence:
    """One per Home Assistant run: the store and the order of its writes."""

    def __init__(self, store: VerifiedStore) -> None:
        self.store = store
        self.lock = asyncio.Lock()
        #: The highest generation written or read; each write goes above it.
        self.generation = 0
        #: The directory allowed to write; an unloaded one never writes over
        #: a newer one.
        self.owner: BoardDirectory | None = None
        #: The newest state of a directory unloaded before it was durable,
        #: and what it knew of the stored history.
        self.handed_over: dict[str, Known] | None = None
        self.handed_over_history = UNREADABLE
        self.handed_over_reason = ""
        #: Boards whose ``sequenced`` mark a copy was read with, or both
        #: copies were verified to hold: only these may be numbered.
        self.marked: set[str] = set()

    def read(self, records: dict[str, Known]) -> None:
        self.marked |= {key for key, record in records.items() if record.sequenced}


class BoardDirectory:
    def __init__(
        self,
        hass: HomeAssistant,
        racks: Callable[[], list[Rack]],
        persistence: _Persistence,
        known: dict[str, Known],
        history: str,
        durable: tuple[dict[str, Known], bool] | None,
        reason: str = "",
    ) -> None:
        self.hass = hass
        self._racks = racks
        self._persistence = persistence
        self._known = dict(known)
        #: COMPLETE, LOST or UNREADABLE. While UNREADABLE nothing is written:
        #: a write of what is visible now would erase every absent board.
        self._history = history
        self._lost_reason = reason
        #: What both copies were last verified to hold (records, lost flag);
        #: None when unknown, so the next write happens.
        self._durable = durable
        self._load_retry_in = SAVE_RETRY
        self._cancel_load: Callable[[], None] | None = None
        self._fresh: dict[str, Report] = {}
        self.result = Directory()
        self._watched: set[str] = set()
        self._grace_over = False
        self._closed = False
        self._writing = False
        self._retry_in = SAVE_RETRY
        self._cancel_retry: Callable[[], None] | None = None

    def _boards(self) -> list[Board]:
        manufacturer, model = PROJECT_NAME.split(".", 1)
        entities = er.async_get(self.hass)
        out = []
        for device in dr.async_get(self.hass).devices.values():
            if device.manufacturer != manufacturer or device.model != model:
                continue
            mac = next((v for kind, v in device.connections if kind == "mac"), None)
            matches = [
                e
                for e in er.async_entries_for_device(
                    entities, device.id, include_disabled_entities=True
                )
                if e.domain == "sensor"
                and e.platform == "esphome"
                and is_display_state(e.unique_id, mac)
            ]
            entity = matches[0] if len(matches) == 1 else None
            state = None
            if entity is not None:
                held = self.hass.states.get(entity.entity_id)
                state = held.state if held is not None else None
            out.append(
                Board(
                    key=identity(device.id, device.connections),
                    device_id=device.id,
                    name=device.name_by_user or device.name or device.id,
                    firmware=board_version(device.sw_version),
                    entity_id=entity.entity_id if entity is not None else None,
                    disabled=device.disabled_by is not None
                    or (entity is not None and entity.disabled_by is not None),
                    state=state,
                    ambiguous=len(matches) > 1,
                )
            )
        return out

    @callback
    def refresh(self) -> None:
        if self._closed:
            return
        boards = self._boards()
        self._watched = {b.entity_id for b in boards if b.entity_id}
        shapes = [RackShape(r.location, r.rows, r.cols) for r in self._racks()]
        before = self.result
        self.result = classify(
            boards,
            self._known,
            shapes,
            self._fresh,
            grace_over=self._grace_over,
            history_complete=self.history_complete,
        )
        self._known = dict(self.result.known)
        self._fresh = {k: v for k, v in self._fresh.items() if k in self._known}
        self._apply_issues()
        self._save_soon()
        if (before.boards, before.racks, before.unplaced, before.history_complete) != (
            self.result.boards,
            self.result.racks,
            self.result.unplaced,
            self.result.history_complete,
        ):
            async_dispatcher_send(self.hass, SIGNAL_BOARDS)

    def watched(self, entity_id: str) -> bool:
        return entity_id in self._watched

    @callback
    def vouch(self, key: str, report: Report) -> None:
        """The freshness tracker established this report as the board's newest."""
        self._fresh[key] = report
        self.refresh()

    @callback
    def grace_over(self) -> None:
        self._grace_over = True
        self.refresh()

    # --- storage -------------------------------------------------------------

    @property
    def history_complete(self) -> bool:
        return self._history == COMPLETE

    def _wanted(self) -> tuple[dict[str, Known], bool]:
        return dict(self._known), self._history == LOST

    @property
    def dirty(self) -> bool:
        return self._history != UNREADABLE and self._wanted() != self._durable

    @callback
    def load_later(self) -> None:
        """Read the store again later; back off while it keeps failing."""

        @callback
        def _retry(_now: Any) -> None:
            self._cancel_load = None
            self.hass.async_create_task(self.reload_records())

        self._cancel_load = async_call_later(self.hass, self._load_retry_in, _retry)
        self._load_retry_in = min(self._load_retry_in * 2, SAVE_RETRY_MAX)

    async def reload_records(self) -> None:
        if self._closed or self._history != UNREADABLE:
            return
        async with self._persistence.lock:
            try:
                loaded = await _load(self._persistence)
            except Unreadable:
                _LOGGER.warning("Still cannot read what is known about the rack boards")
                self.load_later()
                return
            records, history, durable, reason = _judge(loaded)
            self._persistence.read(records)
            self._known = _reconcile(records, self._known)
            self._history, self._durable, self._lost_reason = history, durable, reason
        _LOGGER.info("Read what is known about the rack boards again")
        self.refresh()

    @callback
    def accept_history(self) -> None:
        """The person accepts that lost records cannot be restored."""
        if self._history == UNREADABLE:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="boards_not_recovered_yet"
            )
        self._history = COMPLETE
        self.refresh()

    @callback
    def _save_soon(self) -> None:
        if self.dirty and not self._writing and self._cancel_retry is None:
            self._writing = True
            self.hass.async_create_task(self._background_write())

    async def _background_write(self) -> None:
        try:
            while self.dirty:
                if not await self.write():
                    self._retry_later()
                    return
        finally:
            self._writing = False

    @callback
    def _retry_later(self) -> None:
        if self._closed and self._persistence.owner is not self:
            return

        @callback
        def _retry(_now: Any) -> None:
            self._cancel_retry = None
            self._save_soon()

        self._cancel_retry = async_call_later(self.hass, self._retry_in, _retry)
        self._retry_in = min(self._retry_in * 2, SAVE_RETRY_MAX)

    async def write(self) -> bool:
        """Write what is known now; True only once both copies read it back."""
        persistence = self._persistence
        async with persistence.lock:
            if persistence.owner is not self:
                return False  # a newer directory owns the store now
            if self._history == UNREADABLE:
                return False  # records unread: a write would erase them
            snapshot = self._wanted()
            if snapshot == self._durable:
                return True
            generation = persistence.generation + 1
            payload = {
                "generation": generation,
                "lost": snapshot[1],
                "boards": {key: asdict(k) for key, k in snapshot[0].items()},
            }
            persistence.generation = generation  # never reused, even if it fails
            # From here the copies may disagree (one written, one not): only a
            # write that both read back makes anything durable again, even a
            # return to the state that was durable before (A -> B -> A).
            self._durable = None
            if not await persistence.store.save(payload):
                return False
            self._durable = snapshot
            persistence.read(snapshot[0])
            self._retry_in = SAVE_RETRY
            if self._closed and persistence.handed_over == snapshot[0]:
                # Only the state handed over itself: an older snapshot that
                # finishes late must not drop a newer handover.
                persistence.handed_over = None
            return True

    # --- numbering history (board_sequences) ------------------------------------

    def sequenced(self, key: str) -> bool | None:
        """Is this board's mark durable? None while the records are not whole.

        Only what a copy was read with or both copies were verified to hold
        counts: a mark still in memory (its write failed) permits nothing,
        and no number went out without a durable mark, so it is also the
        answer to "was this board ever numbered?"."""
        if not self.history_complete:
            return None
        return key in self._persistence.marked

    async def mark_sequenced(self, key: str) -> bool:
        """Record durably that ``key`` is being numbered; True once both copies
        hold it. Called before its first number."""
        if not self.history_complete:
            return False
        record = self._known.get(key)
        if record is None:
            return False
        if not record.sequenced:
            self._known[key] = replace(record, sequenced=True)
            self.refresh()
        return await self.write() and key in self._persistence.marked

    async def forget(self, key: str) -> bool:
        """Forget a missing board; raises if that cannot be made durable."""
        status = self.result.boards.get(key)
        if status is None or status.status != "missing":
            return False
        if not self.history_complete:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="boards_not_recovered",
                translation_placeholders={"board": key},
            )
        self._known.pop(key, None)
        self._fresh.pop(key, None)
        self.refresh()
        if not await self.write():
            self._retry_later()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="board_forget_not_saved",
                translation_placeholders={"board": key},
            )
        return True

    @callback
    def close(self) -> None:
        self._closed = True
        for cancel in (self._cancel_retry, self._cancel_load):
            if cancel is not None:
                cancel()
        self._cancel_retry = self._cancel_load = None
        if self.dirty or self._history != COMPLETE:
            # The next directory starts from this, whether or not the last
            # write below lands before it loads (a state that never read the
            # store is merged with it once it can be read).
            persistence = self._persistence
            persistence.handed_over = dict(self._known)
            persistence.handed_over_history = self._history
            persistence.handed_over_reason = self._lost_reason
            if self.dirty:
                self.hass.async_create_task(self.write())

    # --- issues --------------------------------------------------------------

    @callback
    def _apply_issues(self) -> None:
        wanted = dict(self.result.issues)
        if self._history == LOST:
            wanted[f"board_history_lost_{_HISTORY_ISSUE}"] = {
                "reason": self._lost_reason or "unknown"
            }
        for issue_id, placeholders in wanted.items():
            kind = _kind(issue_id)
            if kind is None:
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                learn_more_url=LEARN_MORE_URL,
                translation_key=kind,
                translation_placeholders={"board": issue_id[len(kind) + 1 :], **placeholders},
            )
        _delete_issues(self.hass, keep=set(wanted))


_HISTORY_ISSUE = "store"


async def _load(persistence: _Persistence) -> Loaded:
    loaded = await persistence.store.load(_parse)
    persistence.generation = max(persistence.generation, loaded.generation)
    return loaded


def _judge(
    loaded: Loaded,
) -> tuple[dict[str, Known], str, tuple[dict[str, Known], bool] | None, str]:
    """records, history, what is durable (None: write again), reason."""
    records: dict[str, Known] = loaded.value or {}
    history = LOST if loaded.lost else COMPLETE
    durable = None if loaded.restore else (dict(records), loaded.lost)
    if loaded.lost:
        _LOGGER.error(
            "What is known about the rack boards was lost (%s): every board that "
            "is absent may still exist, so no rack settles as legacy until the "
            "loss is accepted (cellar_tracker.accept_board_history)",
            loaded.reason,
        )
    return records, history, durable, loaded.reason


def _reconcile(stored: dict[str, Known], seen: dict[str, Known]) -> dict[str, Known]:
    """Stored records with what this run learned without them on top.

    A board seen this run keeps what it learned (name, capability, device)
    and its placement if one was vouched for; otherwise its stored placement.
    Stored boards not seen are kept: only forget_board removes a board.
    """
    out = dict(stored)
    for key, record in seen.items():
        old = out.get(key)
        if old is None or record.location is not None:
            out[key] = record
        else:
            out[key] = replace(
                old, name=record.name, capability=record.capability, device_id=record.device_id
            )
        if old is not None and old.sequenced:
            out[key] = replace(out[key], sequenced=True)  # never forgotten
    return out


@callback
def _delete_issues(hass: HomeAssistant, keep: set[str]) -> None:
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and _kind(issue_id) is not None and issue_id not in keep:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_setup_board_directory(
    hass: HomeAssistant, racks: Callable[[], list[Rack]]
) -> Callable[[], None]:
    """Load what is known, discover now, follow every change. Returns unload."""
    persistence: _Persistence | None = hass.data.get(_PERSISTENCE)
    if persistence is None:
        persistence = _Persistence(VerifiedStore(hass, STORAGE_VERSION, STORAGE_KEY, MIRROR_KEY))
        hass.data[_PERSISTENCE] = persistence
    async with persistence.lock:
        handed = persistence.handed_over
        handed_history, handed_reason = (
            persistence.handed_over_history,
            persistence.handed_over_reason,
        )
        persistence.handed_over, persistence.handed_over_history = None, UNREADABLE
        durable: tuple[dict[str, Known], bool] | None = None
        reason = ""
        try:
            loaded = await _load(persistence)
        except Unreadable as err:
            _LOGGER.warning("Could not read what is known about the rack boards (%s)", err)
            if handed is not None and handed_history != UNREADABLE:
                # The unloaded directory had read the store: it is authoritative.
                known, history, reason = handed, handed_history, handed_reason
            else:
                known, history = handed or {}, UNREADABLE
        else:
            records, history, durable, reason = _judge(loaded)
            persistence.read(records)
            if handed is not None and handed_history != UNREADABLE:
                known = handed
                if handed_history == LOST:
                    history, reason = LOST, handed_reason
            else:
                known = _reconcile(records, handed or {})
        tracker = BoardDirectory(hass, racks, persistence, known, history, durable, reason)
        persistence.owner = tracker
    if history == UNREADABLE:
        tracker.load_later()
    hass.data[_DATA] = tracker
    tracker.refresh()

    @callback
    def _registry_changed(_event: Event[Any]) -> None:
        tracker.refresh()

    @callback
    def _state_filter(data: Any) -> bool:
        return tracker.watched(data.get("entity_id", ""))

    @callback
    def _grace(_now: Any) -> None:
        tracker.grace_over()

    removers = [
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _registry_changed),
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _registry_changed),
        hass.bus.async_listen(EVENT_STATE_CHANGED, _registry_changed, event_filter=_state_filter),
        async_call_later(hass, UNPLACED_GRACE, _grace),
    ]

    @callback
    def _unload() -> None:
        for remove in removers:
            remove()
        tracker.close()
        if hass.data.get(_DATA) is tracker:
            del hass.data[_DATA]
        _delete_issues(hass, keep=set())

    return _unload


async def async_accept_board_history(hass: HomeAssistant) -> None:
    """Accept that lost board records cannot be restored (Repairs issue)."""
    tracker: BoardDirectory | None = hass.data.get(_DATA)
    if tracker is None:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_loaded")
    tracker.accept_history()


async def async_forget_board(hass: HomeAssistant, key: str) -> bool:
    """Forget a board that is gone on purpose; False unless it is missing.

    Raises HomeAssistantError when it cannot be saved: the board stays
    forgotten in memory and the write is retried, but a restart before that
    succeeds would bring it back.
    """
    tracker: BoardDirectory | None = hass.data.get(_DATA)
    return await tracker.forget(key) if tracker is not None else False


@callback
def async_board_report_fresh(hass: HomeAssistant, key: str, report: Report) -> None:
    """The boot-freshness tracker established ``report`` as board ``key``'s newest.

    The only way a board's trusted placement moves (phase 4 calls it).
    """
    tracker: BoardDirectory | None = hass.data.get(_DATA)
    if tracker is not None:
        tracker.vouch(key, report)
