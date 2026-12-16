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

Listens to device and entity registry updates and to state changes of the
Display state entities only. Unload stops every listener and takes the issues
with it. Nothing here sends anything to a board, and the power controller
does not read it yet.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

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

#: Translation keys of the issues this module raises; an issue id is the kind,
#: "_", and the board's key or the rack's slug.
ISSUE_KINDS = (
    "board_missing",
    "board_reporting_disabled",
    "board_invalid_report",
    "board_unknown_location",
    "board_wrong_dimensions",
    "rack_rows_overlap",
    "rack_rows_missing",
)
_DISPLAY_STATE = "display_state"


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


class BoardDirectory:
    def __init__(
        self,
        hass: HomeAssistant,
        racks: Callable[[], list[Rack]],
        store: Store[dict[str, Any]],
        known: dict[str, Known],
    ) -> None:
        self.hass = hass
        self._racks = racks
        self._store = store
        self._saved = dict(known)
        self._known = dict(known)
        self.result = Directory()
        self._watched: set[str] = set()

    def _boards(self) -> list[Board]:
        manufacturer, model = PROJECT_NAME.split(".", 1)
        entities = er.async_get(self.hass)
        out = []
        for device in dr.async_get(self.hass).devices.values():
            if device.manufacturer != manufacturer or device.model != model:
                continue
            entity = next(
                (
                    e
                    for e in er.async_entries_for_device(
                        entities, device.id, include_disabled_entities=True
                    )
                    if e.domain == "sensor"
                    and e.platform == "esphome"
                    and str(e.unique_id).endswith(_DISPLAY_STATE)
                ),
                None,
            )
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
                )
            )
        return out

    @callback
    def refresh(self) -> None:
        boards = self._boards()
        self._watched = {b.entity_id for b in boards if b.entity_id}
        shapes = [RackShape(r.location, r.rows, r.cols) for r in self._racks()]
        before = self.result
        self.result = classify(boards, self._known, shapes)
        self._known = dict(self.result.known)
        self._apply_issues()
        if self._known != self._saved:
            self._saved = dict(self._known)
            self.hass.async_create_task(self._save(dict(self._known)))
        if (before.boards, before.racks) != (self.result.boards, self.result.racks):
            async_dispatcher_send(self.hass, SIGNAL_BOARDS)

    async def _save(self, known: dict[str, Known]) -> None:
        try:
            await self._store.async_save({key: asdict(k) for key, k in known.items()})
        except Exception:  # noqa: BLE001 - kept in memory; saved on the next change
            _LOGGER.warning("Could not save what is known about the rack boards")
            self._saved = {}

    def watched(self, entity_id: str) -> bool:
        return entity_id in self._watched

    def forget(self, key: str) -> bool:
        status = self.result.boards.get(key)
        if status is None or status.status != "missing":
            return False
        self._known.pop(key, None)
        self.refresh()
        return True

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
    store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    try:
        known = _known(await store.async_load())
    except Exception:  # noqa: BLE001 - a broken file must not stop discovery
        _LOGGER.warning("Could not read what is known about the rack boards")
        known = {}
    tracker = BoardDirectory(hass, racks, store, known)
    hass.data[_DATA] = tracker
    tracker.refresh()

    @callback
    def _registry_changed(_event: Event[Any]) -> None:
        tracker.refresh()

    @callback
    def _state_filter(data: Any) -> bool:
        return tracker.watched(data.get("entity_id", ""))

    removers = [
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _registry_changed),
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _registry_changed),
        hass.bus.async_listen(EVENT_STATE_CHANGED, _registry_changed, event_filter=_state_filter),
    ]

    @callback
    def _unload() -> None:
        for remove in removers:
            remove()
        if hass.data.get(_DATA) is tracker:
            del hass.data[_DATA]
        _delete_issues(hass, keep=set())

    return _unload


async def async_forget_board(hass: HomeAssistant, key: str) -> bool:
    """Forget a board that is gone on purpose; False unless it is missing."""
    tracker: BoardDirectory | None = hass.data.get(_DATA)
    return tracker.forget(key) if tracker is not None else False
