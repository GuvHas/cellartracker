"""The power controller's lifecycle in Home Assistant (0.0.48, stage 4A).

Connects board_power.BoardPower to what Home Assistant knows about the rack
boards, and sends nothing:

* **Discovery.** Boards come from the board directory (board_directory),
  which follows the device and entity registries; every change it signals
  (``SIGNAL_BOARDS``) reconfigures the controller. ESPHome connecting after
  this integration is one more such change. A board whose spec is unchanged
  keeps its boot, session and reservation; one that moved starts unknown;
  one forgotten is dropped (BoardPower.reconfigure).
* **Specs** follow one accounting rule (``board_specs``, docs 8.5): a
  reporting board with a trusted placement is a BoardSpec of its rows with
  its trusted strand limit and feed column (from a fresh report's h field;
  unknown: full white with standing current, either end); a legacy rack is
  one legacy spec at full white; rack rows no spec covers and each unplaced
  board are reserved outside the boards (``external_a``) at full white,
  never from an unverified report. Nothing is inferred from a Location or
  device name.
* **Trust.** A placed board is costed from its reports only while its
  status is ``reporting``; invalid, ambiguous, incompatible or unverified
  puts it at its maximum at once and forgets its boot and session
  (BoardPower.trusted). Offline boards keep their range; a disabled or
  missing board's cached state is never read.
* **Reports and availability.** Each Display state change goes to the
  controller: the boot-freshness tracker, then the sessions; a lost session
  puts the board at its maximum at once. A report the tracker establishes
  as the board's newest is handed to the directory, the only way a
  placement becomes trusted. A board that is unavailable, disabled or
  missing is offline: it keeps everything reserved.
* **Lifecycle.** One link per config entry; unload removes every listener
  and the timer, deletes its Repairs issues, and leaves every callback of
  the old link inert, so a reload never runs two.

Command dispatch is disconnected until stage 4B: the probes and opens that
fall due go to ``send``, which only tests connect, so in Home Assistant no
boot is established and no session opened yet.
"""

from __future__ import annotations

import hashlib
import logging
import math
import random
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from .board_directory import SIGNAL_BOARDS, async_board_report_fresh, directory_tracker
from .board_dispatch import BoardDispatch, legacy_call, node_name
from .board_power import BoardPower, BoardSpec, Want
from .board_protocol import Command, Legacy, Open, Probe
from .board_report import Report, ReportError, parse_report
from .board_sessions import BoardSessions
from .board_topology import LEGACY, REPORTING, Directory
from .const import (
    DOMAIN,
    EVENT_RACK_SEND,
    EVENT_RACK_SENT,
    SIGNAL_BOARD_HEALTH,
    SIGNAL_BOARD_LINK,
)
from .firmware import version_key
from .paint_blueprint import LEARN_MORE_URL, PaintBlueprintCheck
from .power import IDLE_MA_PER_LED, MA_PER_FULL_CHANNEL, row_leds
from .rack_installed import SIGNAL_RACK_INSTALLED, absent
from .rack_lights import SIGNAL_RACK_LIGHTS
from .racks import Rack, location_key

_LOGGER = logging.getLogger(__name__)

_DATA = f"{DOMAIN}_board_link"
#: Seconds between looks at what is due: probes, opens, contention clearing.
TICK = 1.0
#: Board statuses (board_topology) that leave a board unreachable: offline,
#: everything it may hold stays reserved.
OFFLINE = frozenset({"unavailable", "disabled", "missing"})
#: Statuses under which a placed board's trusted limits still hold: what it
#: reports matches them, or it is unreachable (it keeps what it had).
TRUSTED = frozenset({"reporting"}) | OFFLINE
#: Statuses whose reports are followed (boot freshness, sessions, probes).
FOLLOWED = frozenset({"reporting", "unverified"})
_QUIET = (None, "", "unavailable", "unknown")

Send = Callable[[str, Command], None]

#: A send to a rack of older boards still unconfirmed this long after it
#: went: the paint automation for that rack is missing, off or failing.
UNCONFIRMED_ISSUE_AFTER = 60.0
#: An action from outside the controller on one of its boards is shown in
#: Repairs until this long has passed without another.
OUTSIDE_QUIET = 600.0
#: How often the imported paint blueprints are checked again (ticks).
BLUEPRINT_CHECK_TICKS = 3600
ISSUE_UNCONFIRMED = "rack_sends_unconfirmed"
ISSUE_OUTSIDE = "board_outside_actions"
#: 0.0.48 boards failing to confirm for a minute, counted from the original
#: failure (docs 8.7 section 3).
ISSUE_BOARD_UNCONFIRMED = "board_unconfirmed"

#: Who sends to a rack (BoardLink.driver).
DRIVER_BOARDS = "boards"
DRIVER_EVENTS = "events"
#: A rack marked as having no boards installed: nothing sends to it.
DRIVER_NOT_INSTALLED = "not_installed"


