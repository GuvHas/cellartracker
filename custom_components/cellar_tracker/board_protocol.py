"""The sequenced board protocol (0.0.48): reference model and integration rules.

docs/board-protocol.md is the specification; this module is its executable
form, pure Python with no Home Assistant imports:

* ``BoardModel`` is what a board running 0.0.48 firmware does with each
  command - the boards' C++ must agree with it on every scenario in
  tests/board_protocol_vectors.txt (``run_scenarios``).
* ``SequenceAllocator``, ``ReportTracker``, ``confirm``,
  ``reachable_pictures`` and ``reachable_levels`` are the integration's half:
  numbering commands safely across restarts, ignoring stale reports, deciding
  when a report confirms what was sent, and what a board might be showing
  while commands are outstanding.

Two channels: pseq for anything that changes what a board holds or whether it
is under Manual control, lseq for its levels. A board applies a channel's part
of a command only if its number is above the last that channel accepted, so
a command can never undo a newer one, in whatever order they arrive.
"""

from __future__ import annotations

import copy
import secrets
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from .board_report import (
    BOOT_PICTURE,
    MAX_SEQ,
    PROTOCOL,
    Report,
    fingerprint,
    format_report,
    locate_colour,
)

#: Highest report counter (and legacy/refused counts), uint32 on the boards.
MAX_COUNT = 2**32 - 1
#: Longest locator hold in seconds: the boards' hold_locator clamps to it.
MAX_HOLD = 3600
#: The states a grid may hold, as the boards' state_ok.
GRID_STATES = frozenset(".NARUPWnarupw")


class Verdict(Enum):
    """What a board did with a command."""

    APPLIED = "applied"  # at least one channel's part was newer and taken
    IDEMPOTENT = "idempotent"  # every channel's number equal: nothing changes
    IGNORED = "ignored"  # nothing newer (some part older): nothing changes
    REFUSED = "refused"  # wrong boot, bad number or bad content: nothing changes


class BoardMustReboot(RuntimeError):
    """The report counter would wrap; the board restarts into a new boot."""


class SequenceExhausted(RuntimeError):
    """A board boot has used every sequence number; it must restart."""


class AllocationPending(RuntimeError):
    """The next number lies above the saved block: save, then take again."""


@dataclass(frozen=True)
class Levels:
    level: int
    locate: int
    ambient: tuple[int, int, int]

    def valid(self) -> bool:
        return (
            1 <= self.level <= 100
            and 1 <= self.locate <= 100
            and all(0 <= c <= 255 for c in self.ambient)
            and any(self.ambient)
        )

    def text(self) -> str:
        r, g, b = self.ambient
        return f"{self.level}.{self.locate}.{r}.{g}.{b}"


@dataclass(frozen=True)
class Locator:
    bin: str
    colour: tuple[int, int, int]
    #: The session and pseq of the locate_v2 that lit it; 0, 0 for a locator
    #: lit by the legacy light_bin. Numbers restart in every session, so the
    #: session is part of the locator's identity (5.5).
    session: int
    pseq: int

    def key(self) -> tuple[str, tuple[int, int, int], int, int]:
        return (self.bin, self.colour, self.session, self.pseq)


# --- Commands -------------------------------------------------------------


@dataclass(frozen=True)
class Paint:
    """paint_v2: a picture with its levels. replace ends a locator and Manual."""

    boot: int
    pseq: int
    lseq: int
    grid: str
    replace: bool
    levels: Levels
    session: int = field(kw_only=True)


@dataclass(frozen=True)
class Locate:
    """locate_v2: the picture under the locator, the bin, its hold, the levels.

    ``seconds`` is the hold still to run (0: no end). It is not content: a
    retry carries what is left, and a board that already took this pseq
    ignores the whole command, so the hold is never restarted.
    """

    boot: int
    pseq: int
    lseq: int
    grid: str
    bin: str
    colour: tuple[int, int, int]
    seconds: int
    levels: Levels
    session: int = field(kw_only=True)


@dataclass(frozen=True)
class SetLevels:
    """levels_v2."""

    boot: int
    lseq: int
    levels: Levels
    session: int = field(kw_only=True)


@dataclass(frozen=True)
class Manual:
    """manual_v2."""

    boot: int
    pseq: int
    manual: bool
    session: int = field(kw_only=True)


@dataclass(frozen=True)
class Open:
    """open_v2: a new session on this boot (5.5). The board raises its session
    counter by one - every open, the same nonce again included - records
    ``nonce`` as the session's, and starts both channels again at 0. Nothing
    it holds or draws changes."""

    boot: int
    nonce: int


@dataclass(frozen=True)
class Probe:
    """probe_v2: a fresh challenge for one boot. The board echoes ``nonce`` in
    its report's q field and changes nothing else - no picture, levels,
    locator, Manual control or sequence number."""

    boot: int
    nonce: int


@dataclass(frozen=True)
class Legacy:
    """One of the unsequenced actions every board keeps for older blueprints
    and your own automations: light_rack, replace_rack, light_rack_levels,
    replace_rack_levels, light_row, light_bin, clear_all, set_manual_control,
    set_levels."""

    action: str
    grid: str = ""
    levels: Levels | None = None
    bin: str = ""
    colour: tuple[int, int, int] = (0, 0, 0)
    seconds: int = 0
    manual: bool = False
    row: str = ""
    states: str = ""


Command = Paint | Locate | SetLevels | Manual | Probe | Open | Legacy
Sequenced = Paint | Locate | SetLevels | Manual

LEGACY_ACTIONS = frozenset(
    {
        "light_rack",
        "replace_rack",
        "light_rack_levels",
        "replace_rack_levels",
        "light_row",
        "light_bin",
        "clear_all",
        "set_manual_control",
        "set_levels",
    }
)


