"""Sequence numbers that are never reused, across restarts and storage loss (0.0.48).

Phase 4, checkpoint 1. board_protocol.SequenceAllocator hands out numbers per
board boot and channel, only from a block that is durable. This module keeps
those blocks in their own VerifiedStore (two copies, read back, nothing
acknowledged while Home Assistant stops) and decides, when a board's boot is
established, whether numbering may start or resume. docs/board-protocol.md,
section 5.2.

A boot is **tainted** - no number is ever addressed to it again - when its
numbering history cannot be trusted:

* its own report shows numbers the store has no record of (c above 0 for a
  boot the store does not hold), or above the saved top of the boot it does
  hold (the store was rolled back);
* the store holds nothing for a board the board directory says was numbered
  before (the allocator files went missing), or the directory cannot say;
* the store was lost (corrupt or damaged): the first boot of every board
  established afterwards, whatever it reports.

Numbering resumes for that board only on a verified new boot, which refuses
every command addressed to another boot. No user action can establish a
bound instead. While the store cannot be read no number is given at all.

What this relies on (assumption A, 5.2): a command sent by a Home Assistant
process cannot be taken by a board after that process has stopped - its API
connection, and with it everything not yet delivered, is gone - so the c a
board reports after Home Assistant restarted bounds everything from before.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any, Protocol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .board_protocol import SequenceAllocator
from .board_store import Unreadable, VerifiedStore
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.sequences"
MIRROR_KEY = f"{DOMAIN}.sequences_mirror"
STORAGE_VERSION = 1
LEARN_MORE_URL = "https://github.com/GuvHas/cellartracker/blob/main/docs/board-protocol.md"
ISSUE_KIND = "board_numbering_lost"

#: What begin() answers.
NUMBERING, TAINTED, UNAVAILABLE = "numbering", "tainted", "unavailable"
#: Tainted boots kept per board (a board reboots rarely; ids are random).
TAINTED_KEPT = 16

_DATA = f"{DOMAIN}_sequences"


class BoardTainted(RuntimeError):
    """No number may be addressed to this board's boot: it needs a new boot."""


class NumberingHistory(Protocol):
    """The board directory's record of which boards were ever numbered."""

    def sequenced(self, key: str) -> bool | None:
        """True, False, or None when the directory cannot say."""

    def mark_sequenced(self, key: str) -> Awaitable[bool]:
        """Record it durably; True once it is."""


@dataclass
class _Saved:
    """The store's payload, parsed."""

    blocks: dict[str, dict[str, int]] = field(default_factory=dict)
    tainted: dict[str, list[int]] = field(default_factory=dict)
    recovered: set[str] = field(default_factory=set)


def _uint(value: Any, high: int = 2**32 - 1) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= high


def _parse(payload: dict[str, Any]) -> tuple[_Saved, bool]:
    saved = _Saved()
    whole = isinstance(payload.get("lost", False), bool)
    blocks = payload.get("boards", {})
    tainted = payload.get("tainted", {})
    recovered = payload.get("recovered", [])
    if not isinstance(blocks, dict) or not isinstance(tainted, dict):
        return saved, False
    for key, block in blocks.items():
        if (
            isinstance(key, str)
            and isinstance(block, dict)
            and set(block) == {"boot", "p", "l"}
            and _uint(block["boot"])
            and block["boot"] != 0
            and _uint(block["p"], 2**31 - 1)
            and _uint(block["l"], 2**31 - 1)
        ):
            saved.blocks[key] = dict(block)
        else:
            whole = False
    for key, boots in tainted.items():
        if isinstance(key, str) and isinstance(boots, list) and all(_uint(b) for b in boots):
            saved.tainted[key] = list(boots)
        else:
            whole = False
    if isinstance(recovered, list) and all(isinstance(k, str) for k in recovered):
        saved.recovered = set(recovered)
    else:
        whole = False
    return saved, whole


