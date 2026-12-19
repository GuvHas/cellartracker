"""Which rack boards exist, what each can report, and where each sits (0.0.48).

Pure: Home Assistant's registries and states go in (``Board``), with the
trusted record of every board ever seen (``Known``, kept in the integration's
storage by board_directory), the reports the boot-freshness tracker has
established as fresh, and the racks from the LED racks option. Out come each
board's status, each rack's rows split into confirmed and unknown, the boards
not yet placed, the records to keep, and the Repairs issues that should exist
right now - the caller raises those and deletes every other, so an issue
clears itself once its cause is gone. docs/board-protocol.md, section 8.4.

A board is known by its MAC address where its device has one, else by its
device id; a record made under the device id moves to the MAC when the
device gains one. Renaming a device or its entities changes nothing.

Reporting capability rests on evidence and is never silently downgraded: a
board is legacy only while it itself reports a readable firmware version
older than REPORTING_SINCE and has no Display state entity. A reporting
board that goes quiet, is disabled or disappears from Home Assistant is
unknown (reserved at its maximum by the power controller), never legacy.

Placement is trusted, not merely observed. A board's trusted placement
(Location, rows, rack size) changes only through a report the freshness
tracker hands over as fresh (an established boot, docs section 5), and only
to a placement the LED racks option accepts. Any other report that places
the board elsewhere leaves it ``unverified`` at its trusted placement. A
reporting board with no trusted placement is **unplaced**: it could light
any rack, so no rack settles as legacy while one exists.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from .board_report import Report, ReportError, parse_report
from .firmware import version_key
from .racks import ROW_LETTERS, location_key

#: The first firmware with the Display state report.
REPORTING_SINCE = "0.0.48"
_REPORTING_SINCE = version_key(REPORTING_SINCE)
#: Placeholder text for a fact an issue cannot name.
UNKNOWN = "unknown"

REPORTING = "reporting"
LEGACY = "legacy"

#: Board statuses. Only REPORTING is a confirmed-capable board; LEGACY settles
#: as before 0.0.48; every other status leaves the board's rows unknown.
STATUSES = (
    "reporting",
    "legacy",
    "unavailable",
    "disabled",
    "invalid",
    "missing",
    "unknown_location",
    "wrong_dimensions",
    "ambiguous",
    "unverified",
)

_QUIET = (None, "", "unavailable", "unknown")


@dataclass(frozen=True)
class Board:
    """One board as Home Assistant sees it now."""

    key: str
    device_id: str
    name: str
    #: The cellartracker release its device reports (None if it reports none).
    firmware: str | None
    #: Its Display state entity, if the entity registry has one.
    entity_id: str | None
    #: The device or its Display state entity is disabled.
    disabled: bool
    #: The Display state entity's state, as Home Assistant holds it.
    state: str | None
    #: More than one entity of the device looks like its Display state.
    ambiguous: bool = False


@dataclass(frozen=True)
class Known:
    """What is kept about a board across restarts and its removal."""

    key: str
    name: str
    capability: str
    #: The trusted placement: changed only by a fresh report (module doc).
    location: str | None = None  # location_key form
    first_row: int | None = None
    row_count: int | None = None
    rack_rows: int | None = None
    cols: int | None = None
    #: The Home Assistant device it was last seen as, to follow a key change.
    device_id: str | None = None
    #: Its firmware's strand limit (mA) and feed column, trusted like the
    #: placement (a fresh report's h field); None before one was trusted.
    strand_ma: int | None = None
    din_column: int | None = None
    #: What it showed disagreed with what is trusted (another strand limit,
    #: feed end, rows or rack; a report that could not be read): the trusted
    #: limits may be obsolete, as after a reflash. Only a report the
    #: freshness tracker vouches for after that clears it - going offline,
    #: a reload or a late report of the old configuration never does.
    suspect: bool = False

    @property
    def placement(self) -> tuple[Any, ...]:
        """What a fresh report vouches for: where it is and what it draws."""
        return (
            self.location,
            self.first_row,
            self.row_count,
            self.rack_rows,
            self.cols,
            self.strand_ma,
            self.din_column,
        )

    @property
    def rows(self) -> frozenset[int]:
        if self.first_row is None or self.row_count is None:
            return frozenset()
        return frozenset(range(self.first_row, self.first_row + self.row_count))


@dataclass(frozen=True)
class RackShape:
    location: str
    rows: int
    cols: int


@dataclass(frozen=True)
class BoardStatus:
    key: str
    name: str
    status: str
    capability: str
    #: The rack it belongs to (location_key), from its trusted placement.
    location: str | None = None
    rows: frozenset[int] = frozenset()
    report: Report | None = None
    #: Why a report was refused (ReportError.reason), for an invalid one.
    reason: str | None = None
    #: The trusted strand limit (mA) and feed column, where placed; None:
    #: not trusted (never from an unverified report).
    strand_ma: int | None = None
    din_column: int | None = None
    #: Its trusted limits are in doubt (Known.suspect).
    suspect: bool = False
    #: An older board's release, as its device reports it (legacy only).
    firmware: str | None = None


@dataclass(frozen=True)
class RackStatus:
    location: str
    #: confirmed (every row on exactly one reporting board), unknown (some row
    #: is not, or a board is unplaced), or legacy (no board places itself here
    #: and none is unplaced).
    mode: str
    confirmed_rows: frozenset[int]
    unknown_rows: frozenset[int]
    boards: tuple[str, ...]


@dataclass
class Directory:
    boards: dict[str, BoardStatus] = field(default_factory=dict)
    racks: dict[str, RackStatus] = field(default_factory=dict)
    known: dict[str, Known] = field(default_factory=dict)
    #: issue id -> translation placeholders.
    issues: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Reporting boards with no trusted placement: reserved at a board's
    #: maximum on their own, not through any rack's rows.
    unplaced: frozenset[str] = frozenset()
    #: False while the stored records could not be read: a board that is
    #: absent now may still exist, so nothing settles as legacy.
    history_complete: bool = True

    @property
    def topology_complete(self) -> bool:
        """Records read, every board placed, every rack confirmed or legacy."""
        return (
            self.history_complete
            and not self.unplaced
            and all(r.mode != "unknown" for r in self.racks.values())
        )


def identity(device_id: str, connections: Iterable[tuple[str, str]]) -> str:
    """A board's stable key: its MAC where the device has one."""
    for kind, value in sorted(connections):
        if kind == "mac":
            return f"mac:{value.lower()}"
    return f"device:{device_id}"


