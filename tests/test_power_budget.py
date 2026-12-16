"""The shared power budget, without Home Assistant (power.py).

Figures checked by hand in the 0.0.47 design and re-checked in Gustav's
review: 1,316 LEDs, 1 mA standing each, 20 mA per channel at full.
"""

from __future__ import annotations

import pytest

from cellar_tracker.power import (
    RackLoad,
    bin_first_led,
    effective_levels,
    envelope,
    load_rows,
    locator_rows,
    picture_rows,
    row_leds,
    scale_channel,
    transition_levels,
)
from cellar_tracker.racks import parse_racks

RACK_1, RACK_2 = parse_racks("Rack 1: 14x13\nRack 2: 7x7")
AMBIENT = (255, 140, 40)


def amps(rows):
    return round(sum(rows) / 1000, 2)


def test_rows_have_as_many_leds_as_the_boards_drive():
    assert row_leds(RACK_1) == 74  # 518 per half of rack 1, over 7 rows
    assert row_leds(RACK_2) == 40  # 280 on rack 2
    assert [bin_first_led(k) for k in range(4)] == [0, 6, 11, 17]


def test_channels_scale_like_the_boards():
    assert scale_channel(255, 25) == 64
    assert scale_channel(140, 25) == 35
    assert scale_channel(40, 25) == 10
    assert scale_channel(3, 1) == 1  # lit stays lit
    assert scale_channel(0, 50) == 0


def test_a_dark_rack_draws_its_standing_current():
    assert amps(picture_rows(RACK_1, "." * RACK_1.cells, 100, AMBIENT)) == 1.04
    assert amps(picture_rows(RACK_2, "." * RACK_2.cells, 100, AMBIENT)) == 0.28


@pytest.mark.parametrize(
    ("rack", "grid", "level", "expected"),
    [
        (RACK_1, "U", 100, 17.69),  # Full, every bin amber
        (RACK_2, "W", 25, 2.67),  # Ambient at 25 %
        (RACK_1, "U", 66, 12.01),
        (RACK_2, "W", 16, 1.80),
        (RACK_1, "U", 67, 12.25),
    ],
)
def test_the_reviewed_figures(rack, grid, level, expected):
    assert amps(picture_rows(rack, grid * rack.cells, level, AMBIENT)) == expected


def full_and_ambient():
    return {
        "rack 1": RackLoad(RACK_1, "U" * RACK_1.cells, 100, None, 100),
        "rack 2": RackLoad(RACK_2, "W" * RACK_2.cells, 25, None, 100),
    }


def test_one_common_factor_brings_full_and_ambient_within_14_a():
    levels = effective_levels(full_and_ambient(), AMBIENT, 14.0)
    assert levels == {"rack 1": 66, "rack 2": 16}
    rows = [load_rows(load, levels[key], AMBIENT) for key, load in full_and_ambient().items()]
    assert round(sum(sum(r) for r in rows) / 1000, 2) == 13.80


def test_racks_within_budget_keep_what_was_asked():
    loads = {
        "rack 1": RackLoad(RACK_1, "R" * RACK_1.cells, 50, None, 100),
        "rack 2": RackLoad(RACK_2, "N" * RACK_2.cells, 80, None, 100),
    }
    assert effective_levels(loads, AMBIENT, 14.0) == {"rack 1": 50, "rack 2": 80}


def test_a_budget_too_small_still_leaves_every_rack_lit_at_1():
    assert set(effective_levels(full_and_ambient(), AMBIENT, 1.0).values()) == {1}


def test_a_rack_under_manual_control_keeps_its_level_and_counts():
    loads = full_and_ambient()
    loads["rack 1"] = RackLoad(RACK_1, "U" * RACK_1.cells, 100, None, 100, fixed=100)
    levels = effective_levels(loads, AMBIENT, 14.0)
    assert levels["rack 1"] == 100
    assert levels["rack 2"] == 1  # all that is left


def test_a_locator_reserves_the_picture_it_goes_back_to():
    """The board ends a timed locator by itself: its picture must already fit."""
    located = RackLoad(RACK_1, "U" * RACK_1.cells, 100, (3, 4), 100)
    rows = load_rows(located, 100, AMBIENT)
    assert rows == picture_rows(RACK_1, "U" * RACK_1.cells, 100, AMBIENT)
    # And a bright locator over a dark picture reserves the locator.
    dark = RackLoad(RACK_1, "." * RACK_1.cells, 100, (3, 4), 100)
    assert load_rows(dark, 100, AMBIENT) == locator_rows(RACK_1, (3, 4), 100)


def test_a_locator_does_not_free_capacity_for_the_other_rack():
    plain = full_and_ambient()
    located = dict(plain)
    located["rack 1"] = RackLoad(RACK_1, "U" * RACK_1.cells, 100, (0, 0), 100)
    assert effective_levels(located, AMBIENT, 14.0) == effective_levels(plain, AMBIENT, 14.0)