def full_white_row_ma(cols: int) -> float:
    """A row of ``cols`` bins at full white, standing current included: the
    most a strand can draw whatever its firmware's limit."""
    leds = row_leds(Rack("", 1, cols))
    return leds * (3 * MA_PER_FULL_CHANNEL + IDLE_MA_PER_LED)


@dataclass
class Accounting:
    """board_specs with its parts (docs 8.7): what each board held outside
    the controller and each rack's uncovered rows are reserved at (A)."""

    specs: list[BoardSpec]
    external_a: float
    #: Board key -> A, for boards reserved outside the controller.
    held: dict[str, float] = field(default_factory=dict)
    #: location_key -> (uncovered row indexes, A).
    uncovered: dict[str, tuple[list[int], float]] = field(default_factory=dict)
    #: Racks marked as having no boards installed, with no reporting board
    #: placed on them (location_key): nothing reserved, nothing sent.
    not_installed: frozenset[str] = frozenset()


def _rows_text(rows: list[int]) -> str:
    """Row indexes as letters: [0..6] -> "A-G", gaps as commas."""
    runs: list[list[int]] = []
    for row in rows:
        if runs and row == runs[-1][-1] + 1:
            runs[-1].append(row)
        else:
            runs.append([row])

    def letter(i: int) -> str:
        return chr(ord("A") + i)

    return ",".join(
        letter(r[0]) if len(r) == 1 else f"{letter(r[0])}-{letter(r[-1])}" for r in runs
    )


def board_specs(result: Directory, racks: list[Rack]) -> tuple[list[BoardSpec], float]:
    """The controller's boards and what is reserved outside them (A)."""
    found = board_accounting(result, racks)
    return found.specs, found.external_a


#: The strand limit every release from 0.0.40 ships in its example YAML
#: (``strand_max_current_ma``), by LEDs per row: rack 1's 74, rack 2's 40.
SHIPPED_STRAND_MA = {74: 1300, 40: 750}
#: The first release whose firmware caps each strand (ESPHome's
#: power-estimation limit on every row light).
STRAND_LIMIT_SINCE = (0, 0, 40)


def older_strand_ma(result: Directory, rack: Rack) -> float:
    """The most a strand of a legacy rack may draw.

    Older firmware reports no limit, but every release from 0.0.40 caps each
    strand at its example YAML's limit. Which rack an older board drives is
    not known, so the cap holds only while every older board the directory
    knows is present on such a release; otherwise full white.
    """
    full = full_white_row_ma(rack.cols)
    shipped = SHIPPED_STRAND_MA.get(row_leds(rack))
    older = [key for key, record in result.known.items() if record.capability == LEGACY]
    if shipped is None or not older:
        return full
    for key in older:
        status = result.boards.get(key)
        firmware = status.firmware if status is not None else None
        have = version_key(firmware) if firmware else None
        if have is None or have[:3] < STRAND_LIMIT_SINCE:
            return full
    return min(full, float(shipped))


def board_accounting(
    result: Directory, racks: list[Rack], absent: frozenset[str] = frozenset()
) -> Accounting:
    """The controller's boards, and what is reserved outside them, by part.

    One rule (docs/board-protocol.md 8.5): a reporting board with a trusted
    placement on a current rack is a spec of its rows, its strand limit and
    feed column as trusted (unknown: full white, either end); a legacy rack
    is one legacy spec; every other rack row no spec covers is reserved at
    full white; and every unplaced reporting board is reserved on its own at
    the largest board maximum any rack it could be on allows - full white on
    every row of the largest rack, never anything a report claims.

    A rack in ``absent`` (its Boards installed switch off) has neither a
    legacy spec nor uncovered rows - unless a reporting board places itself
    on it: that board is there, so the rack counts as installed (0.0.49).
    """
    by_key = {location_key(rack.location): rack for rack in racks}
    specs: list[BoardSpec] = []
    covered: dict[str, set[int]] = {}
    unsure = set(result.unplaced)
    for key, status in sorted(result.boards.items()):
        rack = by_key.get(status.location or "")
        if status.capability != REPORTING or rack is None or not status.rows:
            continue
        if status.status not in TRUSTED or status.suspect:
            # What it shows, or showed since it was last vouched for,
            # disagrees with what is trusted (a reflash with other limits,
            # rows or feed end; a report that cannot be read): its trusted
            # limits may be obsolete, so it is reserved as an unplaced board
            # until a fresh report settles it - offline or not.
            unsure.add(key)
            continue
        rows = sorted(status.rows)
        known = status.strand_ma is not None
        strand = (
            full_white_row_ma(rack.cols) if status.strand_ma is None else float(status.strand_ma)
        )
        specs.append(
            BoardSpec(
                key,
                rack,
                rows[0],
                len(rows),
                strand,
                din_column=status.din_column,
                strand_known=known,
            )
        )
        covered.setdefault(location_key(rack.location), set()).update(rows)
    external_ma = 0.0
    held: dict[str, float] = {}
    uncovered_parts: dict[str, tuple[list[int], float]] = {}
    not_installed = frozenset(loc for loc in absent if loc in by_key and not covered.get(loc))
    for loc, rack in sorted(by_key.items()):
        if loc in not_installed:
            continue
        rack_status = result.racks.get(loc)
        if rack_status is not None and rack_status.mode == "legacy":
            # Older firmware reports neither its limit nor its feed end.
            specs.append(
                BoardSpec(
                    f"rack:{loc}",
                    rack,
                    0,
                    rack.rows,
                    older_strand_ma(result, rack),
                    legacy=True,
                    strand_known=False,
                )
            )
            continue
        uncovered = set(range(rack.rows)) - covered.get(loc, set())
        ma = len(uncovered) * full_white_row_ma(rack.cols)
        external_ma += ma
        uncovered_parts[loc] = (sorted(uncovered), ma / 1000)
    largest = max((r.rows * full_white_row_ma(r.cols) for r in racks), default=0.0)
    for key in sorted(unsure):
        record = result.known.get(key)
        if record is not None and record.rack_rows and record.cols:
            # Trusted history (a rack since renamed or resized) only ever adds.
            mine = record.rack_rows * full_white_row_ma(record.cols)
        else:
            mine = 0.0
        external_ma += max(largest, mine)
        held[key] = max(largest, mine) / 1000
    return Accounting(specs, external_ma / 1000, held, uncovered_parts, not_installed)