def parse_bin(text: str) -> tuple[int, int] | None:
    """(row, column index) of a bin id, or None: the boards' parse_bin_id.

    Spaces or tabs, then one letter (either case), then ASCII digits with
    spaces, tabs, '-' or '_' anywhere among them: "A2", "a-2", "A 02" and
    " c_0_5" all parse. The number is 1-999. Anything else is refused,
    never raised.
    """
    i = 0
    while i < len(text) and text[i] in " \t":
        i += 1
    if i >= len(text):
        return None
    letter = text[i]
    if "a" <= letter <= "z":
        letter = chr(ord(letter) - 32)
    if not "A" <= letter <= "Z":
        return None
    number, any_digit = 0, False
    for ch in text[i + 1 :]:
        if "0" <= ch <= "9":
            if number > 99:
                return None
            number = number * 10 + ord(ch) - ord("0")
            any_digit = True
        elif ch not in " \t-_":
            return None
    if not any_digit or number < 1:
        return None
    return (ord(letter) - ord("A"), number - 1)


def _seq_ok(seq: int) -> bool:
    return 1 <= seq <= MAX_SEQ


# --- The board --------------------------------------------------------------


@dataclass
class BoardModel:
    """What one board running 0.0.48 firmware holds and reports.

    The rack's whole grid (every board on a rack holds the same picture and
    draws its own rows), a locator, levels, Manual control, the last accepted
    number per channel, and the counters its report carries. ``reports`` is
    every Display state line it has published this boot, oldest first.
    """

    location: str
    first_row: int
    row_count: int
    rack_rows: int
    cols: int
    boot: int
    ambient: tuple[int, int, int]
    locate_default: tuple[int, int, int]
    grid: str = BOOT_PICTURE
    locator: Locator | None = None
    hold_left: float | None = None
    locate_started: float = 0.0
    levels: Levels = field(init=False)
    manual: bool = False
    pseq: int = 0
    lseq: int = 0
    counter: int = 0
    legacy: int = 0
    refused: int = 0
    probe: int = 0
    session: int = 0
    session_nonce: int = 0
    now: float = 0.0
    reports: list[str] = field(default_factory=list)
    _booted: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        self.levels = Levels(100, 100, self.ambient)
        self._publish(first=True)

    # -- what the board holds

    @property
    def cells(self) -> int:
        return self.rack_rows * self.cols

    @property
    def drawing(self) -> bool:
        """Whether the strands show the picture (not under Manual control)."""
        return not self.manual

    def locator_key(self) -> tuple[str, tuple[int, int, int], int, int] | None:
        return self.locator.key() if self.locator else None

    def held_picture(self) -> tuple[str, Any]:
        return (self.grid, self.locator_key())

    def state_key(self) -> tuple[tuple[str, Any], Levels, bool]:
        return (self.held_picture(), self.levels, self.manual)

    def copy(self) -> BoardModel:
        return copy.deepcopy(self)

    def report(self) -> Report:
        return Report(
            location=self.location,
            first_row=self.first_row,
            row_count=self.row_count,
            rack_rows=self.rack_rows,
            cols=self.cols,
            boot=self.boot,
            counter=self.counter,
            pseq=self.pseq,
            lseq=self.lseq,
            picture=fingerprint(self.grid, self.locator_key()),
            level=self.levels.level,
            locate=self.levels.locate,
            ambient=self.levels.ambient,
            manual=self.manual,
            legacy=self.legacy,
            refused=self.refused,
            probe=self.probe,
            session=self.session,
            session_nonce=self.session_nonce,
        )

    def _publish(self, first: bool = False) -> None:
        if not first:
            if self.counter >= MAX_COUNT:
                raise BoardMustReboot(self.location)
            self.counter += 1
        self.reports.append(format_report(self.report()))

    # -- validation

    def _grid_ok(self, grid: str) -> bool:
        return len(grid) == self.cells and all(ch in GRID_STATES for ch in grid)

    def _bin(self, bin_id: str) -> str | None:
        """The canonical id of a bin on this rack (C5, N13), or None."""
        parsed = parse_bin(bin_id)
        if parsed is None or parsed[0] >= self.rack_rows or parsed[1] >= self.cols:
            return None
        return f"{chr(ord('A') + parsed[0])}{parsed[1] + 1}"

    def _content_ok(self, command: Command) -> bool:
        if isinstance(command, Paint):
            return (
                _seq_ok(command.pseq)
                and _seq_ok(command.lseq)
                and self._grid_ok(command.grid)
                and command.levels.valid()
            )
        if isinstance(command, Locate):
            return (
                _seq_ok(command.pseq)
                and _seq_ok(command.lseq)
                and self._grid_ok(command.grid)
                and self._bin(command.bin) is not None
                and command.seconds >= 0
                and command.levels.valid()
            )
        if isinstance(command, SetLevels):
            return _seq_ok(command.lseq) and command.levels.valid()
        if isinstance(command, Manual):
            return _seq_ok(command.pseq)
        if isinstance(command, (Probe, Open)):
            return _seq_ok(command.nonce)
        return False

    # -- commands

    def accept(self, command: Command) -> Verdict:
        if isinstance(command, Legacy):
            return self._legacy(command)
        other_session = not isinstance(command, (Probe, Open)) and (
            self.session == 0 or command.session != self.session
        )
        if command.boot != self.boot or other_session or not self._content_ok(command):
            self.refused = min(self.refused + 1, MAX_COUNT)
            self._publish()
            return Verdict.REFUSED
        if isinstance(command, Open):
            if self.session >= MAX_COUNT:
                raise BoardMustReboot(self.location)  # never wraps (5.5)
            self.session += 1
            self.session_nonce = command.nonce
            self.pseq = self.lseq = 0
            self._publish()
            return Verdict.APPLIED
        if isinstance(command, Probe):
            verdict = Verdict.IDEMPOTENT if command.nonce == self.probe else Verdict.APPLIED
            self.probe = command.nonce
            self._publish()
            return verdict
        picture = getattr(command, "pseq", None)
        levels = getattr(command, "lseq", None)
        newer_p = picture is not None and picture > self.pseq
        newer_l = levels is not None and levels > self.lseq
        if newer_l:
            self.levels = command.levels  # type: ignore[union-attr]
            self.lseq = levels  # type: ignore[assignment]
        if newer_p:
            self._picture(command)
            self.pseq = picture  # type: ignore[assignment]
        if newer_p or newer_l:
            verdict = Verdict.APPLIED
        elif (picture is None or picture == self.pseq) and (levels is None or levels == self.lseq):
            verdict = Verdict.IDEMPOTENT
        else:
            verdict = Verdict.IGNORED
        self._publish()
        return verdict

    def _picture(self, command: Command) -> None:
        if isinstance(command, Paint):
            self.grid = command.grid.upper()
            if command.replace:
                self._end_locator()
                self.manual = False
        elif isinstance(command, Locate):
            self.grid = command.grid.upper()
            self._start_locator(
                command.bin, command.colour, command.seconds, command.session, command.pseq
            )
        elif isinstance(command, Manual):
            self.manual = command.manual

    def _start_locator(
        self, bin_id: str, colour: tuple[int, int, int], seconds: int, session: int, pseq: int
    ) -> None:
        canonical = self._bin(bin_id)
        assert canonical is not None
        colour = locate_colour(colour, self.locate_default)
        self.locator = Locator(canonical, colour, session, pseq)
        self.hold_left = float(min(seconds, MAX_HOLD)) if seconds > 0 else None
        self.locate_started = self.now
        self.manual = False

    def _end_locator(self) -> None:
        self.locator = None
        self.hold_left = None

    def _legacy(self, command: Legacy) -> Verdict:
        if not self._legacy_apply(command):
            return Verdict.REFUSED
        self.legacy = min(self.legacy + 1, MAX_COUNT)
        self._publish()
        return Verdict.APPLIED

    def _legacy_apply(self, c: Legacy) -> bool:
        action = c.action
        if action not in LEGACY_ACTIONS:
            return False
        needs_levels = action in ("light_rack_levels", "replace_rack_levels", "set_levels")
        if needs_levels and (c.levels is None or not c.levels.valid()):
            return False
        if action in ("light_rack", "replace_rack", "light_rack_levels", "replace_rack_levels"):
            if not self._grid_ok(c.grid):
                return False
            self.grid = c.grid.upper()
            if action.startswith("replace"):
                self._end_locator()
                self.manual = False
            if c.levels is not None:
                self.levels = c.levels
            return True
        if action == "set_levels":
            assert c.levels is not None
            self.levels = c.levels
            return True
        if action == "light_row":
            return self._light_row(c.row, c.states)
        if action == "light_bin":
            if self._bin(c.bin) is None:
                return False
            self._start_locator(c.bin, c.colour, max(0, c.seconds), 0, 0)
            return True
        if action == "clear_all":
            self.grid = "." * self.cells
            self._end_locator()
            self.manual = False
            return True
        self.manual = c.manual  # set_manual_control
        return True

    def _light_row(self, row: str, states: str) -> bool:
        text = row.strip().upper()
        if len(text) != 1 or not "A" <= text <= "Z":
            return False
        r = ord(text) - ord("A")
        if r >= self.rack_rows or len(states) > self.cols:
            return False
        if not all(ch in GRID_STATES for ch in states):
            return False
        grid = list("." * self.cells if self.grid == BOOT_PICTURE else self.grid)
        line = states.upper().ljust(self.cols, ".")
        grid[r * self.cols : (r + 1) * self.cols] = list(line)
        self.grid = "".join(grid)
        return True

    # -- time and reboots

    def tick(self, seconds: float) -> None:
        """Let time pass; a locator whose hold runs out clears its bin."""
        self.now += seconds
        if self.hold_left is None:
            return
        self.hold_left -= seconds
        if self.hold_left <= 0:
            self._end_locator()
            self._publish()

    def reboot(self, boot: int) -> None:
        """A new boot session: dark, automatic, defaults, every number at 0."""
        fresh = BoardModel(
            location=self.location,
            first_row=self.first_row,
            row_count=self.row_count,
            rack_rows=self.rack_rows,
            cols=self.cols,
            boot=boot,
            ambient=self.ambient,
            locate_default=self.locate_default,
        )
        self.__dict__.update(fresh.__dict__)


