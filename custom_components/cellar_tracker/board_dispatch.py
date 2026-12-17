"""How a sequenced command reaches a 0.0.48 board (stage 4B).

``action_call`` turns a board_protocol command into the ESPHome action a
board declares for it (docs/board-protocol.md 4) and its arguments, named as
the board YAMLs name them: ``paint_v2``, ``locate_v2``, ``levels_v2``,
``manual_v2``, ``probe_v2`` and ``open_v2``. The boot goes as 8 hex digits,
the session as a decimal string.
"""

from __future__ import annotations

import logging
import math
import time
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
    ) -> None:
        self.hass = hass
        self._node = node
        self._current = current
        self._clock = clock
        self._queues: dict[str, list[tuple[Command, float]]] = {}
        self._draining: set[str] = set()
        self.closed = False
        #: (board, action) of every call made, for diagnostics and tests.
        self.calls: list[tuple[str, str]] = []
        self.dropped = 0
        self.failed = 0

    @callback
    def send(self, key: str, command: Command) -> None:
        if self.closed:
            return
        self._queues.setdefault(key, []).append((command, self._clock()))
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
                        continue
                    command = replace(command, seconds=max(1, math.ceil(left)))
                if not self._current(key, command):
                    self.dropped += 1
                    continue
                await self._call(key, command)
        finally:
            self._draining.discard(key)

    async def _call(self, key: str, command: Command) -> None:
        action, data = action_call(command)
        node = self._node(key)
        service = f"{node}_{action}" if node else None
        if service is None or not self.hass.services.has_service("esphome", service):
            self.failed += 1
            _LOGGER.warning(
                "Rack board %s has no ESPHome action %s: kept reserved, sent again later",
                key,
                action,
            )
            return
        self.calls.append((key, action))
        try:
            await self.hass.services.async_call("esphome", service, data, blocking=True)
        except Exception as err:  # noqa: BLE001 - any failure is the same to us
            self.failed += 1
            _LOGGER.warning(
                "Sending %s to rack board %s failed (%s): kept reserved, sent again later",
                action,
                key,
                err,
            )
