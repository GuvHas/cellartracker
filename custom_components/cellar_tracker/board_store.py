"""Storage that knows whether a write landed (0.0.48).

Home Assistant's ``Store.async_save`` does not tell its caller that a write
failed: it catches ``WriteError`` and ``SerializationError``, logs them and
returns normally (helpers/storage.py, ``_async_handle_write_data``, 2026.8
and 2026.12 alike), and while Home Assistant stops it only queues the data
for a final write. A JSON file that cannot be decoded is moved aside, a
``storage_corruption_<key>_<time>`` Repairs issue is raised in the
``homeassistant`` domain, and the load returns None - exactly what an empty,
never-written store returns.

So nothing that must not be lost may be called saved because ``async_save``
returned. VerifiedStore writes a generation-numbered payload to two stores (a
primary and a mirror) and reads each back through a second Store instance (a
Store returns its own pending data before the file): a write is durable only
when both read back exactly what was written, and never while Home Assistant
is stopping, when async_save only queues the data for the final write.

On load it tells a first installation (no copy, no corruption reported)
from lost history (a corrupt copy and nothing usable) and from damaged
history (a copy that is not entirely valid), and picks the newest valid copy
when one survives. docs/board-protocol.md, section 8.4. (Sequence numbers
are not stored at all: boards enforce sessions, section 5.2.)
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

#: Home Assistant's own issue for a store it found corrupt and moved aside.
_CORRUPTION = "storage_corruption_{key}_"


class Unreadable(Exception):
    """A copy could not be read at all (an error escaped the load): retry."""


@dataclass(frozen=True)
class Loaded:
    """What the two copies hold, judged together."""

    #: The data parsed from the newest valid copy, or salvaged from damaged
    #: ones; None when there is no copy at all.
    value: Any
    #: The highest generation any copy carries (0 if none).
    generation: int
    #: The history is not known to be whole: a copy was corrupt with no valid
    #: copy left, a copy was damaged, or a previous run recorded the loss.
    lost: bool
    #: A copy is absent, behind, damaged or corrupt: write both again.
    restore: bool
    #: Why it is lost, for the Repairs text.
    reason: str = ""


#: parse(payload) -> (value, entirely_valid). Called only for a payload that
#: is a dict with an integer generation; may salvage part of a damaged one.
Parse = Callable[[dict[str, Any]], tuple[Any, bool]]


def _generation(raw: Any) -> int | None:
    if not isinstance(raw, dict):
        return None
    generation = raw.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        return None
    return generation


class VerifiedStore:
    """A primary and a mirror store, written and read back as one."""

    def __init__(self, hass: HomeAssistant, version: int, key: str, mirror_key: str) -> None:
        self.hass = hass
        self.keys = (key, mirror_key)
        self._stores: tuple[Store[dict[str, Any]], ...] = tuple(
            Store(hass, version, k) for k in self.keys
        )
        # Read-back goes through other instances: a Store returns its own
        # pending data (a write queued while Home Assistant stops) before the
        # file, so the writer cannot prove its own write.
        self._readers: tuple[Store[dict[str, Any]], ...] = tuple(
            Store(hass, version, k) for k in self.keys
        )

    def _corruption_reported(self) -> bool:
        issues = ir.async_get(self.hass).issues
        prefixes = tuple(_CORRUPTION.format(key=k) for k in self.keys)
        return any(
            domain == "homeassistant" and issue_id.startswith(prefixes)
            for domain, issue_id in issues
        )

    async def load(self, parse: Parse) -> Loaded:
        """Judge both copies. Raises Unreadable if either load raised."""
        raws = []
        for store in self._stores:
            try:
                raws.append(await store.async_load())
            except Exception as err:  # noqa: BLE001 - unknown, not empty: retry
                raise Unreadable(str(err)) from err
        judged: list[tuple[str, Any, int, Any]] = []  # (verdict, raw, generation, value)
        for raw in raws:
            generation = _generation(raw)
            if raw is None:
                judged.append(("absent", None, 0, None))
            elif generation is None:
                judged.append(("damaged", raw, 0, None))
            else:
                assert isinstance(raw, dict)
                value, whole = parse(raw)
                judged.append(("valid" if whole else "damaged", raw, generation, value))
        top = max(g for _, _, g, _ in judged)
        valid = [j for j in judged if j[0] == "valid"]
        damaged = [j for j in judged if j[0] == "damaged"]
        if valid:
            best = max(valid, key=lambda j: j[2])
            newer = [j for j in damaged if j[2] > best[2]]
            if newer:
                # A newer write that cannot be read whole may hold boards
                # the valid copy never saw: lost, salvaged as below.
                return Loaded(max(newer, key=lambda j: j[2])[3], top, True, True, "damaged")
            lost = best[1].get("lost") is True
            restore = any(j[1] != best[1] for j in judged)
            return Loaded(best[3], top, lost, restore, "earlier" if lost else "")
        if damaged:
            # What can be read of the newest damaged copy is kept, not trusted.
            salvage = max(damaged, key=lambda j: j[2])[3]
            return Loaded(salvage, top, True, True, "damaged")
        if self._corruption_reported():
            return Loaded(None, top, True, True, "corrupt")
        return Loaded(None, 0, False, False)  # a first installation

    def _stopping(self) -> bool:
        # While stopping, async_save only queues the data for the final write.
        return getattr(self.hass, "state", None) is CoreState.stopping

    async def save(self, payload: dict[str, Any]) -> bool:
        """Write both copies; True only if each reads back exactly as written.

        Never True while Home Assistant is stopping, including when the stop
        begins between the two copies: queued data is not durable data.
        """
        for store, reader in zip(self._stores, self._readers, strict=True):
            if self._stopping():
                _LOGGER.debug("Not saving %s while Home Assistant stops", store.key)
                return False
            try:
                await store.async_save(payload)
                if self._stopping() or await reader.async_load() != payload:
                    _LOGGER.warning("Saving %s did not take; will retry", store.key)
                    return False
            except Exception:  # noqa: BLE001 - not durable, retried
                _LOGGER.warning("Could not save %s; will retry", store.key)
                return False
        # A stop that began during the last read: the contract is "never while
        # stopping", whatever the reads showed.
        return not self._stopping()