# --- What a board might be showing ---------------------------------------

PictureKey = tuple[str, Any]


def reachable_pictures(
    held: PictureKey,
    outstanding: list[Command],
    locate_default: tuple[int, int, int],
) -> set[PictureKey]:
    """Every picture a board holding ``held`` can show while any of the
    outstanding commands arrive, in any order: each grid under each locator
    (or none). A superset of what is reachable, which is what reserving
    power needs."""
    grids = {held[0]}
    locators: set[Any] = {held[1], None}
    for command in outstanding:
        if isinstance(command, (Paint, Locate)):
            grids.add(command.grid.upper())
        if isinstance(command, Locate):
            parsed = parse_bin(command.bin)
            if parsed is None:
                continue  # refused by the board: shows nothing new
            canonical = f"{chr(ord('A') + parsed[0])}{parsed[1] + 1}"
            colour = locate_colour(command.colour, locate_default)
            locators.add((canonical, colour, command.session, command.pseq))
    return {(grid, locator) for grid in grids for locator in locators}


def reachable_levels(held: Levels, outstanding: list[Command]) -> set[Levels]:
    """The observed levels and every outstanding command's."""
    out = {held}
    for command in outstanding:
        if isinstance(command, (Paint, Locate, SetLevels)):
            out.add(command.levels)
    return out