def row_ranges(rows: Iterable[int]) -> str:
    """Rows as letters, runs joined: {7..13} -> "H-N", {0, 2, 3} -> "A, C-D"."""
    ordered = sorted(set(rows))
    parts: list[str] = []
    i = 0
    while i < len(ordered):
        j = i
        while j + 1 < len(ordered) and ordered[j + 1] == ordered[j] + 1:
            j += 1
        first, last = ROW_LETTERS[ordered[i]], ROW_LETTERS[ordered[j]]
        parts.append(first if i == j else f"{first}-{last}")
        i = j + 1
    return ", ".join(parts)


def _slug(text: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in text)


def _capability(board: Board, known: Known | None) -> str:
    if board.entity_id is not None or board.ambiguous:
        return REPORTING
    have = version_key(board.firmware) if board.firmware is not None else None
    if have is not None and _REPORTING_SINCE is not None:
        return LEGACY if have < _REPORTING_SINCE else REPORTING
    # No version, or one that cannot be read: no evidence either way.
    return known.capability if known is not None else REPORTING


def _placement(report: Report) -> tuple[Any, ...]:
    return (
        location_key(report.location),
        report.first_row,
        report.row_count,
        report.rack_rows,
        report.cols,
        report.strand_ma,
        report.din_column,
    )


def _fits(report: Report, shapes: dict[str, RackShape]) -> bool:
    shape = shapes.get(location_key(report.location))
    return shape is not None and (report.rack_rows, report.cols) == (shape.rows, shape.cols)


def _placed(record: Known, shapes: dict[str, RackShape]) -> tuple[str | None, frozenset[int]]:
    """The trusted placement, if the LED racks option still accepts it.

    A placement in a rack that was renamed, removed or resized is kept in the
    record (history, diagnostics) but places nothing: the board is unplaced,
    held at a board's maximum on its own, until a fresh report places it.
    """
    shape = shapes.get(record.location) if record.location is not None else None
    if shape is None or (record.rack_rows, record.cols) != (shape.rows, shape.cols):
        return None, frozenset()
    if not record.rows or max(record.rows) >= shape.rows:
        return None, frozenset()
    return record.location, record.rows


def _status_of(
    key: str, name: str, status: str, record: Known, where: str | None, rows: frozenset[int]
) -> BoardStatus:
    """A board's status with its trusted strand limit and feed column, where placed."""
    placed = bool(rows)
    return BoardStatus(
        key,
        name,
        status,
        REPORTING if status == "missing" else record.capability,
        where,
        rows,
        strand_ma=record.strand_ma if placed else None,
        din_column=record.din_column if placed else None,
        suspect=record.suspect,
    )


