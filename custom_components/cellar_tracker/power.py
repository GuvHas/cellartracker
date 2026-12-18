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
``bin_first_led`` does - counted from the end DIN enters at (``din_column``;
rack 2 is fed from bin 7), the dearer of both ends when that is not known -
and the boards scale colours as their ``scale_colour`` does.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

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


#: Where DIN enters a row: its ``din_column`` (1, or the last column), or
#: None when it is not known.
Feed = int | None


def bin_led_counts(cols: int, col: int, feed: Feed) -> tuple[int, int]:
    """(least, most) LEDs logical column ``col`` owns on a row of ``cols``
    bins, as the boards' ``bin_first_led`` counts them: from the column DIN
    enters at, the column mirrored first when that is not 1. A bin is 5.7
    LEDs, so which bins get 5 depends on the feed end; not knowing it, the
    cheaper and the dearer of both."""
    plain = bin_leds(col)
    mirrored = bin_leds(cols - 1 - col)
    if feed is None:
        return min(plain, mirrored), max(plain, mirrored)
    count = plain if feed == 1 else mirrored
    return count, count


def _feed(feeds: Sequence[Feed] | None, row: int) -> Feed:
    return None if feeds is None else feeds[row]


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
    rack: Rack,
    grid: str,
    level: int,
    ambient: Sequence[int],
    feeds: Sequence[Feed] | None = None,
    *,
    least: bool = False,
) -> Rows:
    """mA per row for ``grid`` at ``level`` %, standing current included.

    ``feeds``: each row's feed end (None: none known, every row). A row whose
    feed is not known costs the dearer of its two orientations, or with
    ``least`` the cheaper one."""
    rows = []
    for r in range(rack.rows):
        feed = _feed(feeds, r)
        ends: tuple[int, ...] = (feed,) if feed is not None else (1, rack.cols)
        totals = [_row_ma(rack, grid, r, level, ambient, end) for end in ends]
        rows.append(min(totals) if least else max(totals))
    return tuple(rows)


def _row_ma(rack: Rack, grid: str, r: int, level: int, ambient: Sequence[int], feed: int) -> float:
    total = row_leds(rack) * IDLE_MA_PER_LED
    for c in range(rack.cols):
        index = r * rack.cols + c
        state = grid[index].upper() if index < len(grid) else "."
        colour = tuple(ambient) if state == "W" else PALETTE.get(state)
        if colour is not None:
            total += _colour_ma(colour, level, bin_led_counts(rack.cols, c, feed)[0])
    return total


def locator_rows(
    rack: Rack,
    cell: tuple[int, int],
    level: int,
    feeds: Sequence[Feed] | None = None,
    *,
    least: bool = False,
    colour: Sequence[int] = LOCATOR_COLOUR,
) -> Rows:
    """mA per row while ``cell`` is located: one bin lit, the rest dark."""
    rows = [row_leds(rack) * IDLE_MA_PER_LED] * rack.rows
    row, col = cell
    if 0 <= row < rack.rows and 0 <= col < rack.cols:
        leds = bin_led_counts(rack.cols, col, _feed(feeds, row))[0 if least else 1]
        rows[row] += _colour_ma(colour, level, leds)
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
    #: Each row's feed end, as its board's din_column (None: not known, so
    #: each row at its dearer orientation).
    feeds: tuple[Feed, ...] | None = None


def load_rows(load: RackLoad, level: int, ambient: Sequence[int]) -> Rows:
    grid = load.grid or "." * load.rack.cells
    rows = picture_rows(load.rack, grid, level, ambient, load.feeds)
    if load.locator is not None:
        rows = reserve(rows, locator_rows(load.rack, load.locator, load.locator_level, load.feeds))
    return rows


def least_budget_a(racks: Iterable[Rack], ambient: Sequence[int]) -> float:
    """The smallest budget every rack fits in whatever it shows, at 1 %.

    Every bin in its brightest colour at 1 % (a lit channel never rounds to
    dark), standing current included. Below it the racks can be over the
    budget with nothing left to dim.
    """
    total_ma = 0.0
    for rack in racks:
        total_ma += max(
            sum(picture_rows(rack, letter * rack.cells, 1, ambient)) for letter in "RUPANW"
        )
    return math.ceil(total_ma / 100) / 10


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


# --- What a rack's boards may be showing -------------------------------------

#: A rack's levels as sent to its boards: overview %, locator %, Ambient's colour.
Levels = tuple[int, int, tuple[int, int, int]]


def picture_of(load: RackLoad) -> tuple[object, ...]:
    """What a board shows of a load, whatever levels it was sent."""
    return (load.rack, load.grid, load.locator)


def shown_rows(load: RackLoad, levels: Levels) -> Rows:
    """mA per row of ``load`` at ``levels``.

    With a locator, the bin alone or the picture under it: the board brings
    the picture back by itself when the hold runs out.
    """
    level, locate, ambient = levels
    rows = picture_rows(load.rack, load.grid or "." * load.rack.cells, level, ambient)
    if load.locator is not None:
        rows = reserve(rows, locator_rows(load.rack, load.locator, locate))
    return rows