# --- Numbering commands --------------------------------------------------


class SequenceAllocator:
    """Sequence numbers per board boot, safe across Home Assistant restarts.

    ``saved`` is what was last written to the integration's Store: per board
    the boot and, per channel, the top of the block of numbers that may have
    been handed out. A number is handed out only once a saved block holds it;
    otherwise ``take`` raises AllocationPending and the caller saves:

        snapshot = allocator.begin_save()      # None while a save is running
        await store.async_save(snapshot)        # on failure: save_failed()
        allocator.saved(snapshot)               # acknowledges exactly that

    One save runs at a time; ``saved`` only marks durable what the snapshot
    written held, so a block reserved while it was being written stays
    pending. After a restart numbering resumes above the saved block or
    above what the board reports, whichever is higher, so it is above
    anything that might still be in flight.
    """

    def __init__(self, saved: dict[str, dict[str, int]], block: int = 64) -> None:
        self._durable = copy.deepcopy(saved)
        self._block = block
        self._boards: dict[str, dict[str, int]] = {}
        self._doubt: dict[str, dict[str, tuple[int, int]]] = {}
        self._saving = False

    @property
    def needs_save(self) -> bool:
        return self._pending() != {}

    def _pending(self) -> dict[str, dict[str, int]]:
        out = {}
        for board, state in self._boards.items():
            entry = {"boot": state["boot"], "p": state["p"], "l": state["l"]}
            if self._durable.get(board) != entry:
                out[board] = entry
        return out

    def start(self, board: str, boot: int, reported_pseq: int, reported_lseq: int) -> None:
        """Begin numbering for a board's current boot, from its report."""
        previous = self._durable.get(board)
        same_boot = previous is not None and previous.get("boot") == boot
        doubt: dict[str, tuple[int, int]] = {}
        state = {"boot": boot}
        for channel, reported in (("p", reported_pseq), ("l", reported_lseq)):
            top = previous[channel] if same_boot and previous else 0
            if top > reported:
                doubt[channel] = (reported + 1, top)
            base = max(top, reported)
            state[f"next_{channel}"] = base + 1
            state[channel] = min(base + self._block, MAX_SEQ)
        self._boards[board] = state
        self._doubt[board] = doubt

    def possibly_outstanding(self, board: str, channel: str) -> tuple[int, int] | None:
        """Numbers low..high (inclusive) that may be in flight from before a
        restart, content unknown: the board's reservation stays at its maximum
        until a report shows a number above ``high`` (one handed out since)."""
        return self._doubt.get(board, {}).get(channel)

    def saved_block(self, board: str) -> dict[str, int] | None:
        """The durable record of ``board`` (boot and each channel's top)."""
        saved = self._durable.get(board)
        return None if saved is None else dict(saved)

    def _durable_top(self, board: str, channel: str) -> int:
        saved = self._durable.get(board)
        if saved is None or saved.get("boot") != self._boards[board]["boot"]:
            return 0
        return saved[channel]

    def take(self, board: str, channel: str) -> int:
        state = self._boards[board]
        nxt = state[f"next_{channel}"]
        if nxt > MAX_SEQ:
            raise SequenceExhausted(board)
        if nxt > state[channel]:
            state[channel] = min(nxt - 1 + self._block, MAX_SEQ)
        if nxt > self._durable_top(board, channel):
            raise AllocationPending(board)
        state[f"next_{channel}"] = nxt + 1
        return nxt

    def snapshot(self) -> dict[str, dict[str, int]]:
        """Everything to save: what is durable plus every pending block."""
        out = copy.deepcopy(self._durable)
        out.update(self._pending())
        return out

    def begin_save(self) -> dict[str, dict[str, int]] | None:
        """The snapshot to write, or None while a save is running or nothing
        is pending."""
        if self._saving or not self.needs_save:
            return None
        self._saving = True
        return self.snapshot()

    def saved(self, snapshot: dict[str, dict[str, int]]) -> None:
        """The write of ``snapshot`` completed: exactly that is durable."""
        self._saving = False
        self._durable = copy.deepcopy(snapshot)

    def save_failed(self) -> None:
        """The write failed: nothing more is durable; blocks stay pending."""
        self._saving = False


# --- Reports ---------------------------------------------------------------


#: A challenge is sent this often until answered, this many times per nonce;
#: then a fresh nonce after a back-off that doubles up to PROBE_BACKOFF_MAX.
PROBE_INTERVAL = 5.0
PROBE_SENDS = 3
PROBE_BACKOFF_FIRST = 10.0
PROBE_BACKOFF_MAX = 60.0


@dataclass
class Challenge:
    """One outstanding question to one boot, and when to ask it again."""

    boot: int
    nonce: int
    next_at: float
    sends: int = 0
    backoff: float = PROBE_BACKOFF_FIRST


@dataclass
class Candidate:
    """A boot not yet established: the newest report seen from it (so an
    echo can never roll observation back) and the challenge it must echo."""

    challenge: Challenge
    highest_counter: int
    latest: Report