class BoardLink:
    """One config entry's power controller, fed by Home Assistant."""

    def __init__(
        self,
        hass: HomeAssistant,
        racks: Callable[[], list[Rack]],
        budget_a: Callable[[], float],
        send: Send | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.hass = hass
        self._racks = racks
        self._budget_a = budget_a
        #: Without an injected sender, commands go to the boards' ESPHome
        #: actions (board_dispatch, docs 8.6).
        self.dispatch: BoardDispatch | None = None
        if send is None:
            self.dispatch = BoardDispatch(
                hass,
                self._node,
                self._current,
                clock,
                called=lambda key, command, at: self.ctrl.called(key, command, at),
                failed=lambda key, command, at, why: self.ctrl.call_failed(key, command, at, why),
            )
            send = self.dispatch.send
        else:
            # An injected sender makes its call at once.
            inject = send

            def send(key: str, command: Command) -> None:
                self.ctrl.called(key, command, self._clock())
                inject(key, command)

        self._send = send
        self._clock = clock
        # Each run numbers its sends from its own place, so the paint
        # blueprint's answer for a run before a reload matches nothing.
        self.ctrl = BoardPower([], budget_a(), first_op=random.SystemRandom().randrange(1, 2**30))
        #: Told of each send to an older rack before its event is fired
        #: (location, number, actions): rack_power shows it on the grid sensor.
        self.legacy_sink: Callable[[str, int, list[Legacy]], None] | None = None
        self.sessions = BoardSessions(hass, tracker=self.ctrl.sessions, clock=clock)
        #: Display state entity -> board key, as the directory last saw them.
        self._entities: dict[str, str] = {}
        #: Reporting boards that can be reached now (placed or not).
        self._reachable: set[str] = set()
        #: The report text last fed per board, so a resync costs nothing.
        self._fed: dict[str, str] = {}
        #: Each board's status as the directory last classified it.
        self._status: dict[str, str] = {}
        #: Each older board (device id) -> its enabled entities; None when its
        #: device is gone or disabled (docs 8.6: older availability).
        self._older: dict[str, list[str] | None] = {}
        self._older_entities: set[str] = set()
        self._removers: list[Callable[[], None]] = []
        self._cancel_tick: Callable[[], None] | None = None
        self.closed = False
        config = getattr(hass, "config", None)
        root = Path(config.path("blueprints", "automation")) if config is not None else None
        #: Older paint blueprints still in use (Repairs, docs 8.6).
        self.blueprints = PaintBlueprintCheck(hass, root) if root is not None else None
        self._ticks = 0
        self._raised: dict[str, str] = {}
        #: The estimate the rack current sensor last showed (docs 8.6).
        self._estimated: tuple[Any, ...] | None = None
        self._snapshot: dict[str, Any] | None = None
        self._accounting = Accounting([], 0.0)
        #: The controller's clock as wall time, fixed once so a timestamp
        #: never moves while nothing happens (docs 8.7).
        self._epoch = time.time() - clock()

    # --- lifecycle

    @callback
    def start(self) -> None:
        self._removers = [
            async_dispatcher_connect(self.hass, SIGNAL_BOARDS, self.sync),
            async_dispatcher_connect(self.hass, SIGNAL_RACK_INSTALLED, self.sync),
            self.hass.bus.async_listen(
                EVENT_STATE_CHANGED, self._state_changed, event_filter=self._watching
            ),
            # An older board disabled, or its entities changed, may leave the
            # directory's classification as it was.
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._registry_changed),
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed),
            self.hass.bus.async_listen(EVENT_RACK_SENT, self._legacy_sent),
            self.hass.bus.async_listen("automation_reloaded", self._automations_reloaded),
        ]
        self.sync()
        self._check_blueprints()
        self._schedule_tick()

    @callback
    def close(self) -> None:
        self.closed = True
        for remove in self._removers:
            remove()
        self._removers = []
        if self._cancel_tick is not None:
            self._cancel_tick()
            self._cancel_tick = None
        if self.dispatch is not None:
            self.dispatch.close()  # queued calls are dropped
        self.sessions.unload()
        if self.blueprints is not None:
            self.blueprints.unload()
        for issue in list(self._raised):
            ir.async_delete_issue(self.hass, DOMAIN, issue)
        self._raised.clear()

    # --- discovery

    @callback
    def sync(self) -> None:
        """Reconfigure from the directory as it stands."""
        if self.closed:
            return
        tracker = directory_tracker(self.hass)
        if tracker is None:
            return
        result = tracker.result
        self._accounting = board_accounting(result, self._racks(), absent(self.hass))
        specs, external_a = self._accounting.specs, self._accounting.external_a
        self.ctrl.reconfigure(specs, budget_a=self._budget_a(), external_a=external_a)
        self._entities = dict(tracker.entities)
        self._status = {key: status.status for key, status in result.boards.items()}
        self._older = self._older_boards(result)
        self._older_entities = {e for found in self._older.values() for e in found or ()}
        now = self._clock()
        for spec in specs:
            if spec.legacy:
                self.ctrl.online(spec.key, self._older_up(), now)
                continue
            status = self._status.get(spec.key)
            offline = status is None or status in OFFLINE
            self.ctrl.online(spec.key, not offline, now)
            # Offline keeps what it had (it may hold any of it); anything but
            # a report matching the trusted placement and limits is unknown.
            self.ctrl.trusted(spec.key, offline or status == "reporting")
        reporting = {
            key
            for key, status in result.boards.items()
            if status.capability == REPORTING and key in self._entities.values()
        }
        self._reachable = {key for key in reporting if self._status[key] in FOLLOWED}
        self._fed = {key: text for key, text in self._fed.items() if key in self._reachable}
        self.sessions.follow(reporting)
        for entity_id, key in list(self._entities.items()):
            held = self.hass.states.get(entity_id)
            self._feed(key, held.state if held is not None else None)
        # Ownership, topology or the external reservation may have changed:
        # the racks are worked out again and the grid sensors say who sends.
        async_dispatcher_send(self.hass, SIGNAL_BOARD_LINK)
        self._health_changed()

    # --- older firmware: availability

    def _older_boards(self, result: Directory) -> dict[str, list[str] | None]:
        """Every board of older firmware the directory knows (present or not),
        with its device's enabled entities; None if the device is gone or
        disabled."""
        devices = dr.async_get(self.hass)
        entities = er.async_get(self.hass)
        out: dict[str, list[str] | None] = {}
        for key, record in sorted(result.known.items()):
            if record.capability != LEGACY:
                continue
            device = devices.async_get(record.device_id) if record.device_id else None
            if key not in result.boards or device is None or device.disabled_by is not None:
                out[key] = None
                continue
            # Only the board's own ESPHome entities say whether it is
            # connected: another integration's entity on the device does not.
            out[key] = sorted(
                e.entity_id
                for e in er.async_entries_for_device(entities, device.id)
                if e.platform == "esphome"
            )
        return out

    def _older_up(self) -> bool:
        """Legacy racks are reachable only while every older board is known,
        present, enabled and connected: which rack an older board drives is
        not known (it reports nothing), so one that cannot be reached may be
        any legacy rack's."""
        if not self._older:
            return False
        for found in self._older.values():
            if not found:
                return False
            if not any(self._connected(entity_id) for entity_id in found):
                return False
        return True

    def _connected(self, entity_id: str) -> bool:
        """Positive evidence the board is connected now: a live state of one
        of its ESPHome entities. Unavailable, unknown and a state restored
        at start-up (before ESPHome has the board) are none."""
        held = self.hass.states.get(entity_id)
        if held is None or held.state in ("unavailable", "unknown", ""):
            return False
        attributes = getattr(held, "attributes", None) or {}
        return not attributes.get("restored", False)

    @callback
    def _older_changed(self) -> None:
        up, now = self._older_up(), self._clock()
        for key in self.ctrl.board_keys():
            if self.ctrl.spec(key).legacy:
                self.ctrl.online(key, up, now)

    @callback
    def _registry_changed(self, _event: Event[Any]) -> None:
        if self.closed:
            return
        tracker = directory_tracker(self.hass)
        if tracker is None:
            return
        self._older = self._older_boards(tracker.result)
        self._older_entities = {e for found in self._older.values() for e in found or ()}
        self._older_changed()

    # --- reports

    @callback
    def _watching(self, data: Any) -> bool:
        entity_id = data.get("entity_id")
        return not self.closed and (
            entity_id in self._entities or entity_id in self._older_entities
        )

    @callback
    def _state_changed(self, event: Event[Any]) -> None:
        if self.closed:
            return
        entity_id = event.data.get("entity_id", "")
        if entity_id in self._older_entities:
            self._older_changed()
        key = self._entities.get(entity_id)
        if key is None:
            return
        held = self.hass.states.get(entity_id)
        self._feed(key, held.state if held is not None else None)

    @callback
    def _feed(self, key: str, text: str | None) -> None:
        if self.closed:
            return
        status = self._status.get(key)
        if status in ("disabled", "missing", "ambiguous"):
            return  # not followed: a cached state never makes it reachable
        placed = key in self.ctrl.board_keys()
        if text in _QUIET:
            self._fed.pop(key, None)
            self._reachable.discard(key)
            if placed:
                self.ctrl.online(key, False, self._clock())
            return
        assert text is not None
        if self._fed.get(key) == text:
            return
        self._fed[key] = text
        try:
            report = parse_report(text)
        except ReportError:
            # In this very state change: nothing it showed before counts.
            self._reachable.discard(key)
            if placed:
                self.ctrl.trusted(key, False)
            return  # the directory raises board_invalid_report
        now = self._clock()
        if status in FOLLOWED:
            self._reachable.add(key)
        if placed:
            self.ctrl.online(key, True, now)
        self.ctrl.report(key, report, now)
        self.sessions.refresh()
        if self.ctrl.reports.current(key) == report:
            # Established as the board's newest: the directory may trust its
            # placement (this may reconfigure the controller at once).
            async_board_report_fresh(self.hass, key, report)
        self._notify()

    # --- the timer

    def _schedule_tick(self) -> None:
        if not self.closed:
            self._cancel_tick = async_call_later(self.hass, TICK, self._tick)

    @callback
    def _tick(self, _now: Any) -> None:
        self._cancel_tick = None
        if self.closed:
            return
        now = self._clock()
        self.send_due(now)
        # Ten quiet minutes clear contention (and its Repairs issue), report
        # or not.
        self.ctrl.contested(now)
        self.sessions.refresh()
        self.refresh_issues(now)
        self._ticks += 1
        if self._ticks % BLUEPRINT_CHECK_TICKS == 0:
            self._check_blueprints()
        self._schedule_tick()

    # --- Repairs (docs 8.6)

    @callback
    def _automations_reloaded(self, _event: Event) -> None:
        self._check_blueprints()

    def _check_blueprints(self) -> None:
        if self.closed or self.blueprints is None:
            return
        driven = any(self.driver(rack.location) is not None for rack in self._racks())
        self.hass.async_create_task(self.blueprints.async_check(driven))

    def refresh_issues(self, now: float | None = None) -> None:
        """Sends to older racks long unconfirmed; actions from outside the
        controller on the boards it drives."""
        if self.closed:
            return
        now = self._clock() if now is None else now
        waiting: list[str] = []
        outside: list[str] = []
        failing: list[str] = []
        for key in self.ctrl.board_keys():
            spec = self.ctrl.spec(key)
            since = self.ctrl.awaiting(key)
            if spec.legacy and since is not None and now - since >= UNCONFIRMED_ISSUE_AFTER:
                waiting.append(spec.rack.location)
            if not spec.legacy:
                # Only a genuine delivery or communication failure has a
                # failing_since; a power or contention wait never does.
                failed = self.ctrl.health(key, now)["failing_since"]
                if failed is not None and now - failed >= UNCONFIRMED_ISSUE_AFTER:
                    failing.append(self._board_name(key))
            seen = self.ctrl.outside_at(key)
            if not spec.legacy and seen is not None and now - seen < OUTSIDE_QUIET:
                outside.append(self._board_name(key))
        self._issue(ISSUE_UNCONFIRMED, "racks", sorted(set(waiting)))
        self._issue(ISSUE_OUTSIDE, "boards", sorted(outside))
        self._issue(ISSUE_BOARD_UNCONFIRMED, "boards", sorted(failing))

    def _board_name(self, key: str) -> str:
        tracker = directory_tracker(self.hass)
        record = tracker.result.known.get(key) if tracker is not None else None
        device_id = record.device_id if record is not None else None
        device = dr.async_get(self.hass).async_get(device_id) if device_id else None
        return getattr(device, "name", None) or key

    def _issue(self, issue: str, placeholder: str, names: list[str]) -> None:
        text = ", ".join(names)
        if not names:
            if issue in self._raised:
                ir.async_delete_issue(self.hass, DOMAIN, issue)
                del self._raised[issue]
            return
        if self._raised.get(issue) == text:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            learn_more_url=LEARN_MORE_URL,
            translation_key=issue,
            translation_placeholders={placeholder: text},
        )
        self._raised[issue] = text

    # --- who drives a rack (docs 8.6)

    def driver(self, location: str) -> str | None:
        """``boards``: the rack is the 0.0.48 boards' (the controller calls
        them; nothing else sends to the rack - an older board sharing it is
        left alone, its rows reserved at full white). ``events``: a legacy
        rack, sent the controller's legacy actions as the events the paint
        blueprint answers. None: no rack board is known at all and the board
        history is complete - only then do the racks stay as in 0.0.47. With
        the history unreadable or lost, no board known proves nothing (ESPHome
        may not have registered them yet): the controller keeps the racks,
        reserved conservatively (Gustav, 2026-12-17 19:39Z P1-3)."""
        tracker = directory_tracker(self.hass)
        if self.closed or tracker is None:
            return None
        if not tracker.result.known and tracker.history_complete:
            return None
        if location_key(location) in self._accounting.not_installed:
            return DRIVER_NOT_INSTALLED
        rack = tracker.result.racks.get(location_key(location))
        if rack is None:
            return None
        return DRIVER_EVENTS if rack.mode == "legacy" else DRIVER_BOARDS

    def estimate(self) -> tuple[float, list[str], float]:
        """What the controller reserves now (A: standing current, every
        board's highest illumination, and everything held for boards and
        rows it cannot see); the racks with a board whose delivery is not
        confirmed (older firmware never is); and the part held for boards
        and rows it cannot see (A)."""
        uncertain = sorted(
            {
                self.ctrl.spec(key).rack.location
                for key in self.ctrl.board_keys()
                if self.ctrl.delivery(key) != "confirmed"
            }
        )
        if self.ctrl.external_a > 0:
            uncertain = sorted({*uncertain, *(r.location for r in self._racks())})
        return self.ctrl.reserved_a(), uncertain, self.ctrl.external_a

    def _notify(self) -> None:
        """Tell the rack current sensor when the estimate moved: a
        confirmation releasing power, a board going offline or unknown."""
        reserved, uncertain, unseen = self.estimate()
        shown = (round(reserved, 2), tuple(uncertain), round(unseen, 2))
        if shown != self._estimated:
            self._estimated = shown
            async_dispatcher_send(self.hass, SIGNAL_RACK_LIGHTS)
        self._health_changed()

    def _health_changed(self) -> None:
        """Tell the delivery sensors, Repairs and the lighting API when the
        inventory moved. It holds timestamps, never elapsed time, so healthy
        idle boards change nothing (docs 8.7)."""
        found = self.inventory()
        if found != self._snapshot:
            self._snapshot = found
            async_dispatcher_send(self.hass, SIGNAL_BOARD_HEALTH)

    def report(self, key: str) -> Report | None:
        """A board's newest established report, if any."""
        return self.ctrl.reports.current(key)

    def snapshot(self) -> dict[str, Any]:
        """The inventory as last published (see ``inventory``)."""
        if self._snapshot is None:
            self._snapshot = self.inventory()
        return self._snapshot

    # --- diagnostics (docs 8.7)

    def stamp(self, t: float | None) -> str | None:
        """A controller time as an ISO timestamp (whole seconds, UTC)."""
        if t is None or t in (math.inf, -math.inf):
            return None
        return datetime.fromtimestamp(round(self._epoch + t), UTC).isoformat()

    def board_health(self, key: str) -> dict[str, Any]:
        """One spec's health with timestamps for times."""
        found = self.ctrl.health(key, self._clock())
        for name, value in list(found.items()):
            if name.endswith(("_at", "_since")):
                found[name] = self.stamp(value)
        return found

    def inventory(self) -> dict[str, Any]:
        """Every board the directory knows, enriched by the controller, and
        each rack's uncovered rows: the parts of the estimate (docs 8.7)."""
        tracker = directory_tracker(self.hass)
        racks = {location_key(r.location): r for r in self._racks()}
        placed = set(self.ctrl.board_keys())
        boards: list[dict[str, Any]] = []
        result = tracker.result if tracker is not None else Directory()
        for key, status in sorted(result.boards.items()):
            rack = racks.get(status.location or "")
            older = status.capability == LEGACY
            entry: dict[str, Any] = {
                "key": key,
                "name": status.name,
                "firmware": "older" if older else "reporting",
                "older": older,
                "status": status.status,
                "suspect": status.suspect,
                "rack": None if older or rack is None else rack.location,
                "rows": _rows_text(sorted(status.rows)) if not older else "",
                "first_row": min(status.rows) if status.rows and not older else None,
                "held_outside": key in self._accounting.held,
            }
            if key in placed:
                entry.update(self.board_health(key))
            elif older:
                entry.update(delivery=None, pending_reason=None, reserved_a=0.0)
            else:
                offline = status.status in OFFLINE
                entry.update(
                    delivery="offline" if offline else "unknown",
                    pending_reason=None if offline else "topology_incomplete",
                    reserved_a=self._accounting.held.get(key, 0.0),
                )
            boards.append(entry)
        rack_list: list[dict[str, Any]] = []
        for loc, rack in sorted(racks.items()):
            rows, amps = self._accounting.uncovered.get(loc, ([], 0.0))
            starts = [r for i, r in enumerate(rows) if i == 0 or rows[i - 1] != r - 1]
            legacy_key = f"rack:{loc}"
            older_health = self.board_health(legacy_key) if legacy_key in placed else None
            rack_list.append(
                {
                    "location": rack.location,
                    "driver": self.driver(rack.location),
                    "uncovered_rows": _rows_text(rows),
                    "uncovered_starts": starts,
                    "uncovered_a": amps,
                    "older": older_health,
                    "older_reserved_a": None
                    if older_health is None
                    else older_health["reserved_a"],
                }
            )
        reserved, uncertain, unseen = self.estimate()
        return {
            "boards": boards,
            "racks": rack_list,
            "reserved_a": reserved,
            "external_a": unseen,
            "uncertain_racks": uncertain,
            "budget_a": self._budget_a(),
        }

    def want(self, location: str, want: Want) -> None:
        """What rack_power asks the rack to show now (its picture, locator,
        effective levels and Manual control); the controller admits and
        sends it."""
        if not self.closed:
            self.ctrl.want(location, want)

    def reserved_for(self, locations: Iterable[str]) -> float:
        """What the controller reserves (A) for the boards of these racks:
        standing current and their highest illumination."""
        wanted = {location_key(location) for location in locations}
        total = 0.0
        for key in self.ctrl.board_keys():
            spec = self.ctrl.spec(key)
            if location_key(spec.rack.location) in wanted:
                total += spec.standing_ma / 1000 + self.ctrl.range(key).high
        return total

    @property
    def clock(self) -> Callable[[], float]:
        return self._clock

    # --- sending

    @callback
    def send_due(self, now: float | None = None) -> None:
        """Send what is due: probes and opens for reachable boards without a
        spec (unplaced), and everything the controller decides."""
        if self.closed:
            return
        now = self._clock() if now is None else now
        placed = set(self.ctrl.board_keys())
        due = self.ctrl.handshakes(sorted(self._reachable - placed), now)
        due += self.ctrl.step(now)
        legacy: dict[tuple[str, int], list[Legacy]] = {}
        for key, command in due:
            if isinstance(command, Legacy):
                legacy.setdefault((key, command.op), []).append(command)
                continue
            self._send(key, command)
        for (key, op), actions in legacy.items():
            self._send_legacy(key, op, actions)
        self._notify()

    def _send_legacy(self, key: str, op: int, actions: list[Legacy]) -> None:
        """An older rack's actions, as one send to the paint blueprint."""
        location = self.ctrl.spec(key).rack.location
        if self.legacy_sink is not None:
            self.legacy_sink(location, op, actions)
        self.hass.bus.async_fire(
            EVENT_RACK_SEND,
            {"location": location, "op": op, "actions": [legacy_call(a) for a in actions]},
        )

    @callback
    def _legacy_sent(self, event: Event) -> None:
        """The paint blueprint made every call of a send: its two seconds
        start now. Anything malformed, or for a rack this run does not send
        to, settles nothing (an event anyone can fire)."""
        if self.closed:
            return
        location, op = event.data.get("location"), event.data.get("op")
        if not isinstance(location, str) or type(op) is not int or op <= 0:
            return
        for key in self.ctrl.board_keys():
            spec = self.ctrl.spec(key)
            if spec.legacy and location_key(spec.rack.location) == location_key(location):
                self.ctrl.dispatched(key, op, self._clock())
        self.send_due()

    def _node(self, key: str) -> str | None:
        tracker = directory_tracker(self.hass)
        record = tracker.result.known.get(key) if tracker is not None else None
        return node_name(self.hass, record.device_id if record is not None else None)

    def _current(self, key: str, command: Command) -> bool:
        """A queued command is still worth sending, checked right before its
        call: the link is open, the board reachable, and - for a sequenced
        command - it targets the board's owned session on its established
        boot and is the newest on at least one channel it carries (the
        board would ignore it otherwise, docs 4.2). A probe or an open must
        still be the current question to its boot (same boot and nonce): the
        board opens a new session for every open it accepts, so a duplicate
        queued behind the one that succeeded would take the session away."""
        if self.closed or key not in self._reachable:
            return False
        if isinstance(command, Probe):
            return self.ctrl.reports.probe_pending(key, command.boot, command.nonce)
        if isinstance(command, Open):
            return self.ctrl.sessions.open_pending(key, command.boot, command.nonce)
        session = getattr(command, "session", None)
        if self.ctrl.sessions.owned(key) != (command.boot, session):  # type: ignore[union-attr]
            return False
        if key not in self.ctrl.board_keys():
            return False
        newest_p, newest_l = self.ctrl.newest(key)
        pseq, lseq = getattr(command, "pseq", None), getattr(command, "lseq", None)
        return (pseq is not None and pseq >= newest_p) or (lseq is not None and lseq >= newest_l)