def _trust(record: Known, report: Report) -> Known:
    where, first, count, rack_rows, cols, strand_ma, din_column = _placement(report)
    return replace(
        record,
        location=where,
        first_row=first,
        row_count=count,
        rack_rows=rack_rows,
        cols=cols,
        strand_ma=strand_ma,
        din_column=din_column,
        suspect=False,
    )


#: Statuses that are evidence against the trusted placement or limits.
_DOUBTING = frozenset(
    {"invalid", "ambiguous", "unknown_location", "wrong_dimensions", "unverified"}
)


def _status(
    board: Board,
    known: Known | None,
    shapes: dict[str, RackShape],
    fresh: Report | None,
    confirmed: bool = False,
) -> tuple[BoardStatus, Known]:
    status, record = _status_seen(board, known, shapes, fresh, confirmed)
    if status.status in _DOUBTING and status.capability == REPORTING:
        record = replace(record, suspect=True)
    elif status.status == "reporting" and record.suspect:
        # It matches what was trusted, but nothing fresh says so since the
        # doubt arose (a late report of the old configuration).
        status = replace(status, status="unverified")
    return replace(status, suspect=record.suspect), record


def _status_seen(
    board: Board,
    known: Known | None,
    shapes: dict[str, RackShape],
    fresh: Report | None,
    confirmed: bool,
) -> tuple[BoardStatus, Known]:
    capability = _capability(board, known)
    record = known or Known(board.key, board.name, capability)
    record = replace(record, name=board.name, capability=capability, device_id=board.device_id)
    if capability == LEGACY:
        record = Known(board.key, board.name, LEGACY, device_id=board.device_id)
        return BoardStatus(board.key, board.name, "legacy", LEGACY, firmware=board.firmware), record
    if fresh is not None and _fits(fresh, shapes) and (confirmed or not record.suspect):
        # The freshness tracker vouches for this report: its placement is
        # the board's own now (a relocation commits here, atomically). A
        # doubt is cleared only by a report vouched for since it arose.
        record = _trust(record, fresh)
    where, rows = _placed(record, shapes)
    base = _status_of(board.key, board.name, "", record, where, rows)
    if board.disabled:
        return replace(base, status="disabled"), record
    if board.ambiguous:
        return replace(base, status="ambiguous"), record
    if board.entity_id is None or board.state in _QUIET:
        return replace(base, status="unavailable"), record
    try:
        report = parse_report(board.state)
    except ReportError as err:
        return replace(base, status="invalid", reason=err.reason), record
    where = location_key(report.location)
    shape = shapes.get(where)
    if shape is None:
        return replace(base, status="unknown_location", report=report), record
    if (report.rack_rows, report.cols) != (shape.rows, shape.cols):
        return replace(base, status="wrong_dimensions", report=report), record
    if _placement(report) != record.placement:
        # Not proven fresh: it may be a delayed report from another boot. The
        # trusted placement stands until the tracker vouches for this one.
        return replace(base, status="unverified", report=report), record
    return replace(base, status="reporting", report=report), record


def _migrate(boards: list[Board], known: dict[str, Known]) -> dict[str, Known]:
    """Move a ``device:<id>`` record to the board's ``mac:`` key when its
    device gained a MAC. Only that promotion: a record under another MAC is
    another physical board, kept (missing) until it is forgotten."""
    out = dict(known)
    present = {b.key for b in boards}
    for board in boards:
        old = f"device:{board.device_id}"
        promotable = board.key.startswith("mac:") and board.key not in out
        if promotable and old in out and old not in present:
            out[board.key] = replace(out.pop(old), key=board.key)
    return out