class ReportTracker:
    """Which reports to believe.

    Per board: the established boot session (its newest report), one
    candidate boot, and the boots left behind. A boot id alone proves nothing
    about time - ids are random - so a boot not yet established, even the
    first after a Home Assistant restart, is only a candidate: the board
    counts as unknown (reserved at its maximum) and the established session's
    outstanding commands stay reserved. Three rules hold:

    * Monotonic observation: per boot, a report whose counter is not above
      the highest seen from that boot is never believed, an echo included.
      The candidate is established by its newest report, and only if that
      report echoes the current challenge; an overtaken echo earns a fresh
      challenge instead.
    * Eventual recovery: while a candidate waits, the established boot is
      challenged too; its fresh answer (a challenge issued after the
      candidate appeared) clears the candidate without retiring it.
    * Conservative uncertainty: nothing here ever expires. Challenges are
      resent at a bounded rate (``probes_due``) for as long as the question
      stands; a timeout alone never releases anything.
    """

    def __init__(self, retired: int = 8, nonce: Callable[[], int] | None = None) -> None:
        self._current: dict[str, Report] = {}
        self._candidate: dict[str, Candidate] = {}
        self._recheck: dict[str, Challenge] = {}
        self._retired: dict[str, deque[int]] = {}
        self._keep = retired
        # Challenges count up from a random start (1..MAX_SEQ, wrapping), so
        # none repeats within 2^31 challenges and a delayed echo of an old
        # one can never answer a newer one - with no history kept, so memory
        # does not grow with uptime or retries. ``nonce`` replaces the
        # counter in tests; either way an outstanding challenge is skipped.
        if nonce is None:
            start = secrets.randbelow(MAX_SEQ) + 1
            self._counter = start

            def counting() -> int:
                value = self._counter
                self._counter = value % MAX_SEQ + 1
                return value

            nonce = counting
        self._nonce = nonce

    def _outstanding(self) -> set[int]:
        out = {c.challenge.nonce for c in self._candidate.values()}
        out |= {c.nonce for c in self._recheck.values()}
        return out

    def _fresh(self) -> int:
        taken = self._outstanding()
        while True:
            value = self._nonce()
            if value not in taken:
                return value

    def current(self, board: str) -> Report | None:
        return self._current.get(board)

    def candidate(self, board: str) -> tuple[int, int] | None:
        """(boot, challenge) the candidate must echo, while one waits."""
        cand = self._candidate.get(board)
        return (cand.challenge.boot, cand.challenge.nonce) if cand else None

    def recheck(self, board: str) -> tuple[int, int] | None:
        """(boot, challenge) put to the established boot while a candidate
        waits; its answer clears the candidate."""
        chal = self._recheck.get(board)
        return (chal.boot, chal.nonce) if chal else None

    def probes_due(self, board: str, now: float) -> list[tuple[int, int]]:
        """The probe_v2 calls to send now, (boot, nonce) each; records them."""
        out = []
        cand = self._candidate.get(board)
        for chal in (cand.challenge if cand else None, self._recheck.get(board)):
            if chal is None or now < chal.next_at:
                continue
            if chal.sends >= PROBE_SENDS:
                # unanswered three times: perhaps an echo was overwritten by a
                # delayed probe, so the next round asks with a fresh nonce
                chal.nonce = self._fresh()
                chal.sends = 0
            out.append((chal.boot, chal.nonce))
            chal.sends += 1
            if chal.sends < PROBE_SENDS:
                chal.next_at = now + PROBE_INTERVAL
            else:
                chal.next_at = now + chal.backoff
                chal.backoff = min(chal.backoff * 2, PROBE_BACKOFF_MAX)
        return out

    def observe(self, board: str, report: Report, now: float = 0.0) -> str:
        """accepted (established boot, newer counter), confirmed (that, and it
        answered the recheck: the candidate is cleared), stale (counter not
        above the highest seen from its boot), retired (a boot this board has
        left), candidate (an unestablished boot: probe it, reserve the
        maximum) or adopted (the candidate's newest report echoed its
        challenge: now established, the previous boot retired)."""
        retired = self._retired.setdefault(board, deque(maxlen=self._keep))
        current = self._current.get(board)
        if current is not None and report.boot == current.boot:
            if report.counter <= current.counter:
                return "stale"
            self._current[board] = report
            chal = self._recheck.get(board)
            if chal is not None and report.probe == chal.nonce:
                self._candidate.pop(board, None)
                del self._recheck[board]
                return "confirmed"
            return "accepted"
        if report.boot in retired:
            return "retired"
        cand = self._candidate.get(board)
        if cand is not None and cand.challenge.boot == report.boot:
            if report.counter <= cand.highest_counter:
                if report.probe == cand.challenge.nonce:
                    # answered, but overtaken by a newer report: ask again
                    cand.challenge = Challenge(report.boot, self._fresh(), now)
                return "candidate"
            cand.highest_counter = report.counter
            cand.latest = report
            if report.probe != cand.challenge.nonce:
                return "candidate"
            if current is not None:
                retired.append(current.boot)
            self._current[board] = report
            del self._candidate[board]
            self._recheck.pop(board, None)
            return "adopted"
        self._candidate[board] = Candidate(
            Challenge(report.boot, self._fresh(), now), report.counter, report
        )
        if current is not None:
            self._recheck[board] = Challenge(current.boot, self._fresh(), now)
        return "candidate"


# --- Sessions (5.5) ---------------------------------------------------------

#: An open is sent at once, then this often until a report shows it, this
#: many times per nonce; then a fresh nonce after a back-off.
OPEN_INTERVAL = 5.0
OPEN_SENDS = 3
OPEN_BACKOFF_FIRST = 10.0
OPEN_BACKOFF_MAX = 60.0
#: Contention: this many sessions opened by someone else within the window
#: make a board contested; it stays contested until this run has held a
#: session for CONTEST_CLEAR seconds with no further one. While contested,
#: the back-off starts and ends higher, so two controllers never take a
#: board from each other more than a few times an hour.
CONTEST_EVENTS = 3
CONTEST_WINDOW = 600.0
CONTEST_CLEAR = 600.0
CONTEST_BACKOFF_FIRST = 60.0
CONTEST_BACKOFF_MAX = 900.0
#: Nonces this run sent to a board, remembered to tell its own late opens
#: from someone else's.
OWN_NONCES_KEPT = 16


class NotOwned(RuntimeError):
    """This run owns no session on the board: no sequenced command may go."""


