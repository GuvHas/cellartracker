"""The integration's sessions on the rack boards (0.0.48).

A board takes sequenced commands only in its current session, which it makes
itself on ``open_v2`` and numbers itself, so commands of a stopped or earlier
Home Assistant run can never land (docs/board-protocol.md 5.2). This module
wraps the reference model's SessionTracker for Home Assistant:

* numbers live in memory, per session, from 1: nothing is stored, so there is
  no numbering file to lose, restore or roll back;
* a board that another controller keeps taking (three sessions it did not
  open within 10 minutes) is contested: Repairs raises
  ``board_session_contested_<board>``, opening backs off up to 15 minutes, and
  ``increases_allowed`` is False for every rack until it is held again for 10
  minutes. Two controllers cannot share one power budget (the
  single-controller assumption, 5.2).

board_link shares its SessionTracker with the power controller, which
drives it; ``follow`` names the boards whose issues this keeps. Nothing is
sent yet (stage 4B).
"""

from __future__ import annotations

import time
from collections.abc import Callable

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .board_protocol import SessionTracker
from .board_report import Report
from .const import DOMAIN

ISSUE_KIND = "board_session_contested"
LEARN_MORE_URL = "https://github.com/GuvHas/cellartracker/blob/main/docs/board-protocol.md"


class BoardSessions:
    """Sessions this run owns on each board, and the contention it has seen."""

    def __init__(
        self,
        hass: HomeAssistant,
        tracker: SessionTracker | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.hass = hass
        self._tracker = tracker or SessionTracker()
        self._clock = clock
        self._boards: set[str] = set()
        self._raised: set[str] = set()

    # --- what the integration asks

    def owned(self, board: str) -> tuple[int, int] | None:
        return self._tracker.owned(board)

    def take(self, board: str, channel: str) -> tuple[int, int, int]:
        """(boot, session, number); NotOwned while no session is owned."""
        return self._tracker.take(board, channel)

    def opens_due(self, board: str) -> list[tuple[int, int]]:
        return self._tracker.opens_due(board, self._clock())

    def contested(self, board: str) -> bool:
        return self._tracker.contested(board, self._clock())

    def increases_allowed(self) -> bool:
        """False while any board is contested: no rack is made brighter."""
        return not any(self.contested(board) for board in self._boards)

    # --- what the boards report

    def established(self, board: str, report: Report) -> None:
        """ReportTracker established ``report.boot``: open a session on it."""
        self._boards.add(board)
        self._tracker.established(board, report, self._clock())
        self.refresh()

    def observe(self, board: str, report: Report) -> str:
        """A report ReportTracker believed: owned, kept, lost, waiting or
        ignored (SessionTracker.observe)."""
        self._boards.add(board)
        result = self._tracker.observe(board, report, self._clock())
        self.refresh()
        return result

    def follow(self, boards: set[str]) -> None:
        """The boards whose contention counts, when the power controller
        drives the tracker itself (board_link): their issues follow."""
        self._boards = set(boards)
        self.refresh()

    def forget(self, board: str) -> None:
        self._tracker.forget(board)
        self._boards.discard(board)
        self.refresh()

    # --- Repairs

    def refresh(self) -> None:
        """Raise or delete each board's contested issue as it now stands."""
        for board in sorted(self._boards | self._raised):
            contested = board in self._boards and self.contested(board)
            if contested and board not in self._raised:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    f"{ISSUE_KIND}_{board}",
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    learn_more_url=LEARN_MORE_URL,
                    translation_key=ISSUE_KIND,
                    translation_placeholders={"board": board},
                )
                self._raised.add(board)
            elif not contested and board in self._raised:
                ir.async_delete_issue(self.hass, DOMAIN, f"{ISSUE_KIND}_{board}")
                self._raised.discard(board)

    def unload(self) -> None:
        for board in sorted(self._raised):
            ir.async_delete_issue(self.hass, DOMAIN, f"{ISSUE_KIND}_{board}")
        self._raised.clear()