#: What the dashboard shows of a board (docs 8.7 section 5), besides its
#: chip label and name.
CHIP_FIELDS = (
    "firmware",
    "rows",
    "status",
    "suspect",
    "held_outside",
    "delivery",
    "pending_reason",
    "reserved_a",
    "behind",
    "queued",
    "unanswered",
    "failing_since",
    "last_report_at",
    "last_confirmed_at",
    "last_failure_at",
    "last_failure_reason",
    "last_confirmation_ms",
    "slowest_confirmation_ms",
    "slow_confirmations",
    "sent",
    "retried",
    "failed",
    "timed_out",
    "dropped",
    "awaiting_since",
    "next_resend_at",
    "manual_delivery",
)


def _chip(entry: dict[str, Any], label: str, name: str, key: str) -> dict[str, Any]:
    chip: dict[str, Any] = {name_: entry.get(name_) for name_ in CHIP_FIELDS}
    # A stable, opaque id for the page to tell chips apart (the key is a
    # MAC): the same board keeps it across reads, two boards never share it.
    chip.update(id=hashlib.sha256(key.encode()).hexdigest()[:12], label=label, name=name)
    return chip


def rack_boards(hass: HomeAssistant) -> dict[str, Any]:
    """Each rack's boards as dashboard chips, from the link's published
    inventory (reading it sends nothing); see ``board_chips``."""
    link = board_link(hass)
    if link is None:
        return {"racks": {}, "unplaced": []}
    return board_chips(link.snapshot())