@dataclass
class _Opening:
    nonce: int
    #: The highest session seen from this boot when this round began: only
    #: a session above it can be the one this open made (amendment 1).
    baseline: int
    next_at: float
    sends: int = 0
    backoff: float = OPEN_BACKOFF_FIRST


@dataclass
class _BoardSession:
    boot: int
    highest_counter: int
    highest_session: int
    opening: _Opening | None = None
    owned: int | None = None
    owned_since: float = 0.0
    next_p: int = 1
    next_l: int = 1


class SessionTracker:
    """Which session of each board's established boot this run owns, and the
    numbers it hands out in it (5.5).

    Fed with the reports ReportTracker believed (accepted, confirmed or
    adopted: the established boot, newer counters only); it checks both
    again itself. A session is owned only when a report shows all of:

    * the established boot,
    * a counter above every one seen from it,
    * the nonce of the open this run has outstanding, and
    * a session above the highest seen from that boot when the open round
      began - so a nonce that happens to equal the board's current
      session's never claims a session someone else made (amendment 1).

    Numbers live in memory, per session, from 1. A newer report showing
    another session means the owned one is gone: everything sent in it is
    either in that report or will be refused. Sessions opened by someone
    else are counted; repeated ones make the board contested (amendment 3).
    """

    def __init__(self, nonce: Callable[[], int] | None = None) -> None:
        self._boards: dict[str, _BoardSession] = {}
        self._ours: dict[str, deque[int]] = {}
        self._events: dict[str, deque[float]] = {}
        self._contested: dict[str, bool] = {}
        self._last_event: dict[str, float] = {}
        self._seen_foreign: dict[str, deque[tuple[int, int]]] = {}
        self._nonce = nonce or (lambda: secrets.randbelow(MAX_SEQ) + 1)

    # -- state

    def owned(self, board: str) -> tuple[int, int] | None:
        """(boot, session) this run owns on ``board``, or None."""
        st = self._boards.get(board)
        if st is None or st.owned is None:
            return None
        return (st.boot, st.owned)

    def opening(self, board: str) -> tuple[int, int, int] | None:
        """(boot, nonce, baseline) of the open outstanding, or None."""
        st = self._boards.get(board)
        if st is None or st.opening is None:
            return None
        return (st.boot, st.opening.nonce, st.opening.baseline)

    def contested(self, board: str, now: float) -> bool:
        """Repeated sessions opened by someone else (amendment 3)."""
        self._update_contest(board, now)
        return self._contested.get(board, False)

    # -- events

    def established(self, board: str, report: Report, now: float) -> None:
        """ReportTracker established ``report.boot`` for ``board``: any session
        owned on another boot is gone; open one on this boot."""
        st = _BoardSession(report.boot, report.counter, report.session)
        self._boards[board] = st
        self._start_opening(board, st, now)

    def forget(self, board: str) -> None:
        self._boards.pop(board, None)

    def _fresh_nonce(self, board: str) -> int:
        ours = self._ours.setdefault(board, deque(maxlen=OWN_NONCES_KEPT))
        while True:
            value = self._nonce()
            if 1 <= value <= MAX_SEQ and value not in ours:
                ours.append(value)
                return value

    def _start_opening(self, board: str, st: _BoardSession, now: float) -> None:
        contested = self.contested(board, now)
        first = CONTEST_BACKOFF_FIRST if contested else OPEN_BACKOFF_FIRST
        # Contested: wait a back-off before taking the board again.
        start = now + first if contested else now
        st.opening = _Opening(self._fresh_nonce(board), st.highest_session, start, 0, first)
        st.owned = None
        st.next_p = st.next_l = 1

    def opens_due(self, board: str, now: float) -> list[tuple[int, int]]:
        """The open_v2 calls to send now, (boot, nonce) each; records them."""
        st = self._boards.get(board)
        if st is None or st.opening is None or now < st.opening.next_at:
            return []
        op = st.opening
        if op.sends >= OPEN_SENDS:
            # A fresh round: a new nonce, and a baseline from what is seen now.
            op.nonce = self._fresh_nonce(board)
            op.baseline = st.highest_session
            op.sends = 0
        op.sends += 1
        if op.sends < OPEN_SENDS:
            op.next_at = now + OPEN_INTERVAL
        else:
            op.next_at = now + op.backoff
            top = CONTEST_BACKOFF_MAX if self.contested(board, now) else OPEN_BACKOFF_MAX
            op.backoff = min(op.backoff * 2, top)
        return [(st.boot, op.nonce)]

    def observe(self, board: str, report: Report, now: float) -> str:
        """owned (this report made the open's session this run's), kept (the
        owned session goes on), lost (another session replaced the owned
        one: drop everything outstanding in it, reconcile), waiting, or
        ignored (another boot, or not newer than what was seen)."""
        st = self._boards.get(board)
        if st is None or report.boot != st.boot or report.counter <= st.highest_counter:
            return "ignored"
        st.highest_counter = report.counter
        st.highest_session = max(st.highest_session, report.session)
        # A session someone else opened since this run's own (or since its
        # open round began) is a contention event, counted once each.
        mark = st.owned if st.owned is not None else st.opening.baseline if st.opening else 0
        seen = self._seen_foreign.setdefault(board, deque(maxlen=64))
        if (
            report.session > mark
            and report.session_nonce not in self._ours.get(board, ())
            and (report.boot, report.session) not in seen
        ):
            seen.append((report.boot, report.session))
            self._contest_event(board, now)
        if st.owned is not None:
            if report.session == st.owned:
                return "kept"
            self._start_opening(board, st, now)
            return "lost"
        op = st.opening
        if (
            op is not None
            and op.sends > 0
            and report.session_nonce == op.nonce
            and report.session > op.baseline
        ):
            st.owned = report.session
            st.owned_since = now
            st.opening = None
            st.next_p = st.next_l = 1
            return "owned"
        return "waiting"

    def _contest_event(self, board: str, now: float) -> None:
        events = self._events.setdefault(board, deque())
        events.append(now)
        self._last_event[board] = now
        self._update_contest(board, now)
        st = self._boards.get(board)
        if self._contested.get(board) and st is not None and st.opening is not None:
            # Contested while opening: the next attempt waits the longer back-off.
            op = st.opening
            op.next_at = max(op.next_at, now + CONTEST_BACKOFF_FIRST)
            op.backoff = max(op.backoff, CONTEST_BACKOFF_FIRST)

    def _update_contest(self, board: str, now: float) -> None:
        events = self._events.get(board)
        if events is None:
            return
        while events and events[0] < now - CONTEST_WINDOW:
            events.popleft()
        if len(events) >= CONTEST_EVENTS:
            self._contested[board] = True
            return
        if self._contested.get(board):
            st = self._boards.get(board)
            quiet = now - self._last_event.get(board, now) >= CONTEST_CLEAR
            held = st is not None and st.owned is not None and now - st.owned_since >= CONTEST_CLEAR
            if quiet and held:
                self._contested[board] = False

    # -- numbers

    def take(self, board: str, channel: str) -> tuple[int, int, int]:
        """(boot, session, number) for the next command in ``channel``."""
        st = self._boards.get(board)
        if st is None or st.owned is None:
            raise NotOwned(board)
        attr = "next_p" if channel == "p" else "next_l"
        number = getattr(st, attr)
        if number > MAX_SEQ:
            raise SequenceExhausted(board)
        setattr(st, attr, number + 1)
        return (st.boot, st.owned, number)


