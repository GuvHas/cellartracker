"""The shared power budget, without Home Assistant (power.py).

Figures checked by hand in the 0.0.47 design and re-checked in Gustav's
review: 1,316 LEDs, 1 mA standing each, 20 mA per channel at full.
"""

from __future__ import annotations

import pytest

from cellar_tracker.power import (
    Display,
    RackLoad,
    bin_first_led,
    effective_levels,
    load_rows,
    locator_rows,
    picture_of,
    picture_rows,
    row_leds,
    scale_channel,
    step_levels,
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


def lv(level, locate=100):
    return (level, locate, AMBIENT)


def amber(rack):
    return RackLoad(rack, "U" * rack.cells, 100, None, 100)


def dark(rack):
    return RackLoad(rack, "." * rack.cells, 100, None, 100)


def test_a_row_brightening_before_another_dims_is_counted():
    """Gustav's example: 1A dims while 1B brightens. The rack total stays
    the same, but row by row both can be bright at once."""
    top = RackLoad(RACK_1, halves("U", "."), 100, None, 100)
    bottom = RackLoad(RACK_1, halves(".", "U"), 100, None, 100)
    display = Display(top, lv(100))
    display.send_picture(bottom)
    new = load_rows(bottom, 100, AMBIENT)
    assert sum(display.rows()) > sum(new) + 7000
    display.settled()
    assert display.rows() == new


def test_a_picture_lands_with_its_levels_or_any_still_on_the_way():
    display = Display(dark(RACK_1), lv(100))
    display.send_picture(amber(RACK_1))
    # Sent with 100 % and nothing else on the way: 100 % only.
    assert sum(display.rows()) == pytest.approx(sum(load_rows(amber(RACK_1), 100, AMBIENT)))
    display.settled()
    display.send_levels(lv(10))
    display.send_picture(dark(RACK_1))
    display.send_levels(lv(50))
    # The amber picture may still show at 100 % (the dimming not landed yet)
    # and a set_levels(10) still on its way may land on the dark one.
    assert sum(display.rows()) == pytest.approx(sum(load_rows(amber(RACK_1), 100, AMBIENT)))
    assert (picture_of(dark(RACK_1)), lv(10)) in display.states
    display.settled()
    assert sum(display.rows()) == pytest.approx(sum(load_rows(dark(RACK_1), 50, AMBIENT)))


def test_a_transition_within_budget_goes_straight_to_the_target():
    loads = full_and_ambient()
    target = {"rack 1": lv(66), "rack 2": lv(16)}
    displays = {key: Display(load, target[key]) for key, load in loads.items()}
    assert step_levels(displays, loads, target, {}, 14.0) == (target, set())


def test_a_rack_brightening_while_the_other_dims_goes_in_two_steps():
    """Rack 1 Night -> Full while rack 2 is at Full: the first step only
    dims, and nothing brightens until the second."""
    loads = {"rack 1": amber(RACK_1), "rack 2": amber(RACK_2)}
    displays = {
        "rack 1": Display(loads["rack 1"], lv(10)),
        "rack 2": Display(loads["rack 2"], lv(100)),
    }
    levels = effective_levels(loads, AMBIENT, 14.0)
    target = {key: lv(level) for key, level in levels.items()}
    assert levels["rack 1"] > 10 and levels["rack 2"] < 100
    first, _ = step_levels(displays, loads, target, {}, 14.0)
    assert first["rack 1"][0] <= 10
    assert first["rack 2"][0] <= levels["rack 2"]
    for key in displays:
        displays[key].send_levels(first[key])
    assert sum(sum(d.rows()) for d in displays.values()) <= 14000


def test_a_new_picture_that_cannot_fit_yet_is_dimmed_or_waits():
    """Gustav's: rack 1 amber at 76 %, rack 2 dark, a white locator on rack 2:
    14.35 A if it landed while rack 1 still shows 76 %. It goes at a locator
    brightness that fits (or waits), and reaches its own once rack 1 dimmed."""
    loads = {"rack 1": amber(RACK_1), "rack 2": dark(RACK_2)}
    displays = {
        key: Display(load, lv(76 if key == "rack 1" else 100)) for key, load in loads.items()
    }
    located = RackLoad(RACK_2, "." * RACK_2.cells, 100, (0, 0), 100)
    loads["rack 2"] = located
    target = {"rack 1": lv(75), "rack 2": lv(100)}
    first, allowed = step_levels(displays, loads, target, {"rack 2": located}, 14.0)
    with_picture = "rack 2" in allowed
    assert first != target
    for key in displays:
        displays[key].send_levels(first[key])
    if with_picture:
        displays["rack 2"].send_picture(located)
    assert sum(sum(d.rows()) for d in displays.values()) <= 14000
    for display in displays.values():
        display.settled()
    pictures = {} if with_picture else {"rack 2": located}
    second, allowed = step_levels(displays, loads, target, pictures, 14.0)
    assert set(pictures) <= allowed


def test_racks_already_over_get_the_lowest_levels():
    loads = {"rack 1": amber(RACK_1), "rack 2": amber(RACK_2)}
    displays = {key: Display(load, lv(100)) for key, load in loads.items()}
    target = {key: lv(59) for key in loads}
    levels, allowed = step_levels(displays, loads, target, {}, 14.0)
    assert levels == {key: lv(1, 1) for key in loads}
    assert allowed == set()


def test_an_all_dark_picture_always_goes():
    """Gustav: a 1.5 A budget is below amber at 1 % (1.63 A); Lights off
    must still land, as it only lowers what the racks draw."""
    loads = {"rack 1": amber(RACK_1), "rack 2": amber(RACK_2)}
    displays = {key: Display(load, lv(1, 1)) for key, load in loads.items()}
    target = {key: lv(1) for key in loads}
    pictures = {"rack 1": dark(RACK_1), "rack 2": dark(RACK_2)}
    _, allowed = step_levels(displays, loads, target, pictures, 1.5)
    assert allowed == {"rack 1", "rack 2"}


def test_an_unknown_feed_end_costs_a_row_at_one_of_its_two_orientations():
    """Rack 2 is fed from bin 7, so its 5-LED bins are columns 3 and 6, not 2
    and 5. Not knowing the end, a row costs its dearer orientation (the most)
    or its cheaper one (the least), never each bin's worst separately: a full
    row is the same either way."""
    full = "U" * RACK_2.cells
    assert picture_rows(RACK_2, full, 100, AMBIENT) == pytest.approx(
        picture_rows(RACK_2, full, 100, AMBIENT, (7,) * 7)
    )
    assert picture_rows(RACK_2, full, 100, AMBIENT, least=True) == pytest.approx(
        picture_rows(RACK_2, full, 100, AMBIENT)
    )
    column_2 = "".join("U" if c == 1 else "." for _ in range(7) for c in range(7))
    fed_1 = picture_rows(RACK_2, column_2, 100, AMBIENT, (1,) * 7)
    fed_7 = picture_rows(RACK_2, column_2, 100, AMBIENT, (7,) * 7)
    assert fed_1 < fed_7  # 5 LEDs from bin 1, 6 from bin 7
    assert picture_rows(RACK_2, column_2, 100, AMBIENT) == pytest.approx(fed_7)
    assert picture_rows(RACK_2, column_2, 100, AMBIENT, least=True) == pytest.approx(fed_1)