class SequenceKeeper:
    def __init__(
        self,
        hass: HomeAssistant,
        store: VerifiedStore,
        history: NumberingHistory,
    ) -> None:
        self.hass = hass
        self._store = store
        self._history = history
        self._generation = 0
        #: None until the store has been read.
        self._allocator: SequenceAllocator | None = None
        self._tainted: dict[str, list[int]] = {}
        self._recovered: set[str] = set()
        self._lost = False
        #: The boot each board is numbered on now (begin() said NUMBERING).
        self._numbering: dict[str, int] = {}
        #: Taints and recoveries not yet durable.
        self._dirty = False

    # --- loading ---------------------------------------------------------------

    async def reload(self) -> bool:
        """Read the store; False while it cannot be read (no numbers then)."""
        try:
            loaded = await self._store.load(_parse)
        except Unreadable as err:
            _LOGGER.warning("Cannot read the rack boards' numbering (%s); no commands", err)
            return False
        self._generation = max(self._generation, loaded.generation)
        saved: _Saved = loaded.value or _Saved()
        self._allocator = SequenceAllocator({} if loaded.lost else saved.blocks)
        self._tainted = {k: list(v) for k, v in saved.tainted.items()}
        self._recovered = set(saved.recovered)
        self._lost = loaded.lost
        if loaded.lost:
            _LOGGER.error(
                "The rack boards' numbering was lost (%s): each board needs a "
                "restart before it gets commands again",
                loaded.reason,
            )
        self._dirty = loaded.restore or loaded.lost
        if self._dirty:
            self.hass.async_create_task(self.save())  # record the loss at once
        return True

    # --- deciding --------------------------------------------------------------

    def _needs_new_boot(self, key: str, block: dict[str, int] | None) -> bool:
        """The history of this board is gone: its next boot must be a new one."""
        if self._lost and key not in self._recovered:
            return True
        return block is None and self._history.sequenced(key) is not False

    async def begin(self, key: str, boot: int, pseq: int, lseq: int) -> str:
        """A boot of board ``key`` was established (it answered this run's
        probe) with ``pseq``/``lseq`` its last accepted numbers. NUMBERING,
        TAINTED or UNAVAILABLE."""
        self._numbering.pop(key, None)
        allocator = self._allocator
        if allocator is None:
            return UNAVAILABLE
        tainted = self._tainted.setdefault(key, [])
        if boot in tainted:
            self._issue(key, True)
            return TAINTED
        block = allocator.saved_block(key)
        same_boot = block is not None and block["boot"] == boot
        if same_boot and block is not None:
            if pseq > block["p"] or lseq > block["l"]:
                return self._taint(key, boot, "rolled back: the board accepted more")
        elif pseq or lseq:
            return self._taint(key, boot, "numbered by a history that is gone")
        elif self._needs_new_boot(key, block):
            if not tainted:
                return self._taint(key, boot, "numbering history missing")
            # A boot established after one was tainted: a verified new boot.
            self._recovered.add(key)
            self._dirty = True
        if not self._history.sequenced(key) and not await self._history.mark_sequenced(key):
            return UNAVAILABLE
        allocator.start(key, boot, pseq, lseq)
        self._numbering[key] = boot
        self._issue(key, False)
        return NUMBERING

    def _taint(self, key: str, boot: int, why: str) -> str:
        _LOGGER.warning("Rack board %s: boot %08x gets no commands (%s)", key, boot, why)
        boots = self._tainted.setdefault(key, [])
        boots.append(boot)
        del boots[:-TAINTED_KEPT]
        self._dirty = True
        self._issue(key, True)
        self.hass.async_create_task(self.save())
        return TAINTED

    def _issue(self, key: str, raised: bool) -> None:
        issue_id = f"{ISSUE_KIND}_{key}"
        if raised:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                learn_more_url=LEARN_MORE_URL,
                translation_key=ISSUE_KIND,
                translation_placeholders={"board": key},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    # --- numbers ---------------------------------------------------------------

    def take(self, key: str, channel: str) -> int:
        """The next number; AllocationPending until its block is durable."""
        if self._allocator is None or key not in self._numbering:
            raise BoardTainted(key)
        return self._allocator_take(key, channel)

    def _allocator_take(self, key: str, channel: str) -> int:
        assert self._allocator is not None
        try:
            return self._allocator.take(key, channel)
        except Exception:
            if self._allocator.needs_save:
                self.hass.async_create_task(self.save())
            raise

    def possibly_outstanding(self, key: str, channel: str) -> tuple[int, int] | None:
        return (
            None if self._allocator is None else self._allocator.possibly_outstanding(key, channel)
        )

    # --- saving ----------------------------------------------------------------

    async def save(self) -> bool:
        """Write pending blocks and taints; True once both copies hold them."""
        allocator = self._allocator
        if allocator is None:
            return False
        snapshot = allocator.begin_save()
        if snapshot is None and not self._dirty:
            return not allocator.needs_save
        blocks = snapshot if snapshot is not None else allocator.snapshot()
        self._generation += 1
        payload = {
            "generation": self._generation,
            "lost": self._lost,
            "boards": blocks,
            "tainted": {k: list(v) for k, v in self._tainted.items() if v},
            "recovered": sorted(self._recovered),
        }
        dirty_before = self._dirty
        self._dirty = False
        ok = await self._store.save(payload)
        if snapshot is not None:
            if ok:
                allocator.saved(snapshot)
            else:
                allocator.save_failed()
        if not ok:
            self._dirty = self._dirty or dirty_before
        return ok


async def async_setup_sequences(hass: HomeAssistant, history: NumberingHistory) -> SequenceKeeper:
    """Read the numbering store and return its keeper."""
    keeper = SequenceKeeper(
        hass, VerifiedStore(hass, STORAGE_VERSION, STORAGE_KEY, MIRROR_KEY), history
    )
    await keeper.reload()
    return keeper