def classify(
    boards: Iterable[Board],
    known: dict[str, Known],
    racks: Iterable[RackShape],
    fresh: Mapping[str, Report] | None = None,
    *,
    confirmed: frozenset[str] = frozenset(),
    grace_over: bool = True,
    history_complete: bool = True,
) -> Directory:
    """Every board's status, every rack's rows, the records, the issues.

    ``fresh`` holds, per board key, the newest report the boot-freshness
    tracker has established; only those move a trusted placement.
    ``confirmed`` names the boards whose fresh report was vouched for since
    the last classification: only that clears a doubt (Known.suspect).
    ``grace_over`` false holds back the unplaced-board issues while Home
    Assistant is still starting. ``history_complete`` false says the stored
    records could not be read: no rack settles as legacy then.
    """
    shapes = {location_key(r.location): r for r in racks}
    fresh = fresh or {}
    boards = list(boards)
    known = _migrate(boards, known)
    out = Directory(history_complete=history_complete)
    present = set()
    for board in boards:
        present.add(board.key)
        status, record = _status(
            board, known.get(board.key), shapes, fresh.get(board.key), board.key in confirmed
        )
        out.boards[board.key] = status
        out.known[board.key] = record
    for key, record in known.items():
        if key in present:
            continue
        out.known[key] = record
        if record.capability == REPORTING:
            where, rows = _placed(record, shapes)
            out.boards[key] = _status_of(key, record.name, "missing", record, where, rows)
    out.unplaced = frozenset(
        key
        for key, status in out.boards.items()
        if status.capability == REPORTING and status.status != "reporting" and not status.rows
    )
    for where, shape in shapes.items():
        out.racks[where] = _rack(where, shape, out)
    out.issues.update(_board_issues(out, shapes, grace_over))
    return out


def _rack(where: str, shape: RackShape, out: Directory) -> RackStatus:
    members = [s for s in out.boards.values() if s.location == where]
    every_row = frozenset(range(shape.rows))
    if not members:
        if out.unplaced or not out.history_complete:
            # A reporting board not placed yet may be this rack's: unknown,
            # never legacy. Its current is the unplaced board's own maximum.
            return RackStatus(shape.location, "unknown", frozenset(), every_row, ())
        # Nothing on 0.0.48 firmware is, or may be, here: settle as before.
        return RackStatus(shape.location, "legacy", frozenset(), frozenset(), ())
    claims: dict[int, list[BoardStatus]] = {row: [] for row in every_row}
    unknown: set[int] = set()
    for member in members:
        if member.status != "reporting" and not member.rows:
            unknown |= every_row  # rows unknown: it could be any of them
        for row in member.rows:
            if row in claims:
                claims[row].append(member)
    overlap = {row for row, who in claims.items() if len(who) > 1}
    unclaimed = {row for row, who in claims.items() if not who}
    confirmed = {
        row for row, who in claims.items() if len(who) == 1 and who[0].status == "reporting"
    }
    unknown |= every_row - confirmed
    label = shape.location
    slug = _slug(where)
    if overlap:
        out.issues[f"rack_rows_overlap_{slug}"] = {
            "location": label,
            "rows": row_ranges(overlap),
            "boards": ", ".join(sorted({b.name for r in overlap for b in claims[r]})),
        }
    if unclaimed:
        out.issues[f"rack_rows_missing_{slug}"] = {
            "location": label,
            "rows": row_ranges(unclaimed),
        }
    unknown_rows = frozenset(unknown)
    return RackStatus(
        label,
        "confirmed" if not unknown_rows else "unknown",
        frozenset(confirmed) - unknown_rows,
        unknown_rows,
        tuple(sorted(m.key for m in members)),
    )


_BOARD_ISSUES = {
    "missing": "board_missing",
    "disabled": "board_reporting_disabled",
    "invalid": "board_invalid_report",
    "unknown_location": "board_unknown_location",
    "wrong_dimensions": "board_wrong_dimensions",
    "ambiguous": "board_display_state_ambiguous",
}


def _board_issues(
    out: Directory, shapes: dict[str, RackShape], grace_over: bool
) -> dict[str, dict[str, str]]:
    """Board issues; each names the same placeholders so every text renders."""
    issues = {}
    for status in out.boards.values():
        kind = _BOARD_ISSUES.get(status.status)
        if kind is None and status.key in out.unplaced and grace_over:
            # unavailable or unverified, with nowhere trusted to be
            kind = "board_unplaced"
        if kind is None:
            continue
        report = status.report
        history = out.known.get(status.key)
        # The rack the report speaks of, else the one it is (or was) trusted in.
        where = location_key(report.location) if report is not None else status.location
        if where is None and history is not None:
            where = history.location
        shape = shapes.get(where) if where is not None else None
        if report is not None:
            location = report.location
        elif shape is not None:
            location = shape.location
        else:
            location = where or UNKNOWN
        issues[f"{kind}_{status.key}"] = {
            "name": status.name,
            "location": location,
            "shape": f"{report.rack_rows} x {report.cols}" if report else UNKNOWN,
            "expected": f"{shape.rows} x {shape.cols}" if shape else UNKNOWN,
            "reason": status.reason or UNKNOWN,
            "rows": row_ranges(rows)
            if (rows := status.rows or (history.rows if history else ()))
            else UNKNOWN,
        }
    return issues
