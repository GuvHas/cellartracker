"""How a sequenced command reaches a 0.0.48 board (stage 4B).

``action_call`` turns a board_protocol command into the ESPHome action a
board declares for it (docs/board-protocol.md 4) and its arguments, named as
the board YAMLs name them: ``paint_v2``, ``locate_v2``, ``levels_v2``,
``manual_v2``, ``probe_v2`` and ``open_v2``. The boot goes as 8 hex digits,
the session as a decimal string.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .board_protocol import (
    Command,
    Legacy,
    Levels,
    Locate,
    Manual,
    Open,
    Paint,
    Probe,
    SetLevels,
)

_LOGGER = logging.getLogger(__name__)

#: Seconds a call to a board may take before the dispatcher stops waiting
#: (its outcome is then unknown: the controller keeps it reserved, and
#: retries it as for a lost one), so a stalled call holds its board's queue
#: up no longer than this.
CALL_TIMEOUT = 10.0
#: Calls kept per board queue: past it the oldest are dropped (never sent,
#: so still reserved); commands already superseded go first.
MAX_QUEUED = 16
#: Calls remembered for diagnostics.
HISTORY = 64


def _boot(boot: int) -> str:
    return f"{boot:08x}"


def _levels(levels: Levels) -> dict[str, int]:
    r, g, b = levels.ambient
    return {
        "level": levels.level,
        "locate_level": levels.locate,
        "ambient_r": r,
        "ambient_g": g,
        "ambient_b": b,
    }


#: The older firmware's actions the controller sends (docs 8.3).
LEGACY_SENDS = ("replace_rack_levels", "light_bin", "set_levels", "set_manual_control")


def legacy_call(action: Legacy) -> dict[str, Any]:
    """One of the controller's actions for an older board, as the paint
    blueprint makes the call: ``esphome.<node>_<action>`` with ``data``."""
    if not isinstance(action, Legacy):
        raise TypeError(f"not a legacy action: {action!r}")
    if action.action not in LEGACY_SENDS:
        raise ValueError(f"the controller never sends {action.action}")
    data: dict[str, Any]
    if action.action == "replace_rack_levels":
        assert action.levels is not None
        data = {"grid": action.grid, **_levels(action.levels)}
    elif action.action == "set_levels":
        assert action.levels is not None
        data = _levels(action.levels)
    elif action.action == "light_bin":
        r, g, b = action.colour
        data = {"bin_id": action.bin, "r": r, "g": g, "b": b, "seconds": action.seconds}
    else:
        data = {"manual": action.manual}
    return {"action": action.action, "data": data}


def action_call(command: Command) -> tuple[str, dict[str, Any]]:
    """The board action for ``command`` and its arguments."""
    if isinstance(command, Paint):
        return "paint_v2", {
            "boot": _boot(command.boot),
            "session": str(command.session),
            "pseq": command.pseq,
            "lseq": command.lseq,
            "grid": command.grid,
            "replace": command.replace,
            **_levels(command.levels),
        }
    if isinstance(command, Locate):
        r, g, b = command.colour
        return "locate_v2", {
            "boot": _boot(command.boot),
            "session": str(command.session),
            "pseq": command.pseq,
            "lseq": command.lseq,
            "grid": command.grid,
            "bin_id": command.bin,
            "r": r,
            "g": g,
            "b": b,
            "seconds": command.seconds,
            **_levels(command.levels),
        }
    if isinstance(command, SetLevels):
        return "levels_v2", {
            "boot": _boot(command.boot),
            "session": str(command.session),
            "lseq": command.lseq,
            **_levels(command.levels),
        }
    if isinstance(command, Manual):
        return "manual_v2", {
            "boot": _boot(command.boot),
            "session": str(command.session),
            "pseq": command.pseq,
            "manual": command.manual,
        }
    if isinstance(command, Probe):
        return "probe_v2", {"boot": _boot(command.boot), "nonce": command.nonce}
    if isinstance(command, Open):
        return "open_v2", {"boot": _boot(command.boot), "nonce": command.nonce}
    raise TypeError(f"not a sequenced command: {command!r}")


# --- sending (docs/board-protocol.md 8.6) -------------------------------------

#: The ESPHome integration's config entry key for a board's node name.
CONF_DEVICE_NAME = "device_name"


def node_name(hass: HomeAssistant, device_id: str | None) -> str | None:
    """The ESPHome node name of a board's device, as its actions are named
    (``esphome.<node>_<action>``, dashes as underscores); None if the device
    or its ESPHome config entry is gone."""
    if device_id is None:
        return None
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None
    for entry_id in sorted(getattr(device, "config_entries", ()) or ()):
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != "esphome":
            continue
        name = entry.data.get(CONF_DEVICE_NAME)
        if isinstance(name, str) and name:
            return name.replace("-", "_")
    return None


class BoardDispatch:
    """Sends each board its commands, one call at a time, in order; each
    board has its own queue, so a slow board holds up no other.

    ``node`` finds a board's node name; ``current`` says, right before each
    call, whether a queued command is still worth sending (docs 8.6: the
    link open, the board reachable, its established boot and owned session,
    not superseded on every channel it carries): one that is not is dropped.
    A locate goes with the hold it has left then, and not at all once its
    hold has run out in the queue. A call that cannot be made is counted and
    logged; the controller keeps the command outstanding and reserved, and
    retries it as for a lost one.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        node: Callable[[str], str | None],
        current: Callable[[str, Command], bool],
        clock: Callable[[], float] = time.monotonic,
        called: Callable[[str, Command, float], None] | None = None,
        failed: Callable[[str, Command, float, str], None] | None = None,
    ) -> None:
        self.hass = hass
        self._node = node
        self._current = current
        self._clock = clock
        #: Told of each call made (docs 8.7: timing counts from it) and of
        #: each call that could not be made, failed or timed out, and of each
        #: command dropped from the queue (``dropped`` from a full queue,
        #: ``superseded`` or ``expired`` before its call), with the reason.
        self._called = called
        self._failed = failed
        self._queues: dict[str, list[tuple[Command, float]]] = {}
        self._draining: set[str] = set()
        self.closed = False
        #: (board, action) of the newest calls made, for diagnostics.
        self.calls: deque[tuple[str, str]] = deque(maxlen=HISTORY)
        self.made = 0
        self.dropped = 0
        self.failed = 0
        self.timed_out = 0

    @callback
    def send(self, key: str, command: Command) -> None:
        if self.closed:
            return
        queue = self._queues.setdefault(key, [])
        queue.append((command, self._clock()))
        if len(queue) > MAX_QUEUED:
            # Behind a slow board: what is already superseded goes first,
            # then the oldest. Nothing dropped was sent, so it stays reserved.
            kept = []
            for item in queue[:-1]:
                if self._current(key, item[0]):
                    kept.append(item)
                else:
                    self.dropped += 1
                    self._failure(key, item[0], "superseded")
            kept.append(queue[-1])
            while len(kept) > MAX_QUEUED:
                command, _ = kept.pop(0)
                self.dropped += 1
                self._failure(key, command, "dropped")
            self._queues[key] = kept
        if key not in self._draining:
            self._draining.add(key)
            self.hass.async_create_task(self._drain(key))

    @callback
    def close(self) -> None:
        self.closed = True
        self._queues.clear()

    async def _drain(self, key: str) -> None:
        try:
            while not self.closed and self._queues.get(key):
                command, queued = self._queues[key].pop(0)
                if isinstance(command, Locate) and command.seconds > 0:
                    left = command.seconds - (self._clock() - queued)
                    if left <= 0:
                        self.dropped += 1  # never start a hold that ran out
                        self._failure(key, command, "expired")
                        continue
                    command = replace(command, seconds=max(1, math.ceil(left)))
                if not self._current(key, command):
                    # Superseded, or the board, boot or session it was for
                    # is gone: counted for the board, never a delivery.
                    self.dropped += 1
                    self._failure(key, command, "superseded")
                    continue
                await self._call(key, command)
        finally:
            self._draining.discard(key)

    def _failure(self, key: str, command: Command, reason: str) -> None:
        if self._failed is not None:
            self._failed(key, command, self._clock(), reason)

    async def _call(self, key: str, command: Command) -> None:
        action, data = action_call(command)
        node = self._node(key)
        service = f"{node}_{action}" if node else None
        if service is None or not self.hass.services.has_service("esphome", service):
            self.failed += 1
            self._failure(key, command, "no_action")
            _LOGGER.warning(
                "Rack board %s has no ESPHome action %s: kept reserved, sent again later",
                key,
                action,
            )
            return
        self.calls.append((key, action))
        self.made += 1
        if self._called is not None:
            self._called(key, command, self._clock())
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                await self.hass.services.async_call("esphome", service, data, blocking=True)
        except TimeoutError:
            self.timed_out += 1
            self._failure(key, command, "timed_out")
            _LOGGER.warning(
                "Sending %s to rack board %s took over %s s: its outcome is unknown, "
                "kept reserved, sent again later",
                action,
                key,
                CALL_TIMEOUT,
            )
        except Exception as err:  # noqa: BLE001 - any failure is the same to us
            self.failed += 1
            self._failure(key, command, "call_failed")
            _LOGGER.warning(
                "Sending %s to rack board %s failed (%s): kept reserved, sent again later",
                action,
                key,
                err,
            )
