"""The Display state report a rack board publishes (0.0.48), and its picture fingerprint.

A board on 0.0.48 firmware has one diagnostic text sensor, *Display state*,
that it publishes whenever what it holds changes::

    v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|
    e3.1849302211|h1300.1  (one line)

protocol version | rack Location | first row.row count.rack rows.columns |
boot id | report counter | last accepted picture.levels sequence (this
session) | picture fingerprint | overview %.locator %.Ambient r.g.b |
Manual control | unsequenced (legacy) actions taken.sequenced commands
refused, this boot | the challenge of the last probe this boot answered (0
for none) | the board's current session and the nonce of the open that made
it (0.0 before the first open) | the firmware's per-strand current limit
(mA).the column DIN enters each row at.

docs/board-protocol.md is the full specification.

The picture fingerprint is CRC-32/ISO-HDLC (zlib's ``crc32``) over
``<grid>|<bin or ->|<r>.<g>.<b>|<locator id>``: the grid upper case and
whole (``-`` for the empty picture a board boots with), and the located bin
with the colour the board draws and the identity of the command that lit
it: ``<session>.<pseq>`` for a ``locate_v2`` (sequence numbers restart in
every session, so the session is part of it), ``0`` for a legacy
``light_bin`` or no locator. The boards compute the same in C++ (``report_crc32`` in the
node YAML); tests/board_report_vectors.txt holds the vectors both are tested
against.

Pure: no Home Assistant imports, so the board model in the tests and the
integration decode reports the same way.
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass

from .power import IDLE_MA_PER_LED, bin_first_led

PROTOCOL = 1
#: The picture a board holds after it boots, before anything is sent.
BOOT_PICTURE = "-"
#: Longest rack Location a report may carry.
MAX_LOCATION = 32
#: Highest sequence number: ESPHome action ints are signed 32-bit.
MAX_SEQ = 2**31 - 1
#: Highest strand current limit a report may carry (mA).
MAX_STRAND_MA = 65535

#: A located bin as fingerprinted: bin id, the colour drawn, and the session
#: and pseq of the locate command that lit it (0, 0 for a legacy light_bin).
Located = tuple[str, tuple[int, int, int], int, int]

_HEX8 = re.compile(r"[0-9a-f]{8}")
_UINT = re.compile(r"0|[1-9][0-9]{0,9}")


class ReportError(ValueError):
    """A report that cannot be trusted; ``reason`` names the field."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class Report:
    location: str
    first_row: int
    row_count: int
    rack_rows: int
    cols: int
    boot: int
    counter: int
    pseq: int
    lseq: int
    picture: int
    level: int
    locate: int
    ambient: tuple[int, int, int]
    manual: bool
    legacy: int = 0
    refused: int = 0
    probe: int = 0
    #: The board's current session (0: none opened this boot) and the nonce
    #: of the open_v2 that made it (0 with no session).
    session: int = 0
    session_nonce: int = 0
    #: The firmware's strand_max_current_ma and din_column (h field). 0: not
    #: set, which no valid report carries (format_report refuses it).
    strand_ma: int = 0
    din_column: int = 0


def crc32(text: str) -> int:
    """CRC-32/ISO-HDLC of ASCII ``text``."""
    return zlib.crc32(text.encode("ascii")) & 0xFFFFFFFF


def locate_colour(
    requested: tuple[int, int, int], default: tuple[int, int, int]
) -> tuple[int, int, int]:
    """The colour a board draws a locator in: the firmware's locate_colour.

    Each channel clamped to 0-255; all three 0 is the board's configured
    colour (``colour_locate``).
    """
    lit = tuple(max(0, min(255, int(v))) for v in requested)
    if not any(lit):
        return default
    return (lit[0], lit[1], lit[2])


def fingerprint_text(grid: str, located: Located | None) -> str:
    """The text a picture's fingerprint is the CRC of."""
    picture = grid.upper()
    if located is None:
        return f"{picture}|-|0.0.0|0"
    bin_id, (r, g, b), session, pseq = located
    ident = f"{session}.{pseq}" if pseq else "0"
    return f"{picture}|{bin_id.upper()}|{r}.{g}.{b}|{ident}"


def fingerprint(grid: str, located: Located | None) -> int:
    """The picture fingerprint a board holding ``grid`` and ``located`` reports."""
    return crc32(fingerprint_text(grid, located))


def _uint(text: str, reason: str, low: int = 0, high: int = 0xFFFFFFFF) -> int:
    if not _UINT.fullmatch(text):
        raise ReportError(reason, text)
    value = int(text)
    if not low <= value <= high:
        raise ReportError(reason, text)
    return value


def _ints(text: str, count: int, reason: str) -> list[str]:
    parts = text.split(".")
    if len(parts) != count:
        raise ReportError(reason, text)
    return parts


def _prefixed(field: str, prefix: str, reason: str) -> str:
    if not field.startswith(prefix):
        raise ReportError(reason, field)
    return field[len(prefix) :]


def _location_ok(location: str) -> bool:
    return (
        0 < len(location) <= MAX_LOCATION
        and "|" not in location
        and all(" " <= ch <= "~" for ch in location)
        and location == location.strip()
    )