def board_chips(inventory: dict[str, Any]) -> dict[str, Any]:
    """A board covering the whole rack, or a rack of older boards, is
    labelled with the rack's name; boards sharing a rack by number and a
    letter for the first row they cover, in row order (1A, 1B). Rows no
    board covers keep their place in that order, so a board's letter
    survives another going suspect, offline or forgotten; a position is
    counted once, however many boards or uncovered runs start there
    (review of 09d111f, P2-3). Boards that overlap, sharing a letter, are
    told apart by their names. Boards on no rack are listed apart."""
    on_rack: dict[str, list[dict[str, Any]]] = {}
    unplaced: list[dict[str, Any]] = []
    for board in inventory["boards"]:
        if board["older"]:
            continue
        if board["rack"] is None:
            unplaced.append(_chip(board, board["name"], board["name"], board["key"]))
        else:
            on_rack.setdefault(board["rack"], []).append(board)
    racks: dict[str, Any] = {}
    for rack in inventory["racks"]:
        location = rack["location"]
        boards = sorted(
            on_rack.get(location, []), key=lambda b: (b["first_row"] or 0, b["name"] or "")
        )
        chips: list[dict[str, Any]] = []
        if rack["older"] is not None:
            older = {**rack["older"], "firmware": "older", "rows": "", "status": None}
            chips.append(_chip(older, location, location, f"rack:{location_key(location)}"))
        elif len(boards) == 1 and not rack["uncovered_starts"]:
            chips.append(_chip(boards[0], location, boards[0]["name"], boards[0]["key"]))
        else:
            starts = sorted({*(b["first_row"] or 0 for b in boards), *rack["uncovered_starts"]})
            digits = "".join(c for c in location if c.isdigit()) or location
            letters = [
                f"{digits}{chr(ord('A') + starts.index(b['first_row'] or 0))}" for b in boards
            ]
            named = [
                f"{label} · {board['name']}" if letters.count(label) > 1 else label
                for board, label in zip(boards, letters, strict=True)
            ]
            seen: dict[str, int] = {}
            for board, label in zip(boards, named, strict=True):
                if named.count(label) > 1:
                    # Even the names collide (a replacement flashed with the
                    # same node name): numbered in order.
                    seen[label] = seen.get(label, 0) + 1
                    label = f"{label} ({seen[label]})"
                chips.append(_chip(board, label, board["name"], board["key"]))
        racks[location] = {
            "boards": chips,
            "uncovered_rows": rack["uncovered_rows"],
            "uncovered_a": rack["uncovered_a"],
            "not_installed": rack.get("driver") == DRIVER_NOT_INSTALLED,
        }
    return {"racks": racks, "unplaced": unplaced}


def board_link(hass: HomeAssistant) -> BoardLink | None:
    """The running link, or None while not set up."""
    link: BoardLink | None = hass.data.get(_DATA)
    return link


@callback
def async_setup_board_link(
    hass: HomeAssistant,
    racks: Callable[[], list[Rack]],
    budget_a: Callable[[], float],
    send: Send | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[], None]:
    """Start the link (after the board directory); returns its unload."""
    old: BoardLink | None = hass.data.get(_DATA)
    if old is not None:
        old.close()  # never two
    link = BoardLink(hass, racks, budget_a, send, clock)
    hass.data[_DATA] = link
    link.start()

    @callback
    def _unload() -> None:
        link.close()
        if hass.data.get(_DATA) is link:
            del hass.data[_DATA]

    return _unload
