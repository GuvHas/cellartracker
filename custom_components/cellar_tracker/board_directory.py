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
from dataclasses import asdict
from typing import Any

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from .board_report import Report
from .board_topology import Board, Directory, Known, RackShape, classify, identity
from .const import DOMAIN, PROJECT_NAME
from .firmware import board_version
from .racks import Rack

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.boards"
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


def _known(stored: Any) -> dict[str, Known]:
    out: dict[str, Known] = {}
    if not isinstance(stored, dict):
        return out
    for key, value in stored.items():
        try:
            record = Known(**value)
        except TypeError:
            _LOGGER.warning("Ignoring an unusable stored record for rack board %s", key)
            continue
        if record.key == key and record.capability in ("reporting", "legacy"):
            out[key] = record
    return out


def _kind(issue_id: str) -> str | None:
    for kind in sorted(ISSUE_KINDS, key=len, reverse=True):
        if issue_id.startswith(f"{kind}_"):
            return kind
    return None


class _Persistence:
    """One per Home Assistant run: the store and the order of its writes."""

    def __init__(self, store: Store[dict[str, Any]]) -> None:
        self.store = store
        self.lock = asyncio.Lock()
        #: The directory allowed to write; an unloaded one never writes over
        #: a newer one.
        self.owner: BoardDirectory | None = None
        #: The newest state of a directory unloaded before it was durable.
        self.handed_over: dict[str, Known] | None = None


class BoardDirectory:
    def __init__(
        self,
        hass: HomeAssistant,
        racks: Callable[[], list[Rack]],
        persistence: _Persistence,
        known: dict[str, Known],
        durable: dict[str, Known],
    ) -> None:
        self.hass = hass
        self._racks = racks
        self._persistence = persistence
        self._known = dict(known)
        self._durable = dict(durable)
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
            boards, self._known, shapes, self._fresh, grace_over=self._grace_over
        )
        self._known = dict(self.result.known)
        self._fresh = {k: v for k, v in self._fresh.items() if k in self._known}
        self._apply_issues()
        self._save_soon()
        if (before.boards, before.racks, before.unplaced) != (
            self.result.boards,
            self.result.racks,
            self.result.unplaced,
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
    def dirty(self) -> bool:
        return self._known != self._durable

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
        """Write what is known now; True once it is durable."""
        persistence = self._persistence
        async with persistence.lock:
            if persistence.owner is not self:
                return False  # a newer directory owns the store now
            snapshot = dict(self._known)
            if snapshot == self._durable:
                return True
            try:
                await persistence.store.async_save({key: asdict(k) for key, k in snapshot.items()})
            except Exception:  # noqa: BLE001 - stays dirty, retried
                _LOGGER.warning("Could not save what is known about the rack boards")
                return False
            self._durable = snapshot
            self._retry_in = SAVE_RETRY
            if self._closed:
                persistence.handed_over = None
            return True

    async def forget(self, key: str) -> bool:
        """Forget a missing board; raises if that cannot be made durable."""
        status = self.result.boards.get(key)
        if status is None or status.status != "missing":
            return False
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
        if self._cancel_retry is not None:
            self._cancel_retry()
            self._cancel_retry = None
        if self.dirty:
            # The next directory starts from this, whether or not the last
            # write below lands before it loads.
            self._persistence.handed_over = dict(self._known)
            self.hass.async_create_task(self.write())

    # --- issues --------------------------------------------------------------

    @callback
    def _apply_issues(self) -> None:
        wanted = self.result.issues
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
        persistence = _Persistence(Store(hass, STORAGE_VERSION, STORAGE_KEY))
        hass.data[_PERSISTENCE] = persistence
    async with persistence.lock:
        durable: dict[str, Known] = {}
        try:
            durable = _known(await persistence.store.async_load())
        except Exception:  # noqa: BLE001 - a broken file must not stop discovery
            _LOGGER.warning("Could not read what is known about the rack boards")
        known = persistence.handed_over if persistence.handed_over is not None else durable
        persistence.handed_over = None
        tracker = BoardDirectory(hass, racks, persistence, known, durable)
        persistence.owner = tracker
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