def parse_report(text: str | None) -> Report:
    """Decode a Display state report; ReportError says which field is wrong."""
    if not isinstance(text, str):
        raise ReportError("fields")
    fields = text.split("|")
    if len(fields) != 13:
        raise ReportError("fields", str(len(fields)))
    (
        version, location, shape, boot, counter, seq, picture, levels, manual, extra, probe,
        opened, hardware,
    ) = fields  # fmt: skip
    if version != f"v{PROTOCOL}":
        raise ReportError("version", version)
    if not _location_ok(location):
        raise ReportError("location", location)
    first, rows, rack_rows, cols = (_uint(part, "rows", 0, 255) for part in _ints(shape, 4, "rows"))
    if rows < 1 or rack_rows < 1 or cols < 1 or first + rows > rack_rows:
        raise ReportError("rows", shape)
    boot_hex = _prefixed(boot, "b", "boot")
    if not _HEX8.fullmatch(boot_hex) or int(boot_hex, 16) == 0:
        raise ReportError("boot", boot)
    count = _uint(_prefixed(counter, "s", "counter"), "counter")
    sequences = _ints(_prefixed(seq, "c", "sequence"), 2, "sequence")
    pseq, lseq = (_uint(part, "sequence", 0, MAX_SEQ) for part in sequences)
    crc_hex = _prefixed(picture, "p", "picture")
    if not _HEX8.fullmatch(crc_hex):
        raise ReportError("picture", picture)
    parts = _ints(_prefixed(levels, "l", "levels"), 5, "levels")
    level = _uint(parts[0], "levels", 1, 100)
    locate = _uint(parts[1], "levels", 1, 100)
    ambient = tuple(_uint(part, "levels", 0, 255) for part in parts[2:])
    if not any(ambient):
        raise ReportError("levels", levels)
    if manual not in ("m0", "m1"):
        raise ReportError("manual", manual)
    legacy, refused = (
        _uint(part, "unsequenced")
        for part in _ints(_prefixed(extra, "x", "unsequenced"), 2, "unsequenced")
    )
    challenge = _uint(_prefixed(probe, "q", "probe"), "probe", 0, MAX_SEQ)
    session_text, nonce_text = _ints(_prefixed(opened, "e", "session"), 2, "session")
    session = _uint(session_text, "session")
    session_nonce = _uint(nonce_text, "session", 0, MAX_SEQ)
    if (session == 0) != (session_nonce == 0):
        raise ReportError("session", opened)  # no session has no nonce, and back
    strand_ma, din_column = _hardware(hardware, cols)
    return Report(
        location=location,
        first_row=first,
        row_count=rows,
        rack_rows=rack_rows,
        cols=cols,
        boot=int(boot_hex, 16),
        counter=count,
        pseq=pseq,
        lseq=lseq,
        picture=int(crc_hex, 16),
        level=level,
        locate=locate,
        ambient=(ambient[0], ambient[1], ambient[2]),
        manual=manual == "m1",
        legacy=legacy,
        refused=refused,
        probe=challenge,
        session=session,
        session_nonce=session_nonce,
        strand_ma=strand_ma,
        din_column=din_column,
    )


def hardware_ok(strand_ma: object, din_column: object, cols: int) -> bool:
    """A strand limit and feed column a board can have: the limit an int from
    the row's standing current (1 mA per LED, which no limit cuts) to
    MAX_STRAND_MA, DIN entering at either end of the row (column 1 or the
    last). The one rule for reports and stored records alike."""
    if not all(type(v) is int for v in (strand_ma, din_column, cols)):
        return False
    assert isinstance(strand_ma, int) and isinstance(din_column, int)
    standing = bin_first_led(cols) * IDLE_MA_PER_LED
    return standing <= strand_ma <= MAX_STRAND_MA and din_column in (1, cols)


def _hardware(field: str, cols: int) -> tuple[int, int]:
    strand_text, din_text = _ints(_prefixed(field, "h", "hardware"), 2, "hardware")
    strand_ma = _uint(strand_text, "hardware", 1, MAX_STRAND_MA)
    din_column = _uint(din_text, "hardware", 1, cols)
    if not hardware_ok(strand_ma, din_column, cols):
        raise ReportError("hardware", field)
    return strand_ma, din_column


def format_report(report: Report) -> str:
    """The report as a board publishes it (the inverse of parse_report)."""
    if not _location_ok(report.location):
        raise ReportError("location", report.location)
    if not hardware_ok(report.strand_ma, report.din_column, report.cols):
        raise ReportError("hardware", f"{report.strand_ma}.{report.din_column}")
    r, g, b = report.ambient
    return (
        f"v{PROTOCOL}|{report.location}"
        f"|{report.first_row}.{report.row_count}.{report.rack_rows}.{report.cols}"
        f"|b{report.boot:08x}|s{report.counter}|c{report.pseq}.{report.lseq}"
        f"|p{report.picture:08x}|l{report.level}.{report.locate}.{r}.{g}.{b}"
        f"|m{1 if report.manual else 0}|x{report.legacy}.{report.refused}"
        f"|q{report.probe}|e{report.session}.{report.session_nonce}"
        f"|h{report.strand_ma}.{report.din_column}"
    )