def test_both_locators_ending_together_are_already_budgeted():
    loads = {
        "rack 1": RackLoad(RACK_1, "U" * RACK_1.cells, 100, (0, 0), 100),
        "rack 2": RackLoad(RACK_2, "U" * RACK_2.cells, 100, (0, 0), 100),
    }
    levels = effective_levels(loads, AMBIENT, 14.0)
    returned = [
        picture_rows(load.rack, load.grid, levels[key], AMBIENT) for key, load in loads.items()
    ]
    assert sum(sum(r) for r in returned) <= 14000


# --- Transitions --------------------------------------------------------------


def halves(top, bottom):
    """Rack 1 as its two boards: rows A-G (1A) and H-N (1B), each one colour."""
    return top * (7 * 13) + bottom * (7 * 13)


def test_a_row_brightening_before_another_dims_is_counted():
    """Gustav's example: 1A dims while 1B brightens. The rack total stays
    the same, but row by row both can be bright at once."""
    old = {"rack 1": picture_rows(RACK_1, halves("U", "."), 100, AMBIENT)}
    new = {"rack 1": picture_rows(RACK_1, halves(".", "U"), 100, AMBIENT)}
    assert sum(old["rack 1"]) == pytest.approx(sum(new["rack 1"]))
    assert envelope(old, new) > sum(new["rack 1"]) + 7000


def test_a_transition_within_budget_goes_straight_to_the_target():
    loads = full_and_ambient()
    target = {"rack 1": 66, "rack 2": 16}
    shown = {key: load_rows(load, target[key], AMBIENT) for key, load in loads.items()}
    assert transition_levels(loads, target, target, shown, AMBIENT, 14.0) == target


def test_a_rack_brightening_while_the_other_dims_goes_in_two_steps():
    """Rack 1 Night -> Full while rack 2 is at Full: the first step only
    dims, and nothing brightens until the second."""
    loads = {
        "rack 1": RackLoad(RACK_1, "U" * RACK_1.cells, 100, None, 100),
        "rack 2": RackLoad(RACK_2, "U" * RACK_2.cells, 100, None, 100),
    }
    sent = {"rack 1": 10, "rack 2": 100}
    shown = {key: load_rows(load, sent[key], AMBIENT) for key, load in loads.items()}
    target = effective_levels(loads, AMBIENT, 14.0)
    assert target["rack 1"] > 10 and target["rack 2"] < 100
    first = transition_levels(loads, target, sent, shown, AMBIENT, 14.0)
    assert first["rack 1"] <= 10
    assert first["rack 2"] <= target["rack 2"]
    rows = {key: load_rows(load, first[key], AMBIENT) for key, load in loads.items()}
    assert envelope(shown, rows) <= 14000


def test_a_brighter_picture_at_the_same_level_is_stepped_too():
    """An overview coming back after a highlight, while the other rack is lit."""
    loads = {
        "rack 1": RackLoad(RACK_1, "U" * RACK_1.cells, 100, None, 100),
        "rack 2": RackLoad(RACK_2, "U" * RACK_2.cells, 100, None, 100),
    }
    shown = {
        "rack 1": picture_rows(RACK_1, "." * RACK_1.cells, 100, AMBIENT),
        "rack 2": picture_rows(RACK_2, "U" * RACK_2.cells, 100, AMBIENT),
    }
    sent = {"rack 1": 100, "rack 2": 100}
    target = effective_levels(loads, AMBIENT, 14.0)
    first = transition_levels(loads, target, sent, shown, AMBIENT, 14.0)
    rows = {key: load_rows(load, first[key], AMBIENT) for key, load in loads.items()}
    assert envelope(shown, rows) <= 14000


def test_levels_alone_cannot_brighten_the_picture_a_board_still_holds():
    """Codex, PR #58: both racks full of amber fit at about 59 %. Turned off,
    the target is 100 %, but set_levels may reach a board before the dark
    picture does, and would light the old picture at 100 %."""
    lit = {
        "rack 1": RackLoad(RACK_1, "U" * RACK_1.cells, 100, None, 100),
        "rack 2": RackLoad(RACK_2, "U" * RACK_2.cells, 100, None, 100),
    }
    sent = effective_levels(lit, AMBIENT, 14.0)
    shown = {key: load_rows(load, sent[key], AMBIENT) for key, load in lit.items()}
    dark = {
        key: RackLoad(load.rack, "." * load.rack.cells, 100, None, 100) for key, load in lit.items()
    }
    target = effective_levels(dark, AMBIENT, 14.0)
    assert target == {"rack 1": 100, "rack 2": 100}
    retained = {key: [load] for key, load in lit.items()}
    first = transition_levels(dark, target, sent, shown, AMBIENT, 14.0, retained=retained)
    held = {key: load_rows(load, first[key], AMBIENT) for key, load in lit.items()}
    assert sum(sum(rows) for rows in held.values()) <= 14000
    assert first == sent
    # Once the dark picture is what the boards hold, nothing stops 100 %.
    settled = {key: [load] for key, load in dark.items()}
    again = transition_levels(dark, target, first, shown, AMBIENT, 14.0, retained=settled)
    assert again == target