@dataclass
class Display:
    """Every picture-and-levels a rack's boards may show until they settle.

    A picture reaches a board in one call with the levels current when it is
    sent; but levels sent before it (set_levels) may still be on their way and
    land after it, and levels sent later land on whatever the board shows.
    So: a picture is costed with the levels sent since the rack last settled
    and the current ones; new levels with every picture it may show. Once the
    boards had time to take everything (``settled``), it shows the last.

    ``held``: the rack went under Manual control, which drops what was sent
    before it and not yet run (pictures and levels), so neither the last
    picture nor the last levels may have landed, on either of rack 1's
    boards. Until a picture is sent again every picture-and-level it may
    show stays reserved.
    """

    last: RackLoad
    levels: Levels
    states: dict[tuple[object, ...], tuple[RackLoad, Levels]] = field(default_factory=dict)
    in_flight: set[Levels] = field(default_factory=set)
    held: bool = False

    def __post_init__(self) -> None:
        if not self.states:
            self.states = {(picture_of(self.last), self.levels): (self.last, self.levels)}

    def copy(self) -> Display:
        return Display(self.last, self.levels, dict(self.states), set(self.in_flight), self.held)

    def send_levels(self, levels: Levels) -> None:
        if levels == self.levels:
            return
        for load, _ in list(self.states.values()):
            self.states[(picture_of(load), levels)] = (load, levels)
        self.in_flight.add(levels)
        self.levels = levels

    def send_picture(self, load: RackLoad) -> None:
        self.held = False
        if picture_of(load) == picture_of(self.last):
            self.last = load
            return
        for levels in self.in_flight | {self.levels}:
            self.states[(picture_of(load), levels)] = (load, levels)
        self.last = load

    def settled(self) -> None:
        self.in_flight = set()
        if self.held:
            # Under Manual control the automation sends a rack no levels, and
            # each of rack 1's boards may have got the last ones or not: every
            # picture-and-level it may show stays reserved, until a picture
            # (which carries its levels) is sent again.
            return
        self.states = {(picture_of(self.last), self.levels): (self.last, self.levels)}

    @property
    def unsettled(self) -> bool:
        # A held rack keeping several states has nothing left to settle.
        if self.in_flight:
            return True
        return not self.held and len(self.states) > 1

    def rows(self) -> Rows:
        return reserve(*(shown_rows(load, levels) for load, levels in self.states.values()))


def display_rows(display: Display, levels: Levels, picture: RackLoad | None = None) -> Rows:
    """The rack's reserved rows were ``levels`` sent now, with ``picture`` after them."""
    trial = display.copy()
    trial.send_levels(levels)
    if picture is not None:
        trial.send_picture(picture)
    return trial.rows()


def step_levels(
    displays: Mapping[str, Display],
    loads: Mapping[str, RackLoad],
    target: Mapping[str, Levels],
    pictures: Mapping[str, RackLoad],
    budget_a: float,
    *,
    lowest: bool = False,
) -> tuple[dict[str, Levels], set[str]]:
    """The levels to send now on the way to ``target``, and which of the new
    ``pictures`` (by rack, sent right after the levels) may go with them.

    ``target`` itself when that keeps every mix the boards may show within
    budget. Otherwise each rack at no more than it was sent and its target
    (locator brightness included), times the largest common factor that
    fits, with as many of the new pictures as fit; the others wait. When
    nothing fits, not even 1 % without any new picture (the racks are over
    already, or the budget is below what they draw), the lowest levels.

    A picture that adds nothing to its rack's reserved rows at those levels
    (an all-dark one, say) always goes: it can only lower what the boards
    draw, so Lights off works whatever the budget.

    ``lowest``: the racks settled and a picture still waits although the
    levels fit, because the levels the boards show now (a locator's, say)
    leave it no room. Go to the lowest levels, with what fits there: once
    those have settled the picture can go at them, and the rest follows.
    """
    budget = budget_a * 1000

    def cost(levels: Mapping[str, Levels], keys: Iterable[str]) -> float:
        chosen = set(keys)
        return sum(
            sum(display_rows(displays[k], levels[k], pictures[k] if k in chosen else None))
            for k in displays
        )

    def at(factor: float) -> dict[str, Levels]:
        out = {}
        for key, load in loads.items():
            level, locate, ambient = target[key]
            if load.fixed is None:
                now_level, now_locate, _ = displays[key].levels
                level = max(1, int(min(now_level, level) * factor + 1e-9))
                locate = max(1, int(min(now_locate, locate) * factor + 1e-9))
            out[key] = (level, locate, ambient)
        return out

    keys = sorted(pictures)
    if lowest:
        # Only worth it if a waiting picture fits at the lowest levels once
        # they have settled; otherwise dimming just to rise again loops.
        calm = {}
        for key, display in displays.items():
            calm[key] = display.copy()
            calm[key].send_levels(at(0.0)[key])
            calm[key].settled()
        fits_later = any(
            sum(
                sum(display_rows(calm[k], at(0.0)[k], pictures[k] if k == key else None))
                for k in calm
            )
            <= budget
            for key in keys
        )
        if not fits_later:
            return step_levels(displays, loads, target, pictures, budget_a)
    if len(keys) <= 4:
        subsets = [
            set(combo)
            for size in range(len(keys), -1, -1)
            for combo in itertools.combinations(keys, size)
        ]
    else:
        subsets = [set(keys), set()]
    levels: dict[str, Levels] = at(0.0)
    admitted: set[str] = set()
    for subset in subsets:
        if not lowest and cost(target, subset) <= budget:
            levels, admitted = dict(target), subset
            break
        if lowest and cost(at(0.0), subset) <= budget:
            levels, admitted = at(0.0), subset
            break
        if cost(at(0.0), subset) <= budget:

            def fits(factor: float, subset: set[str] = subset) -> bool:
                return cost(at(factor), subset) <= budget

            levels, admitted = at(_largest_factor(fits)), subset
            break
    for key in keys:
        if key not in admitted and display_rows(
            displays[key], levels[key], pictures[key]
        ) == display_rows(displays[key], levels[key]):
            admitted.add(key)
    return levels, admitted
