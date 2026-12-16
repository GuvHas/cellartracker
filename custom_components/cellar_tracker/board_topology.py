"""Which rack boards exist, what each can report, and where each sits (0.0.48).

Pure: Home Assistant's registries and states go in (``Board``), with the
last-known record of every board ever seen (``Known``, kept in the
integration's storage by board_directory) and the racks from the LED racks
option. Out come each board's status, each rack's rows split into confirmed
and unknown, the records to keep, and the Repairs issues that should exist
right now - the caller raises those and deletes every other, so an issue
clears itself once its cause is gone. docs/board-protocol.md, section 8.4.

A board is known by its MAC address where its device has one, else by its
device id, so renaming a device or its entities changes nothing. Reporting
capability rests on evidence and is never silently downgraded: a board is
legacy only while it itself reports firmware older than REPORTING_SINCE and
has no Display state entity. A reporting board that goes quiet, is disabled
or disappears from Home Assistant is unknown (reserved at its maximum by the
power controller), never legacy, and its last-known rows stay its own until
the board is forgotten on purpose.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from .board_report import Report, ReportError, parse_report
from .firmware import is_older
from .racks import ROW_LETTERS, location_key

#: The first firmware with the Display state report.
REPORTING_SINCE = "0.0.48"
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


@dataclass(frozen=True)
class Known:
    """What is kept about a board across restarts and its removal."""

    key: str
    name: str
    capability: str
    location: str | None = None  # location_key form
    first_row: int | None = None
    row_count: int | None = None
    rack_rows: int | None = None
    cols: int | None = None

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
    #: The rack it belongs to (location_key), from its report or last record.
    location: str | None = None
    rows: frozenset[int] = frozenset()
    report: Report | None = None
    #: Why a report was refused (ReportError.reason), for an invalid one.
    reason: str | None = None


@dataclass(frozen=True)
class RackStatus:
    location: str
    #: confirmed (every row on exactly one reporting board), unknown (some row
    #: is not), or legacy (no board on 0.0.48 firmware places itself here).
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
    if board.entity_id is not None:
        return REPORTING
    if board.firmware is not None:
        return LEGACY if is_older(board.firmware, REPORTING_SINCE) else REPORTING
    return known.capability if known is not None else REPORTING


def _status(
    board: Board, known: Known | None, shapes: dict[str, RackShape]
) -> tuple[BoardStatus, Known]:
    capability = _capability(board, known)
    record = known or Known(board.key, board.name, capability)
    record = replace(record, name=board.name, capability=capability)
    base = BoardStatus(board.key, board.name, "", capability, record.location, record.rows)
    if capability == LEGACY:
        record = Known(board.key, board.name, LEGACY)
        return replace(base, status="legacy", location=None, rows=frozenset()), record
    if board.disabled:
        return replace(base, status="disabled"), record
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
        # its own location, but rows that cannot be trusted
        return (
            replace(base, status="wrong_dimensions", location=where, report=report),
            record,
        )
    record = replace(
        record,
        location=where,
        first_row=report.first_row,
        row_count=report.row_count,
        rack_rows=report.rack_rows,
        cols=report.cols,
    )
    status = replace(base, status="reporting", location=where, rows=record.rows, report=report)
    return status, record


def classify(
    boards: Iterable[Board], known: dict[str, Known], racks: Iterable[RackShape]
) -> Directory:
    """Every board's status, every rack's rows, the records, the issues."""
    shapes = {location_key(r.location): r for r in racks}
    out = Directory()
    present = set()
    for board in boards:
        present.add(board.key)
        status, record = _status(board, known.get(board.key), shapes)
        out.boards[board.key] = status
        out.known[board.key] = record
    for key, record in known.items():
        if key in present:
            continue
        out.known[key] = record
        if record.capability == REPORTING:
            out.boards[key] = BoardStatus(
                key, record.name, "missing", REPORTING, record.location, record.rows
            )
    for where, shape in shapes.items():
        out.racks[where] = _rack(where, shape, out)
    out.issues.update(_board_issues(out, shapes))
    return out


def _rack(where: str, shape: RackShape, out: Directory) -> RackStatus:
    members = [s for s in out.boards.values() if s.location == where]
    every_row = frozenset(range(shape.rows))
    if not members:
        # Nothing on 0.0.48 firmware places itself here: settle as before.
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
}


def _board_issues(out: Directory, shapes: dict[str, RackShape]) -> dict[str, dict[str, str]]:
    """Board issues; each names the same placeholders so every text renders."""
    issues = {}
    for status in out.boards.values():
        kind = _BOARD_ISSUES.get(status.status)
        if kind is None:
            continue
        report = status.report
        shape = shapes.get(status.location) if status.location is not None else None
        if report is not None:
            location = report.location
        elif shape is not None:
            location = shape.location
        else:
            location = status.location or UNKNOWN
        issues[f"{kind}_{status.key}"] = {
            "name": status.name,
            "location": location,
            "shape": f"{report.rack_rows} x {report.cols}" if report else UNKNOWN,
            "expected": f"{shape.rows} x {shape.cols}" if shape else UNKNOWN,
            "reason": status.reason or UNKNOWN,
            "rows": row_ranges(status.rows) if status.rows else UNKNOWN,
        }
    return issues