# --- Confirmation ----------------------------------------------------------


class Confirmation(Enum):
    CONFIRMED = "confirmed"  # both numbers reached, content exactly as expected
    PENDING = "pending"  # a channel's number not reached yet
    DIVERGED = "diverged"  # numbers reached, content differs: send a NEW number
    AMBIGUOUS = "ambiguous"  # the board is past anything numbered: unknown
    STALE = "stale"  # another boot's report: says nothing about this one


@dataclass(frozen=True)
class Expected:
    """What the integration last sent a board boot: its numbers, the
    fingerprints acceptable for that picture (with and without a locator whose
    hold may have run out), its levels and Manual, and the board's legacy
    count when it was sent."""

    boot: int
    pseq: int
    lseq: int
    pictures: frozenset[int]
    levels: Levels
    manual: bool
    legacy: int
    #: After a legacy action was seen: the newest numbers sent before it.
    #: Both channels must confirm numbers above them (anything may have
    #: changed), so a fresh picture alone confirms nothing.
    baseline_pseq: int = 0
    baseline_lseq: int = 0
    #: The session the numbers were sent in: a command's identity is (board,
    #: boot, session, channel, number), and numbers restart every session.
    session: int = field(kw_only=True)


def confirm(expected: Expected, report: Report) -> Confirmation:
    if report.boot != expected.boot or report.session != expected.session:
        # Another boot or session: equal numbers there are other commands.
        return Confirmation.STALE
    if report.legacy != expected.legacy:
        return Confirmation.DIVERGED
    if expected.pseq <= expected.baseline_pseq or expected.lseq <= expected.baseline_lseq:
        return Confirmation.DIVERGED
    if report.pseq > expected.pseq or report.lseq > expected.lseq:
        return Confirmation.AMBIGUOUS
    if report.pseq < expected.pseq or report.lseq < expected.lseq:
        return Confirmation.PENDING
    content = (
        report.picture in expected.pictures
        and (report.level, report.locate, report.ambient)
        == (expected.levels.level, expected.levels.locate, expected.levels.ambient)
        and report.manual == expected.manual
    )
    return Confirmation.CONFIRMED if content else Confirmation.DIVERGED


# --- Admission while uncertain ----------------------------------------------


@dataclass(frozen=True)
class Range:
    """The illumination current a board may be drawing, amps, on top of its
    standing current: lowest and highest over every state it may be in
    (observed, outstanding, unknown). All dark is 0."""

    low: float
    high: float


def reserved_total(ranges: dict[str, Range], standing: dict[str, float]) -> float:
    """Every board's standing current plus the highest illumination each
    may draw: what the boards may draw in all."""
    return sum(standing.values()) + sum(r.high for r in ranges.values())


def admissible(
    budget: float,
    prior: dict[str, Range],
    board: str,
    new: Range,
    standing: dict[str, float],
) -> bool:
    """Whether a command taking ``board`` to states costing ``new`` may go.

    Ranges are illumination current only. ``standing`` (1 mA per LED, per
    board) is always counted on top: a report of an all-dark picture does
    not show the LED rail is off - the relay stays on 2 s after dark, and a
    board may have no relay at all - so 0.0.48 never releases it.

    Within budget on the worst case: until it is confirmed the board may show
    its old states or the new, so the total of highs with ``board`` at
    max(old high, new high) must fit. Otherwise only a provable decrease: the
    new states cost no more than the cheapest state the board may be in now,
    so whatever it actually shows, nothing rises. A smaller reservation
    alone (less uncertainty) is not a decrease in draw.
    """
    others = sum(r.high for name, r in prior.items() if name != board)
    old = prior.get(board, Range(0.0, 0.0))
    if sum(standing.values()) + others + max(old.high, new.high) <= budget + 1e-9:
        return True
    return new.high <= old.low + 1e-9


# --- Retries ------------------------------------------------------------------


