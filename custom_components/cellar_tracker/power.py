"""What the LED racks draw, estimated, and the brightness that keeps it in budget.

The supply (a Mean Well XLG-200-12, 16 A) feeds three boards and 21 strands
that Home Assistant updates one call at a time. This module answers, without
Home Assistant:

* What would a rack draw showing this picture at this level? Per row, since
  every row is its own strand and refreshes on its own.
* How far must every automatic rack be dimmed, by one common factor, so that
  everything together stays within the budget?
* Can the racks go from what they show now to that, one board or one row at
  a time in any order, without the total passing the budget on the way?

It is an estimate, from the same numbers as the boards' own per-strand
current limit: 1 mA standing per LED, and 20 mA for each colour channel at
full (an upper bound; see HARDWARE.md "Current limit"). It does not replace
measuring a strand, the fuses or the boards' limits.

The rows are the rack's own: a bin is ``BIN_WIDTH_MM`` of strip at
``STRIP_DENSITY`` LEDs a metre, split between bins exactly as the boards'
``bin_first_led`` does, and the boards scale colours as their
``scale_colour`` does.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from .racks import Rack

# As the example nodes' substitutions.
BIN_WIDTH_MM = 95
STRIP_DENSITY = 60
IDLE_MA_PER_LED = 1.0
MA_PER_FULL_CHANNEL = 20.0

# The boards' palette, as their substitutions (colour_ready and the rest).
PALETTE: dict[str, tuple[int, int, int]] = {
    "R": (0, 110, 0),
    "U": (150, 55, 0),
    "P": (140, 0, 0),
    "A": (0, 45, 120),
    "N": (35, 35, 35),
}
# A located bin is lit in a colour the caller may choose: costed as white.
LOCATOR_COLOUR = (255, 255, 255)

DEFAULT_BUDGET_A = 14.0
MIN_BUDGET_A = 1.0
MAX_BUDGET_A = 16.0

Rows = tuple[float, ...]


def bin_first_led(k: int) -> int:
    """The first LED of bin ``k`` along a row, as the boards count them."""
    return (2 * k * BIN_WIDTH_MM * STRIP_DENSITY + 999) // 2000


def bin_leds(col: int) -> int:
    return bin_first_led(col + 1) - bin_first_led(col)


def row_leds(rack: Rack) -> int:
    return bin_first_led(rack.cols)


def scale_channel(value: int, level: int) -> int:
    """One channel at ``level`` %, as the boards' scale_colour: lit stays lit."""
    at = min(100, max(1, level))
    if value == 0:
        return 0
    return max(1, (value * at + 50) // 100)


def _colour_ma(colour: Sequence[int], level: int, leds: int) -> float:
    lit = sum(scale_channel(int(c), level) for c in colour)
    return leds * MA_PER_FULL_CHANNEL * lit / 255


def picture_rows(
    rack: Rack, grid: str, level: int, ambient: Sequence[int]
) -> Rows:
    """mA per row for ``grid`` at ``level`` %, standing current included."""
    rows = []
    for r in range(rack.rows):
        total = row_leds(rack) * IDLE_MA_PER_LED
        for c in range(rack.cols):
            state = grid[r * rack.cols + c].upper() if r * rack.cols + c < len(grid) else "."
            colour = tuple(ambient) if state == "W" else PALETTE.get(state)
            if colour is not None:
                total += _colour_ma(colour, level, bin_leds(c))
        rows.append(total)
    return tuple(rows)


def locator_rows(rack: Rack, cell: tuple[int, int], level: int) -> Rows:
    """mA per row while ``cell`` is located: one bin lit, the rest dark."""
    rows = [row_leds(rack) * IDLE_MA_PER_LED] * rack.rows
    row, col = cell
    if 0 <= row < rack.rows and 0 <= col < rack.cols:
        rows[row] += _colour_ma(LOCATOR_COLOUR, level, bin_leds(col))
    return tuple(rows)


def reserve(*estimates: Rows) -> Rows:
    """Row by row, the most any of the estimates draws.

    While a locator runs, the board can go back to the picture under it by
    itself when the hold runs out, so both are reserved, not the locator's
    small draw alone.
    """
    return tuple(max(values) for values in zip(*estimates, strict=True))


def total(rows_by_rack: Iterable[Rows]) -> float:
    return sum(sum(rows) for rows in rows_by_rack)


def envelope(old: Mapping[str, Rows], new: Mapping[str, Rows]) -> float:
    """The most the racks can draw on the way from ``old`` to ``new``.

    Each row takes whichever is more, its old or its new current: the boards
    and the strands on them change one at a time, in any order, so a row that
    brightens may do so before another dims.
    """
    out = 0.0
    for key, rows in new.items():
        before = old.get(key)
        # Rows for another shape of rack are not what the boards show now.
        if before is None or len(before) != len(rows):
            out += sum(rows)
        else:
            out += sum(reserve(before, rows))
    return out


@dataclass(frozen=True)
class RackLoad:
    """What a rack is asked to show, for the estimate.

    ``grid`` None is a rack with no picture yet (before the first sync):
    costed as dark. ``locator`` is the located bin, if any. ``fixed`` racks
    (under Manual control) keep the level they had and are not dimmed.
    """

    rack: Rack
    grid: str | None
    requested: int
    locator: tuple[int, int] | None
    locator_level: int
    fixed: int | None = None


def load_rows(load: RackLoad, level: int, ambient: Sequence[int]) -> Rows:
    grid = load.grid or "." * load.rack.cells
    rows = picture_rows(load.rack, grid, level, ambient)
    if load.locator is not None:
        rows = reserve(rows, locator_rows(load.rack, load.locator, load.locator_level))
    return rows


def _levels_at(loads: Mapping[str, RackLoad], factor: float) -> dict[str, int]:
    return {
        key: load.fixed
        if load.fixed is not None
        else max(1, min(load.requested, int(load.requested * factor + 1e-9)))
        for key, load in loads.items()
    }


def _rows_at(
    loads: Mapping[str, RackLoad], levels: Mapping[str, int], ambient: Sequence[int]
) -> dict[str, Rows]:
    return {key: load_rows(load, levels[key], ambient) for key, load in loads.items()}


def held_rows(
    loads: Mapping[str, RackLoad],
    retained: Mapping[str, Sequence[RackLoad]] | None,
    levels: Mapping[str, int],
    ambient: Sequence[int],
) -> dict[str, Rows]:
    """Each rack's rows at ``levels``, on its new picture or any it may still hold.

    A retained picture for another shape of rack (the rack line changed) is
    not one the boards can show now, and is left out.
    """
    out = {}
    for key, load in loads.items():
        rows = load_rows(load, levels[key], ambient)
        for old in () if retained is None else retained.get(key, ()):
            if old.rack == load.rack and shown_alike(old) != shown_alike(load):
                rows = reserve(rows, load_rows(old, levels[key], ambient))
        out[key] = rows
    return out


def shown_alike(load: RackLoad) -> tuple[object, ...]:
    """What a board shows of a load, whatever level it was asked for."""
    return (load.rack, load.grid, load.locator, load.locator_level)


def _largest_factor(fits: Callable[[float], bool], steps: int = 20) -> float:
    """The largest factor in [0, 1] that ``fits``, which only gets harder as it grows."""
    if fits(1.0):
        return 1.0
    low, high = 0.0, 1.0
    for _ in range(steps):
        middle = (low + high) / 2
        if fits(middle):
            low = middle
        else:
            high = middle
    return low


def effective_levels(
    loads: Mapping[str, RackLoad], ambient: Sequence[int], budget_a: float
) -> dict[str, int]:
    """Each rack's level after one common factor brings the total within budget.

    Racks under Manual control keep theirs and count against the budget.
    Never below 1 %: a budget too small even for that is shown as limited,
    not turned into dark racks.
    """
    budget = budget_a * 1000
    factor = _largest_factor(
        lambda f: total(_rows_at(loads, _levels_at(loads, f), ambient).values()) <= budget
    )
    return _levels_at(loads, factor)


def transition_levels(
    loads: Mapping[str, RackLoad],
    target: Mapping[str, int],
    sent: Mapping[str, int],
    shown: Mapping[str, Rows],
    ambient: Sequence[int],
    budget_a: float,
    retained: Mapping[str, Sequence[RackLoad]] | None = None,
) -> dict[str, int]:
    """The levels to send now on the way from ``shown`` to ``target``.

    ``sent`` is each rack's level as last sent, ``shown`` what its rows were
    estimated to draw then. ``retained`` are, by rack, the pictures and
    locators the boards may still hold: new levels can reach a board before
    its new picture does, so every step is costed on all of them and the new
    one, row by row (``held_rows``).

    ``target`` itself when the way there stays within budget row by row.
    Otherwise a first step: every rack at no more than it shows now or its
    target, lower still if a new picture needs it, so that this step's way
    stays within budget. The caller sends the rest after the boards had time
    to dim, and works it out again then.
    """
    budget = budget_a * 1000

    def rows(levels: Mapping[str, int]) -> dict[str, Rows]:
        return held_rows(loads, retained, levels, ambient)

    if envelope(shown, rows(target)) <= budget:
        return dict(target)

    def step(factor: float) -> dict[str, int]:
        return {
            key: load.fixed
            if load.fixed is not None
            else max(1, int(min(sent.get(key, target[key]), target[key]) * factor + 1e-9))
            for key, load in loads.items()
        }

    factor = _largest_factor(
        lambda f: envelope(shown, rows(step(f))) <= budget
    )
    return step(factor)