def retry_command(
    command: Command, newest_pseq: int, newest_lseq: int, remaining: float, session: int
) -> Command | None:
    """What to resend for a command not confirmed in time, per channel.

    A channel's part is superseded only by a newer number sent in that
    channel. Unsuperseded parts are resent under their original numbers; a
    locator only with hold left (``remaining`` seconds; a hold of 0 never
    ends). A picture part that is superseded or whose hold ended leaves its
    levels part, resent as levels_v2 under the same lseq and values.
    """
    if isinstance(command, (Probe, Open, Legacy)):
        return None
    if command.session != session:
        return None  # its session is gone: the board refuses it (5.5)
    picture = getattr(command, "pseq", None)
    levels = getattr(command, "lseq", None)
    keep_p = picture is not None and picture >= newest_pseq
    keep_l = levels is not None and levels >= newest_lseq
    if isinstance(command, Locate) and command.seconds > 0:
        if remaining <= 0:
            keep_p = False
        elif keep_p:
            command = replace(command, seconds=max(1, int(remaining + 0.999)))
    if keep_p:
        return command
    if keep_l and isinstance(command, (Paint, Locate)):
        return SetLevels(command.boot, command.lseq, command.levels, session=command.session)
    if keep_l and isinstance(command, SetLevels):
        return command
    return None


# --- The shared scenarios file ---------------------------------------------


def _levels(parts: list[str]) -> Levels:
    a, b, r, g, bl = (int(x) for x in parts)
    return Levels(a, b, (r, g, bl))


def _command(word: str, args: list[str]) -> Command | None:
    if word in ("paint", "locate", "levels", "manual"):
        boot, session, args = int(args[0], 16), int(args[1]), args[2:]
        if word == "paint":
            p, l_, grid, rep = args[:4]
            return Paint(
                boot, int(p), int(l_), grid, rep == "1", _levels(args[4:9]), session=session
            )
        if word == "locate":
            p, l_, grid, bin_id, r, g, b, sec = args[:8]
            return Locate(
                boot, int(p), int(l_), grid, bin_id, (int(r), int(g), int(b)), int(sec),
                _levels(args[8:13]), session=session,
            )  # fmt: skip
        if word == "levels":
            return SetLevels(boot, int(args[0]), _levels(args[1:6]), session=session)
        return Manual(boot, int(args[0]), args[1] == "1", session=session)
    if word == "probe":
        return Probe(int(args[0], 16), int(args[1]))
    if word == "open":
        return Open(int(args[0], 16), int(args[1]))
    if word == "legacy":
        action, rest = args[0], args[1:]
        if action in ("light_rack", "replace_rack"):
            return Legacy(action, grid=rest[0])
        if action in ("light_rack_levels", "replace_rack_levels"):
            return Legacy(action, grid=rest[0], levels=_levels(rest[1:6]))
        if action == "set_levels":
            return Legacy(action, levels=_levels(rest[0:5]))
        if action == "light_bin":
            red, green, blue = (int(x) for x in rest[1:4])
            return Legacy(action, bin=rest[0], colour=(red, green, blue), seconds=int(rest[4]))
        if action == "set_manual_control":
            return Legacy(action, manual=rest[0] == "1")
        if action == "light_row":
            return Legacy(action, row=rest[0], states=rest[1] if len(rest) > 1 else "")
        return Legacy(action)
    return None


def run_scenarios(text: str) -> list[tuple[str, int, str, str]]:
    """Run tests/board_protocol_vectors.txt: (scenario, step, wanted, got)
    for every ``expect`` and ``verdict`` line.

    Tab-separated lines; ``#`` comments. ``scenario <name>`` starts one,
    ``board <location> <first.rows.rack_rows.cols> <boot hex> <ambient r.g.b>
    <locate r.g.b>`` makes the board, then commands (``paint``, ``locate``,
    ``levels``, ``manual``, ``legacy``, ``tick <s>``, ``reboot <boot hex>``),
    ``verdict <v>`` checks the last command's verdict, ``expect <report>``
    the newest report and ``reports <n>`` how many the board has published.
    """
    results: list[tuple[str, int, str, str]] = []
    name, step = "", 0
    board: BoardModel | None = None
    verdict = ""
    for raw in text.splitlines():
        if not raw.strip() or raw.startswith("#"):
            continue
        word, *args = raw.split("\t")
        step += 1
        if word == "scenario":
            name, step, board = args[0], 0, None
        elif word == "board":
            location, shape, boot, amb, loc = args
            first, rows, rack_rows, cols = (int(x) for x in shape.split("."))
            ar, ag, ab = (int(x) for x in amb.split("."))
            lr, lg, lb = (int(x) for x in loc.split("."))
            board = BoardModel(
                location, first, rows, rack_rows, cols, int(boot, 16), (ar, ag, ab), (lr, lg, lb)
            )
        elif board is None:
            raise ValueError(f"{name}: {word} before board")
        elif word == "tick":
            board.tick(float(args[0]))
        elif word == "reboot":
            board.reboot(int(args[0], 16))
        elif word == "verdict":
            results.append((name, step, args[0], verdict))
        elif word == "expect":
            results.append((name, step, args[0], board.reports[-1]))
        elif word == "reports":
            results.append((name, step, args[0], str(len(board.reports))))
        else:
            command = _command(word, args)
            if command is None:
                raise ValueError(f"{name}: unknown line {word}")
            verdict = board.accept(command).value
    return results


__all__ = [
    "MAX_COUNT",
    "MAX_HOLD",
    "AllocationPending",
    "Probe",
    "Range",
    "admissible",
    "parse_bin",
    "reserved_total",
    "retry_command",
    "MAX_SEQ",
    "PROTOCOL",
    "NotOwned",
    "Open",
    "SessionTracker",
    "BoardModel",
    "BoardMustReboot",
    "Confirmation",
    "Expected",
    "Legacy",
    "Levels",
    "Locate",
    "Locator",
    "Manual",
    "Paint",
    "ReportTracker",
    "SequenceAllocator",
    "SequenceExhausted",
    "SetLevels",
    "Verdict",
    "confirm",
    "reachable_levels",
    "reachable_pictures",
    "run_scenarios",
]
