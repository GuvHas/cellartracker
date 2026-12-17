"""The rack LED examples must keep telling the same story as the sensors.

``examples/`` ships two wine racks lit from this integration: a full
rectangle of 14 rows by 13 columns (182 bins), and a plain 7 x 7 beside it.
The big rack is two ESPHome nodes - one Lightish E8-WiFi Plus for rows A-G,
one for rows H-N - and
the 7 x 7 is a third. Each owns pixels and knows nothing about wine; two Home
Assistant blueprints, used once per rack, hand each node the integration's
per-rack grid sensor and drive its locator.

That grid, built in ``racks.py``, is a third implementation of the
drinking-window rule, after ``cellar_data.py`` and ``cellar.html``, so the
reasoning in
``test_dashboard_agrees_with_sensors.py`` applies here too: run it over one
cellar beside the definition and compare. A rack painting a bottle red while
the sensor counts it as ready is the integration contradicting itself in the
room where you are choosing what to open.

The rest of the file checks the two halves of the example against each other,
and the wiring against the shape of the rack. The strips run horizontally along
the back of the rack - one strand per bin row - because a strip holder anywhere
else covers a bin's opening. Both racks are rectangles, so every row is one
unbroken strand, and this file asserts that the row table describes exactly
that.
"""

from __future__ import annotations

import math
import pathlib
import re
from urllib.parse import quote

import pytest
import yaml

from cellar_tracker.cellar_data import _drink_window_counts
from cellar_tracker.racks import AMBIENT, STATES, bottles_off_rack, parse_racks, rack_grid

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"
NODE1A_FILE = EXAMPLES / "esphome" / "winerack1aled.yaml"
NODE1B_FILE = EXAMPLES / "esphome" / "winerack1bled.yaml"
NODE2_FILE = EXAMPLES / "esphome" / "winerack2led.yaml"
BLUEPRINTS = REPO_ROOT / "blueprints"
PAINT_FILE = BLUEPRINTS / "automation" / "cellar_tracker" / "wine_rack_paint.yaml"
CONTROLS_FILE = BLUEPRINTS / "script" / "cellar_tracker" / "wine_rack_controls.yaml"
WAKE_FILE = BLUEPRINTS / "automation" / "cellar_tracker" / "wine_rack_wake.yaml"
README_FILE = REPO_ROOT / "README.md"

YEAR = 2026
RACK1_LOCATION = "Wine Rack 1"
RACK2_LOCATION = "Wine Rack 2"

# The rack as rebuilt in 2026-11: A1 to N13, 14 rows of 13, every row the full
# width. It was a U until that section was filled in.
RACK1_ROWS = 14
RACK1_SHAPE = frozenset((r, c) for r in range(RACK1_ROWS) for c in range(13))
RACK2_SHAPE = frozenset((r, c) for r in range(7) for c in range(7))

# Deliberately awkward, and the same shape as the dashboard's fixture: both
# bounds, one bound, neither, the boundary years on each side, an inverted
# window and a year that is not one.
WINDOWS = [
    ("2020", "2030"),
    ("2010", "2015"),
    ("2030", "2040"),
    ("", ""),
    (str(YEAR), "2030"),
    ("2010", str(YEAR)),
    ("2010", str(YEAR - 1)),
    ("2020", ""),
    ("", "2030"),
    ("", "2010"),
    ("2030", "2020"),
    ("not a year", "2030"),
]


class _ExampleLoader(yaml.SafeLoader):
    """Read the example YAML without resolving the tags a live system would.

    ``!secret`` and ``!lambda`` mean something to ESPHome and to Home Assistant
    and nothing here; keeping their argument as text is enough to check the
    structure around them.
    """


for _tag in ("!secret", "!lambda", "!include", "!input"):
    _ExampleLoader.add_constructor(_tag, lambda loader, node: loader.construct_scalar(node))


def _load(path: pathlib.Path) -> dict:
    return yaml.load(path.read_text(), Loader=_ExampleLoader)


NODE1A = _load(NODE1A_FILE)
NODE1B = _load(NODE1B_FILE)
NODE2 = _load(NODE2_FILE)
#: Rack 1's two halves carry the same rack - the same table, the same envelope,
#: the same actions - so anything about the rack as a whole reads NODE1, and
#: test_the_two_halves_of_rack_one_are_one_rack holds 1B to it.
NODE1 = NODE1A
RACK1_HALVES = (NODE1A, NODE1B)
PAINT = _load(PAINT_FILE)
CONTROLS = _load(CONTROLS_FILE)
WAKE = _load(WAKE_FILE)
BLUEPRINT_FILES = (PAINT_FILE, CONTROLS_FILE, WAKE_FILE)
NODES = {node["substitutions"]["device_name"]: node for node in (NODE1A, NODE1B, NODE2)}

# The rack lines the README tells you to type into the options, read the way
# the options flow reads them. Tested here so the instructions and the nodes
# cannot drift apart.
RACK_LINES = re.findall(r"^(Wine Rack \d+: .+)$", README_FILE.read_text(), re.MULTILINE)
RACK1, RACK2 = parse_racks("\n".join(RACK_LINES))


def subs(node: dict, key: str) -> int:
    return int(node["substitutions"][key])


def resolve(node: dict, value: object) -> str:
    """Expand a ``${name}`` substitution the way ESPHome would.

    The example files keep their geometry in ``substitutions:`` so one number
    is not written in six places; a plain YAML load hands those back as the
    literal ``${tall_strand}``.
    """
    text = str(value)
    m = re.fullmatch(r"\$\{(\w+)\}", text.strip())
    return node["substitutions"][m.group(1)] if m else text


# --------------------------------------------------------------------------
# What the integration's grid sensors hold for a cellar
# --------------------------------------------------------------------------
def bottle(bin_id: str, begin: str = "", end: str = "", location: str = RACK1_LOCATION) -> dict:
    return {
        "Bin": bin_id,
        "Location": location,
        "BeginConsume": begin,
        "EndConsume": end,
        "Wine": f"Wine in {bin_id}",
    }


def render(rack, bottles: list[dict]) -> str:
    """What the rack's grid sensor would hold for this cellar."""
    return rack_grid(bottles, rack, YEAR)


def grid(bottles: list[dict]) -> str:
    return render(RACK1, bottles)


def cell(rendered: str, bin_id: str, cols: int = 13) -> str:
    row = ord(bin_id[0].upper()) - ord("A")
    column = int(bin_id[1:])
    return rendered[row * cols + column - 1]


def one_bottle_per_bin() -> list[dict]:
    """The fixture, spread one to a bin so no bin has to choose between two.

    Placed only in bins the rack actually has, so the counts it produces are
    the counts the rack can show.
    """
    slots = sorted(RACK1_SHAPE)[: len(WINDOWS)]
    return [
        bottle(f"{chr(ord('A') + r)}{c + 1}", begin, end)
        for (r, c), (begin, end) in zip(slots, WINDOWS, strict=True)
    ]


# --------------------------------------------------------------------------
# The rack and the sensors must count alike
# --------------------------------------------------------------------------
def test_ready_to_drink_agrees_with_the_sensor():
    """Green and amber bins together are what the ready sensor counts.

    Amber is the final year of a window. The integration counts that bottle as
    ready - it is still inside its window - and the rack says "drink this year"
    rather than painting it red, which is the same distinction the dashboard
    makes.
    """
    bottles = one_bottle_per_bin()
    ready, _ = _drink_window_counts(bottles, YEAR)
    rendered = grid(bottles)
    assert rendered.count("R") + rendered.count("U") == ready


def test_past_the_window_agrees_with_the_sensor():
    bottles = one_bottle_per_bin()
    _, past = _drink_window_counts(bottles, YEAR)
    assert grid(bottles).count("P") == past


def test_the_fixture_actually_exercises_both_states():
    """A cellar where both counts are zero would agree about nothing."""
    ready, past = _drink_window_counts(one_bottle_per_bin(), YEAR)
    assert ready > 0 and past > 0


def test_the_fixture_reaches_every_state_the_rack_can_paint():
    rendered = grid(one_bottle_per_bin())
    for state in "RUPAN.":
        assert state in rendered, f"the fixture never produces {state!r}"


def test_a_bottle_with_no_window_is_neither_ready_nor_past():
    """The sensors count it in neither, so the rack must not claim otherwise."""
    bottles = [bottle("A1", "", "")]
    assert _drink_window_counts(bottles, YEAR) == (0, 0)
    assert cell(grid(bottles), "A1") == "N"


def test_the_most_urgent_bottle_in_a_bin_is_the_one_shown():
    """A bin holds several bottles and can only show one state."""
    ready = bottle("C4", "2018", "2030")
    past = bottle("C4", "2000", "2010")
    assert cell(grid([ready, past]), "C4") == "P"
    assert cell(grid([past, ready]), "C4") == "P", "the answer cannot depend on row order"


def test_the_two_racks_do_not_read_each_others_bottles():
    """`Location` is the rack and `Bin` is the slot inside it.

    Both racks number their bins from A1, so without the location test a
    bottle in one would light a bin in the other.
    """
    in_two = [bottle("A1", "2020", "2030", location=RACK2_LOCATION)]
    assert set(render(RACK1, in_two)) == {"."}
    assert cell(render(RACK2, in_two), "A1", cols=7) == "R"

    in_one = [bottle("A1", "2020", "2030", location=RACK1_LOCATION)]
    assert set(render(RACK2, in_one)) == {"."}
    assert cell(render(RACK1, in_one), "A1") == "R"


def test_a_bin_outside_the_envelope_lights_nothing():
    """A typo in CellarTracker should go dark, not light the wrong bottle."""
    for bad in ("O1", "A0", "A14", "Z9", "A", "", "7", "AA"):
        assert set(grid([bottle(bad, "2020", "2030")])) == {"."}, f"bin {bad!r}"


def test_bins_are_read_the_way_people_write_them():
    for written in ("D2", "d2", "D-2", "D 2", "D02", "  D2  "):
        assert cell(grid([bottle(written, "2020", "2030")]), "D2") == "R", written


# --------------------------------------------------------------------------
# The section that used to be the U's hole, and bottles off the rack
# --------------------------------------------------------------------------
def test_a_bottle_in_the_filled_in_section_is_on_the_rack():
    """A5-H9 was the U's opening and is bins now. A bottle filed there lights."""
    there = [bottle("A7", "2020", "2030"), bottle("C6", "2020", "2030")]
    assert bottles_off_rack(there, RACK1) == 0
    rendered = grid(there)
    assert cell(rendered, "A7") == "R"
    assert cell(rendered, "C6") == "R"


def test_a_bottle_outside_the_rack_is_counted_as_an_orphan():
    """CellarTracker can file a bottle at a bin the rack does not have.

    It is not lost and it is not mis-lit - there is no strand there - but
    something has to say it exists, or a rebuild quietly swallows it.
    """
    assert bottles_off_rack([bottle("O1", "2020", "2030")], RACK1) == 1


def test_bins_the_rack_still_has_are_not_orphans():
    kept = [bottle(f"{chr(ord('A') + r)}{c + 1}", "2020", "2030") for r, c in sorted(RACK1_SHAPE)]
    assert bottles_off_rack(kept, RACK1) == 0


def test_the_other_racks_bottles_are_not_rack_ones_orphans():
    assert bottles_off_rack([bottle("A1", "2020", "2030", location=RACK2_LOCATION)], RACK1) == 0


# --------------------------------------------------------------------------
# The grid has to fit both a Home Assistant state and the node's buffer
# --------------------------------------------------------------------------
def test_each_grid_is_one_character_per_bin_of_its_envelope():
    assert len(grid([])) == subs(NODE1, "rack_cells") == 14 * 13
    assert len(render(RACK2, [])) == subs(NODE2, "rack_cells") == 7 * 7


def test_the_grids_fit_in_a_state():
    """Home Assistant truncates a state longer than 255 characters."""
    assert len(grid(one_bottle_per_bin())) <= 255
    assert len(render(RACK2, [])) <= 255


def test_a_full_rack_is_still_one_character_per_bin():
    full = [bottle(f"{chr(ord('A') + r)}{c + 1}", "2020", "2030") for r, c in sorted(RACK1_SHAPE)]
    rendered = grid(full)
    assert len(rendered) == subs(NODE1, "rack_cells")
    assert set(rendered) == {"R"}, "a full rectangle has no bin that stays dark"
    assert rendered.count("R") == len(RACK1_SHAPE) == 182


# --------------------------------------------------------------------------
# The wiring has to match the shape of the rack
# --------------------------------------------------------------------------
def geometry(node: dict) -> dict:
    """Read a rack's shape out of its own configuration.

    The rack's shape is the `rack_table` substitution and nothing else - the
    same characters the lambdas paste in and tests/cpp compiles. Each row is
    up to two pieces of strip, `{first column, bins, first column, bins}`, in
    the order the data reaches them.
    """
    subs_ = node["substitutions"]
    rows = [
        ((int(a_first), int(a_bins)), (int(b_first), int(b_bins)))
        for a_first, a_bins, b_first, b_bins in re.findall(
            r"\{\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\}", subs_["rack_table"]
        )
    ]
    assert len(rows) == int(subs_["rack_rows"]), "rack_table does not cover every row"
    return {
        "rows": rows,
        "bin_width_mm": int(subs_["bin_width_mm"]),
        "strip_density": int(subs_["strip_density"]),
    }


def pieces(geo: dict, row: int) -> list[tuple[int, int]]:
    """The pieces of strip a row is made of, leaving out an empty second one."""
    return [(first, bins) for first, bins in geo["rows"][row] if bins > 0]


def edge(geo: dict, k: int) -> int:
    """The first LED whose centre lies past the k-th bin wall of a piece.

    Written independently of the C++ - in floats, from the definition - so the
    two can be compared rather than one copied from the other.
    """
    spacing_mm = 1000 / geo["strip_density"]
    return math.ceil(k * geo["bin_width_mm"] / spacing_mm - 0.5)


def piece_leds(geo: dict, bins: int) -> int:
    """The LEDs whose centres fall inside a piece's `bins` bins."""
    return edge(geo, bins)


def strand_leds(geo: dict, row: int) -> int:
    """How long that row's strip is: its pieces end to end. The jumper between
    them carries power and data and no pixels."""
    return sum(piece_leds(geo, bins) for _, bins in pieces(geo, row))


def strands(node: dict) -> list[dict]:
    """Each light, and the bin row its lambda says it is."""
    out = []
    for light in node["light"]:
        body = light["effects"][0]["addressable_lambda"]["lambda"]
        m = re.search(r"constexpr int kRow = (\d+);", body)
        assert m, f"{light['id']} does not say which row it is"
        out.append(
            {
                "id": light["id"],
                "row": int(m.group(1)),
                "num_leds": int(resolve(node, light["num_leds"])),
            }
        )
    return out


def covered(node: dict) -> set[tuple[int, int]]:
    """Every (row, column) the rack_table says this rack has."""
    geo = geometry(node)
    return {
        (row, first + i)
        for row in range(len(geo["rows"]))
        for first, bins in pieces(geo, row)
        for i in range(bins)
    }


def runs(cols: list[int]) -> list[tuple[int, int]]:
    """Sorted columns as contiguous (first, length) runs."""
    out: list[tuple[int, int]] = []
    for c in cols:
        if out and out[-1][0] + out[-1][1] == c:
            out[-1] = (out[-1][0], out[-1][1] + 1)
        else:
            out.append((c, 1))
    return out


def test_rack_one_lights_exactly_the_bins_it_has():
    """The strands are the rack's shape, expressed in copper."""
    assert covered(NODE1) == set(RACK1_SHAPE)


def test_rack_two_lights_exactly_the_bins_it_has():
    assert covered(NODE2) == set(RACK2_SHAPE)


def test_every_piece_of_strip_is_one_unbroken_run_of_bins():
    """A piece of strip can only light bins it reaches without a break.

    So each piece in the table must be exactly one contiguous run of the
    rack's shape - not two runs glued together, which would put pixels
    behind a gap in the rack, and not half a run, which would leave a bin dark.
    """
    for node, shape in ((NODE1, RACK1_SHAPE), (NODE2, RACK2_SHAPE)):
        geo = geometry(node)
        for row in range(len(geo["rows"])):
            cols = sorted(c for (r, c) in shape if r == row)
            assert pieces(geo, row) == runs(cols), f"row {chr(ord('A') + row)}"


def test_rack_one_has_no_jumpers():
    """The U's eight split rows are whole rows now, so no row needs a jumper."""
    geo = geometry(NODE1)
    assert all(len(pieces(geo, row)) == 1 for row in range(RACK1_ROWS))


def test_rack_two_has_no_jumpers():
    geo = geometry(NODE2)
    assert all(len(pieces(geo, row)) == 1 for row in range(7))


def test_pieces_are_listed_in_the_order_the_data_reaches_them():
    """Data enters at the bin-1 end, so the first piece is the leftmost."""
    for node in NODES.values():
        geo = geometry(node)
        for row in range(len(geo["rows"])):
            firsts = [first for first, _ in pieces(geo, row)]
            assert firsts == sorted(firsts), f"row {chr(ord('A') + row)}"
            assert firsts[0] == 0, "every row's feed is at bin 1"


def test_one_strand_per_row_and_no_shared_pins():
    """Every row of each rack has exactly one strand, on exactly one board."""
    for nodes, rows in ((RACK1_HALVES, RACK1_ROWS), ((NODE2,), 7)):
        lights = [light for node in nodes for light in node["light"]]
        assert len(lights) == rows
        assert [light["id"] for light in lights] == [
            f"row_{chr(ord('a') + i)}" for i in range(rows)
        ]
        assert [s["row"] for node in nodes for s in strands(node)] == list(range(rows))
        for node in nodes:
            pins = [light["pin"] for light in node["light"]]
            assert len(set(pins)) == len(pins), "two strands share a data pin"


def test_each_half_of_rack_one_drives_the_rows_it_says_it_does():
    """`node_first_row` and `node_rows` bound the render loop and the locator's
    ownership check; the lights are what is actually wired. They must agree,
    or a half would switch a strand on for a row it is not painting."""
    for node in RACK1_HALVES:
        first, count = subs(node, "node_first_row"), subs(node, "node_rows")
        assert [s["row"] for s in strands(node)] == list(range(first, first + count))
        render_script = next(s for s in node["script"] if s["id"] == "render")
        assert "${strand_ids}" in render_script["then"][0]["lambda"]
        listed = re.findall(r"id\((row_[a-n])\)", node["substitutions"]["strand_ids"])
        assert listed == [light["id"] for light in node["light"]]


def test_render_only_calls_the_strands_that_change():
    """Which strand `render` calls, and how, is decided by `strand_command`,
    whose every case tests/cpp/test_render.cpp runs: a strand is called only
    when its on/off or its effect has to change, because each call sends Home
    Assistant a state message and a flood of them dropped rack 2's API.

    What is left to check here is the one fact the C++ takes on trust: the
    effects it compares against are index 1 "Rack" and index 2 "Locate" on
    every strand.
    """
    for name, node in NODES.items():
        for light in node["light"]:
            assert [e["addressable_lambda"]["name"] for e in light["effects"]] == [
                "Rack",
                "Locate",
            ], f"{name}: effect 1 must be Rack and effect 2 Locate"


def test_the_locate_effect_redraws_fast_enough_to_breathe():
    """The pulse is animated by the strand's own effect on the board, so it
    costs Home Assistant nothing; how smooth it looks is how often that effect
    redraws. Rack redraws at the slow interval, Locate - only ever the one row
    holding a locator - at 50 frames a second. tests/cpp checks the frames
    20 ms apart change by a few steps at most."""
    for name, node in NODES.items():
        subs = node["substitutions"]
        assert subs["pulse_redraw_interval"] == "20ms", name
        for light in node["light"]:
            rack, locate = (e["addressable_lambda"] for e in light["effects"])
            assert rack["update_interval"] == "${redraw_interval}", light["id"]
            assert locate["update_interval"] == "${pulse_redraw_interval}", light["id"]


def test_the_pulse_period_is_a_substitution_defaulting_to_two_seconds():
    """Changed per board in its YAML; 0 holds the locator steady. The
    pixel tests run the default."""
    for name, node in NODES.items():
        assert node["substitutions"]["locate_pulse_ms"] == "2000", name
        assert "${locate_pulse_ms}" in node["substitutions"]["paint_pulse"], name


# --------------------------------------------------------------------------
# LED power and the current limit
# --------------------------------------------------------------------------
def test_every_strand_powers_the_rail_itself():
    """ESPHome's power supply, not the render script, drives the GPIO23 relay.
    A strand claims the rail whenever it sends a lit frame, so a row switched
    on by hand in Home Assistant is powered too; render used to miss that."""
    for name, node in NODES.items():
        (supply,) = node["power_supply"]
        assert supply["id"] == "led_rail" and supply["pin"] == "GPIO23", name
        assert "switch" not in node, f"{name}: a second owner of GPIO23"
        for light in node["light"]:
            assert light["power_supply"] == "led_rail", (name, light["id"])
        render_script = next(s for s in node["script"] if s["id"] == "render")
        assert "led_rail" not in render_script["then"][0]["lambda"], name


def test_the_relay_does_not_click_between_a_clear_and_a_repaint():
    """A dashboard highlight is clear_all and then light_rack, a moment apart."""
    for name, node in NODES.items():
        (supply,) = node["power_supply"]
        assert supply["keep_on_time"] == "2s", name
        assert supply["enable_time"] == "50ms", name


def _rgb(node: dict, key: str) -> tuple[int, int, int]:
    r, g, b = (int(v) for v in node["substitutions"][key].split(","))
    return r, g, b


def _estimate_ma(node: dict, rgb: tuple[int, int, int], pixels: int) -> float:
    """ESPHome's estimate for `pixels` LEDs at `rgb`: linear per channel, plus
    the idle draw of every LED on the strand."""
    per_channel = float(node["substitutions"]["led_ma_per_channel"])
    est = node["light"][0]["power_estimation"]
    return sum(rgb) / 255 * per_channel * pixels + est["idle_ma_per_led"] * pixels


def test_every_strand_has_the_same_current_limit():
    for name, node in NODES.items():
        for light in node["light"]:
            est = light["power_estimation"]
            assert est["max_current_ma"] == "${strand_max_current_ma}", (name, light["id"])
            for channel in ("red", "green", "blue"):
                assert est[f"ma_per_led_{channel}"] == "${led_ma_per_channel}"
            assert est["idle_ma_per_led"] == 1


def test_the_current_limit_never_dims_the_racks_own_picture():
    """The brightest status colour on every bin of the longest strand still
    fits, so the limit only ever bites on something picked by hand. The
    locator lights one bin and is far under it."""
    statuses = ("colour_ready", "colour_urgent", "colour_past", "colour_aging", "colour_no_window")
    for name, node in NODES.items():
        limit = subs(node, "strand_max_current_ma")
        longest = max(s["num_leds"] for s in strands(node))
        worst = max(_estimate_ma(node, _rgb(node, key), longest) for key in statuses)
        assert worst <= limit, f"{name}: a full row estimates at {worst:.0f} mA"


def test_a_board_at_its_limit_stays_inside_its_feed():
    """Seven strands at the limit, estimated, under the 10 A inline fuse on
    each board's 16 AWG (11 A) feed. The estimate costs each channel as a
    whole pixel, so the real draw is lower still."""
    for name, node in NODES.items():
        board_ma = subs(node, "strand_max_current_ma") * len(node["light"])
        assert board_ma <= 10_000, f"{name}: {board_ma} mA"


def test_full_white_is_held_well_below_its_unlimited_draw():
    """What the limit is for: every row set to white by hand. Without it rack 1
    asks 1.92 A of each strand (HARDWARE.md); with it ESPHome scales the
    estimate down to the limit."""
    for name, node in NODES.items():
        longest = max(s["num_leds"] for s in strands(node))
        full_white = _estimate_ma(node, (255, 255, 255), longest)
        assert subs(node, "strand_max_current_ma") < full_white / 2, name


def test_nodes_keep_the_radio_awake_and_report_why_they_restarted():
    for name, node in NODES.items():
        assert node["wifi"]["power_save_mode"] == "none", name
        assert {s["platform"] for s in node["sensor"]} >= {"uptime", "wifi_signal"}, name
        debug = [s for s in node["text_sensor"] if s["platform"] == "debug"]
        assert debug and "reset_reason" in debug[0], name


def test_nodes_report_memory_and_led_power():
    """Lowest free heap tells a leak or an out-of-memory restart from a
    network drop; LED power requested and the current estimate tell a dark row with no
    rail from one that is powered and blank."""
    for name, node in NODES.items():
        debug = [s for s in node["sensor"] if s["platform"] == "debug"]
        assert debug and "min_free" in debug[0], name
        (estimate,) = [s for s in node["sensor"] if s.get("name") == "LED current estimate"]
        assert "${strand_ids}" in estimate["lambda"], name
        assert "id(led_rail)->is_enabled()" in estimate["lambda"], name
        (power,) = node["binary_sensor"]
        assert power["name"] == "LED power requested", name
        assert power["lambda"] == "return id(led_rail)->is_enabled();", name


#: A classic ESP32 has eight RMT channels with one 64-symbol memory block each.
RMT_BLOCK_SYMBOLS = 64
RMT_BLOCKS = 8


def test_every_strand_gets_rmt_memory():
    """Each strand claims `rmt_symbols` of RMT memory, in whole 64-symbol
    blocks, from the ESP32's 512. ESPHome's default of 192 takes three blocks a
    strand, so a seven-strand board starts two strands and marks the other
    five FAILED - which is what rack 2's first boot did."""
    for name, node in NODES.items():
        lights = node["light"]
        blocks = 0
        for light in lights:
            symbols = int(light.get("rmt_symbols", 192))
            assert symbols % RMT_BLOCK_SYMBOLS == 0, f"{name}: {light['id']}"
            blocks += symbols // RMT_BLOCK_SYMBOLS
        assert blocks <= RMT_BLOCKS, f"{name} needs {blocks} RMT blocks of {RMT_BLOCKS}"


def test_every_strand_sends_colours_in_the_strips_order():
    """The strip on the racks is RGB, measured: GRB lit red bins green.

    All three nodes drive the same strip, so a node left on another order
    would paint every ready bottle as past its window, or the reverse.
    """
    for name, node in NODES.items():
        for light in node["light"]:
            assert light.get("channel_colors") == "RGB", f"{name}: {light['id']}"
            assert "rgb_order" not in light, f"{name}: rgb_order is deprecated"


def test_rack_one_needs_no_more_data_lines_than_before():
    """One strand per row keeps rack 1 at fourteen data lines.

    That is what fits it on two seven-port controllers: seven rows on each.
    """
    assert [len(node["light"]) for node in RACK1_HALVES] == [7, 7]


def test_the_two_halves_of_rack_one_are_one_rack():
    """1A and 1B differ in which rows they drive (and so which strands they
    list), their pins and their name.

    Everything else - the shape, the envelope, the arithmetic, the palette,
    the actions - is the same rack and must stay identical, or one half of the
    rack would disagree with the other about where a bottle is.
    """
    allowed = {"device_name", "friendly_name", "node_first_row", "node_rows", "strand_ids"}
    a, b = NODE1A["substitutions"], NODE1B["substitutions"]
    assert set(a) == set(b)
    for key in set(a) - allowed:
        assert a[key] == b[key], key
    assert _node_actions(NODE1A) == _node_actions(NODE1B)


#: ESP32 pins that cannot drive a strand on any board, whoever chose them.
#: 6-11 are the SPI flash. 12 is MTDI, which selects flash voltage at reset -
#: held high, a 3.3 V module does not boot at all. 34-39 are input-only.
PINS_NEVER = {6, 7, 8, 9, 10, 11, 12, 34, 35, 36, 37, 38, 39}

#: Pins to avoid when the choice is yours. These all work; they are just worse
#: than the alternatives. 14 emits a pulse during boot, 0/2/5/15 are strapping
#: pins, 1/3 are UART0 - so using them costs the serial console.
PINS_AVOID_IF_FREE = {0, 1, 2, 3, 5, 14, 15}

#: The pins a controller's fixed port map forces us to accept. Every node is a
#: Lightish E8-WiFi Plus, whose eight ports are GPIO 5, 12, 4, 27, 17, 26, 33
#: and 25. A seven-strand board may skip exactly one, and 12 is the one that
#: matters - GPIO5's worst case is a flicker at reset, GPIO12's is a board
#: that will not start. So GPIO5 is used, deliberately, on every board: all
#: three drive seven strands.
FIXED_PINOUT = {"winerack1aled": {5}, "winerack1bled": {5}, "winerack2led": {5}}

#: The E8-WiFi Plus's ports O1..O8, in order.
E8_PORTS = [5, 12, 4, 27, 17, 26, 33, 25]


def test_no_strand_uses_a_pin_that_cannot_drive_one():
    """The flash pins, MTDI and the input-only pins, on any board."""
    for node in NODES.values():
        for light in node["light"]:
            pin = int(re.sub(r"\D", "", str(light["pin"])))
            assert pin not in PINS_NEVER, f"{light['id']} is on GPIO{pin}"


def test_a_node_that_picks_its_own_pins_picks_good_ones():
    """A strapping pin has to be argued for, not appear by accident.

    The controller's eight ports are fixed in copper. FIXED_PINOUT records
    exactly which compromises that forces on each node, so a pin creeping onto
    this list fails here.
    """
    for name, node in NODES.items():
        allowed = FIXED_PINOUT.get(name, set())
        for light in node["light"]:
            pin = int(re.sub(r"\D", "", str(light["pin"])))
            if pin in allowed:
                continue
            assert pin not in PINS_AVOID_IF_FREE, f"{light['id']} is on GPIO{pin}"


def test_every_node_matches_its_controllers_port_map():
    """The pins are the E8-WiFi Plus's ports, so they cannot drift from it.

    Ports O1..O8 are GPIO 5, 12, 4, 27, 17, 26, 33, 25. Every board leaves O2
    (GPIO12) empty and uses the rest in port order from its top row down. A
    board with fewer than seven strands has no reason to use O1 either.
    """
    for name, node in NODES.items():
        pins = [int(re.sub(r"\D", "", str(light["pin"]))) for light in node["light"]]
        assert set(pins) <= set(E8_PORTS), f"{name}: a pin that is not one of the board's ports"
        assert len(set(pins)) == len(pins), f"{name}: two strands on one port"
        assert 12 not in pins, f"{name}: port O2 should be left empty"
        assert pins == sorted(pins, key=E8_PORTS.index), f"{name}: rows out of port order"
        if len(pins) < 7:
            assert 5 not in pins, f"{name}: a six-strand board has no reason to use O1"


def test_every_row_of_rack_one_is_whole():
    """Rows A-N are all thirteen bins, A-H included now the U is filled in."""
    rows = geometry(NODE1)["rows"]
    for row in range(RACK1_ROWS):
        assert rows[row] == ((0, 13), (0, 0)), f"row {chr(ord('A') + row)} should be whole"


def test_every_light_is_as_long_as_the_geometry_says_its_row_is():
    """`num_leds` has to be a literal in YAML, so it is a second copy of a
    number `rack_table` already implies. This is the only thing stopping the
    two from drifting - and a light one pixel short truncates its last bin."""
    for node in NODES.values():
        geo = geometry(node)
        for strand in strands(node):
            assert strand["num_leds"] == strand_leds(geo, strand["row"]), strand["id"]


def test_rack_one_powers_1036_pixels():
    geo = geometry(NODE1)
    assert sum(strand_leds(geo, row) for row in range(RACK1_ROWS)) == 1036
    assert "split_strand" not in NODE1["substitutions"]
    assert subs(NODE1, "full_strand") == piece_leds(geo, 13) == 74


def test_rack_two_powers_280_pixels():
    geo = geometry(NODE2)
    assert sum(strand_leds(geo, row) for row in range(7)) == 280
    assert subs(NODE2, "strand_leds") == piece_leds(geo, 7) == 40


def test_no_bin_drifts_along_a_row():
    """A 95 mm bin is 5.7 LEDs at 60/m, so a fixed whole number per bin would
    walk off the rack - 6 a bin is four LEDs out by bin 13. Placing bins by
    position keeps every bin's first LED within one LED of its wall."""
    for node in NODES.values():
        geo = geometry(node)
        spacing_mm = 1000 / geo["strip_density"]
        for k in range(subs(node, "rack_cols") + 1):
            centre_mm = (edge(geo, k) + 0.5) * spacing_mm
            wall_mm = k * geo["bin_width_mm"]
            assert 0 <= centre_mm - wall_mm < spacing_mm, f"bin wall {k}"


def test_every_bin_gets_five_or_six_leds():
    geo = geometry(NODE1)
    counts = [edge(geo, k + 1) - edge(geo, k) for k in range(13)]
    assert set(counts) <= {5, 6}, counts


def test_the_racks_agree_about_how_many_leds_light_a_bin():
    """Two racks that lit bins differently would read as two different systems."""
    assert geometry(NODE1)["bin_width_mm"] == geometry(NODE2)["bin_width_mm"]
    assert geometry(NODE1)["strip_density"] == geometry(NODE2)["strip_density"]


def test_the_row_table_agrees_with_the_rest_of_the_substitutions():
    """`rack_table` and the plain numbers beside it describe one rack.

    `rack_cols` and `rack_rows` size the state arrays and bound the action
    handlers; the table decides which of those cells a strand can reach. A
    table that outgrew them would light bins the envelope has no room for.
    """
    for node in NODES.values():
        geo = geometry(node)
        assert len(geo["rows"]) == subs(node, "rack_rows")
        ends = [first + bins for row in range(len(geo["rows"])) for first, bins in pieces(geo, row)]
        assert max(ends) == subs(node, "rack_cols")


def _global_type(node: dict, gid: str) -> str:
    (glob,) = [g for g in node["globals"] if g["id"] == gid]
    return str(glob["type"])


@pytest.mark.parametrize("device", sorted(NODES))
def test_the_state_arrays_hold_the_whole_envelope(device):
    """The arrays are plain literals - ESPHome will not take an expression in a
    global's type - so nothing but this test ties them to the geometry.

    The render loop writes three bytes for every one of rack_cells cells. When
    rack 1 grew from 13 rows to 14, rack_cells went to 182 but cell_rgb stayed
    at 169 * 3 = 507 bytes, and every render wrote 39 bytes past its end.
    """
    node = NODES[device]
    cells = subs(node, "rack_rows") * subs(node, "rack_cols")
    assert subs(node, "rack_cells") == cells
    assert _global_type(node, "cell_state") == f"uint8_t[{cells}]"
    assert _global_type(node, "cell_rgb") == f"uint8_t[{cells * 3}]"


@pytest.mark.parametrize("device", sorted(NODES))
def test_a_board_only_draws_rows_inside_the_envelope(device):
    """`render` reads cell_rgb for rows node_first_row .. + node_rows."""
    node = NODES[device]
    first = int(node["substitutions"].get("node_first_row", 0))
    rows = int(node["substitutions"].get("node_rows", subs(node, "rack_rows")))
    assert first >= 0 and first + rows <= subs(node, "rack_rows")
    assert rows == len(node["light"])


@pytest.mark.parametrize("device", sorted(NODES))
def test_the_picture_survives_home_assistant_going_away(device):
    """ESPHome reboots a node 15 minutes after its last API client by default,
    and a rebooted node comes back dark. Wi-Fi keeps its own timeout."""
    assert str(NODES[device]["api"]["reboot_timeout"]) == "0s"
    assert "reboot_timeout" not in NODES[device]["wifi"]


# --------------------------------------------------------------------------
# The two halves of the example must agree with each other
# --------------------------------------------------------------------------
def _node_actions(node: dict) -> dict[str, set[str]]:
    """Every action a node declares, and the variables it takes."""
    return {
        action["action"]: set(action.get("variables") or {}) for action in node["api"]["actions"]
    }


def _calls(node: object, domain: str = "esphome.") -> list[dict]:
    """Every ESPHome action call in a blueprint, wherever it is nested."""
    found = []
    if isinstance(node, dict):
        target = node.get("action")
        if isinstance(target, str) and target.startswith(domain):
            found.append(node)
        for value in node.values():
            found.extend(_calls(value, domain))
    elif isinstance(node, list):
        for item in node:
            found.extend(_calls(item, domain))
    return found


#: A rack's boards are an input, so every call is templated over them.
_NODE_CALL = re.compile(r"esphome\.\{\{ repeat\.item \}\}_(\w+)")


def _action(call: dict) -> str:
    """The node action a call invokes, whichever board it goes to."""
    m = _NODE_CALL.fullmatch(call["action"])
    assert m, f"{call['action']} does not go through the rack's list of boards"
    return m.group(1)


def _controls_choose() -> dict:
    """The controls script's choice of command, after its Manual control check."""
    return next(step for step in CONTROLS["sequence"] if "choose" in step)


#: 0.0.48: the power controller's sends to a rack of older boards, made as
#: they come (the calls and their arguments are board_dispatch.legacy_call's,
#: checked against these YAMLs in tests/test_board_dispatch.py).
SEND_CALL = {
    "action": "esphome.{{ node }}_{{ repeat.item.action }}",
    "data": "{{ repeat.item.data }}",
}


def _blueprint_calls() -> list[dict]:
    return [c for c in _calls(PAINT) + _calls(CONTROLS) if c != SEND_CALL]


def test_the_controllers_sends_are_made_as_given_and_only_from_the_send_branch():
    assert [c for c in _calls(PAINT) if c == SEND_CALL] == [SEND_CALL]
    send = next(
        option
        for option in PAINT["actions"][0]["choose"]
        if option["conditions"][0].get("id") == "send"
    )
    assert _calls(send) == [SEND_CALL]
    assert "continue_on_error" not in str(send), "a failed call must stop the run"


def test_the_blueprints_call_the_nodes():
    """The rest of this section proves nothing if it finds no calls."""
    names = {_action(c) for c in _blueprint_calls()}
    assert names == {
        "light_rack_levels",
        "replace_rack_levels",
        "set_levels",
        "light_bin",
        "set_manual_control",
    }


def test_every_call_goes_to_every_board_on_the_rack():
    """Rack 1's halves each draw only their own rows, so a call that reached
    one half would leave the other showing a stale picture - or, for the
    locator, a lit overview beside the one bin you asked for. Every call sits
    in a loop over the rack's whole list of boards. The one exception is
    recovery, which loops over the board that came back (every board after
    Home Assistant starts): the others already show the current picture."""

    def check(node: object, in_loop: bool) -> None:
        if isinstance(node, dict):
            if "repeat" in node:
                # A loop over the boards; any other loop (the recovery's
                # attempts) does not change whether a call is inside one.
                looped = in_loop or node["repeat"].get("for_each") in (
                    "{{ node_names }}",
                    "{{ recover_nodes }}",
                )
                check(node["repeat"]["sequence"], looped)
                return
            if isinstance(node.get("action"), str) and node["action"].startswith("esphome."):
                assert in_loop, node["action"]
            for value in node.values():
                check(value, in_loop)
        elif isinstance(node, list):
            for item in node:
                check(item, in_loop)

    check(PAINT["actions"], False)
    check(CONTROLS["sequence"], False)


def test_the_blueprints_only_call_actions_the_nodes_declare():
    for call in _blueprint_calls():
        for device, node in NODES.items():
            assert _action(call) in _node_actions(node), f"{device} has no {_action(call)}"


def test_every_field_the_blueprints_send_is_a_variable_the_node_takes():
    """Home Assistant requires every declared variable, and no others."""
    for call in _blueprint_calls():
        data = call.get("data")
        # A call that hands over a whole templated payload is checked where the
        # payload is built, not here.
        if isinstance(data, str):
            continue
        for node in NODES.values():
            assert set(data or {}) == _node_actions(node)[_action(call)], call["action"]


def test_the_controls_script_sends_nothing_to_the_boards():
    """Gustav's review of PR #58: an overview the script sent itself reached
    the boards at levels worked out for the picture the integration thought
    they showed. Every command now asks the integration, for this rack."""
    assert _calls(CONTROLS) == []
    calls = _calls(CONTROLS, "")
    assert {call["action"] for call in calls} == {
        "cellar_tracker.locate_bottle",
        "cellar_tracker.show_overview",
        "cellar_tracker.turn_off_racks",
    }
    for call in calls:
        assert call["data"]["location"] == "{{ state_attr(grid_sensor, 'location') }}"


def test_the_blueprints_name_the_example_boards():
    """The node-name inputs tell you what to type; it must be what the
    example nodes are actually called, or the actions do not exist."""
    for blueprint in (PAINT, CONTROLS):
        text = blueprint["blueprint"]["input"]["nodes"]["description"]
        assert set(re.findall(r"winerack\w+", text)) == set(NODES)


# The controls script's node names, from before 0.0.47: kept so scripts made
# with them still load, optional, and read by nothing.
UNUSED_INPUTS = {"wine_rack_controls.yaml": {"nodes"}}


def test_every_input_a_blueprint_declares_is_used_and_vice_versa():
    """An unused input is a question the user answers for nothing; an
    !input with no declaration fails to import."""
    for path in BLUEPRINT_FILES:
        text = path.read_text()
        inputs = _load(path)["blueprint"]["input"]
        unused = UNUSED_INPUTS.get(path.name, set())
        used = set(re.findall(r"!input (\w+)", text))
        assert set(inputs) - unused == used, path.name
        for name in unused:
            assert name not in used and "default" in inputs[name], name


def test_the_blueprints_read_the_integrations_own_sensors():
    """The grid picker offers CellarTracker's sensors, not every sensor."""
    for blueprint in (PAINT, CONTROLS):
        selector = blueprint["blueprint"]["input"]["grid_sensor"]["selector"]["entity"]
        assert selector["filter"][0]["integration"] == "cellar_tracker"


def test_the_blueprints_point_at_where_they_live():
    """source_url is how Home Assistant re-imports a blueprint to update it."""
    for path in BLUEPRINT_FILES:
        rel = path.relative_to(REPO_ROOT).as_posix()
        url = _load(path)["blueprint"]["source_url"]
        assert url == f"https://github.com/GuvHas/cellartracker/blob/main/{rel}"


def test_the_readme_imports_each_blueprint():
    """Each import button points at the file it claims to."""
    readme = README_FILE.read_text()
    for path in BLUEPRINT_FILES:
        url = f"https://github.com/GuvHas/cellartracker/blob/main/{path.relative_to(REPO_ROOT)}"
        assert f"blueprint_import/?blueprint_url={quote(url, safe='')}" in readme


def test_no_package_is_left_to_drift_from_the_blueprints():
    """One copy of the push logic. The old package is gone, not kept beside."""
    assert not (EXAMPLES / "home_assistant" / "wine_rack_leds.yaml").exists()


def test_every_state_the_integration_emits_is_a_state_the_nodes_draw():
    """The alphabet is the contract between the integration and the nodes.

    The grid sensors index racks.STATES with a rank; the nodes switch on the
    same characters. Adding a state to one side without the other paints an
    occupied bin as empty. Ambient's W is emitted too, by the overview picture.
    """
    emitted = (set(STATES) - {"."}) | {AMBIENT}
    for node in NODES.values():
        drawn = set(re.findall(r"case '([A-Z])':", node["substitutions"]["colour_of"]))
        assert emitted == drawn, "the integration and a node disagree about the states"


def test_the_nodes_know_the_racks_the_readme_is_describing():
    """Both sides carry each rack's shape; disagreeing means a shifted picture."""
    for rack, node, location, shape in (
        (RACK1, NODE1A, RACK1_LOCATION, RACK1_SHAPE),
        (RACK1, NODE1B, RACK1_LOCATION, RACK1_SHAPE),
        (RACK2, NODE2, RACK2_LOCATION, RACK2_SHAPE),
    ):
        assert rack.location == location
        assert rack.rows == subs(node, "rack_rows")
        assert rack.cols == subs(node, "rack_cols")
        assert rack.cells == subs(node, "rack_cells")
        envelope = {(r, c) for r in range(rack.rows) for c in range(rack.cols)}
        assert {cell for cell in envelope if rack.has(cell)} == shape


def test_the_blueprints_need_no_token():
    """The whole point of moving the grid into the integration."""
    for path in BLUEPRINT_FILES:
        assert "!secret" not in path.read_text()
        assert "rest" not in _load(path)


def test_the_two_racks_share_one_palette():
    """Two racks disagreeing about what amber means is worse than no colour."""
    keys = [k for k in NODE1["substitutions"] if k.startswith("colour_")]
    assert keys, "the palette should be in substitutions"
    for key in keys:
        for node in NODES.values():
            assert node["substitutions"][key] == NODE1["substitutions"][key], key


# --------------------------------------------------------------------------
# One copy of the maths, in the file that uses it
# --------------------------------------------------------------------------
#: The substitutions that hold C++ rather than a value. tests/cpp lifts these
#: same blocks out and compiles them, which is what makes an inline YAML lambda
#: testable at all; these two tests guard the properties that arrangement
#: depends on.
CPP_SUBSTITUTIONS = ("bin_first_led", "row_extent", "paint_row", "parse_bin_id")


def test_both_nodes_ship_the_same_coordinate_map():
    """Two racks, two files, one piece of arithmetic.

    This is what a shared header used to buy and what the racks would quietly
    lose without it: rack 2 drifting to a different pitch, or keeping the old
    column-wise indexing after rack 1 was rewired, would show up as two rooms
    disagreeing about where a bottle is rather than as a failure anywhere.

    Compared before substitution, so the parameters they legitimately differ
    on - `${rack_cols}`, `${bin_width_mm}` - are still references and only a real
    difference in the maths registers.
    """
    for name in CPP_SUBSTITUTIONS:
        for device, node in NODES.items():
            assert node["substitutions"][name] == NODE1["substitutions"][name], (
                f"{device} disagrees about {name}"
            )


def test_a_node_is_one_file_with_nothing_beside_it():
    """No `includes:`, and no C++ left in examples/ to forget to copy.

    The whole point of moving the coordinate map into `substitutions:` is that
    flashing a rack is copying one file. An `includes:` that crept back would
    compile perfectly well here and fail for whoever copied only the YAML.
    """
    for node in NODES.values():
        assert "includes" not in node.get("esphome", {}), "the node needs a file beside it"

    stray = sorted(p.name for p in (EXAMPLES / "esphome").glob("*.h"))
    assert stray == [], f"C++ left beside the configs: {stray}"


def test_the_lambdas_paste_the_map_rather_than_retyping_it():
    """Every strand's lambda is its row number and three substitutions.

    A lambda that spelled the arithmetic out again would pass every test in
    this file and every test in tests/cpp - because neither would be reading
    it - right up until it disagreed with the other twelve.
    """
    for node in NODES.values():
        for light in node["light"]:
            bodies = {e["addressable_lambda"]["lambda"] for e in light["effects"]}
            assert len(bodies) == 1, f"{light['id']}: Rack and Locate paint different frames"
            (body,) = bodies
            statements = [line.strip() for line in body.splitlines() if line.strip()]
            assert statements == [
                statements[0],
                "${row_extent}",
                "${bin_first_led}",
                "${paint_row}",
                "${paint_pulse}",
            ], f"{light['id']} has maths of its own"
            assert re.fullmatch(r"constexpr int kRow = \d+;", statements[0]), light["id"]


def test_every_sync_repaints_even_when_the_grid_has_not_changed():
    """An unchanged grid fires no state change, so a rack that was turned off
    would otherwise stay dark until a bottle moved."""
    watched = {str(t.get("entity_id")) for t in PAINT["triggers"]}
    assert {"grid_sensor", "sync_sensor", "board_lights"} <= watched


def test_each_command_does_what_its_label_says():
    options = CONTROLS["fields"]["command"]["selector"]["select"]["options"]
    assert {o["value"] for o in options} == {"locate", "overview", "off"}
    locate, off = _controls_choose()["choose"]
    assert "'locate'" in locate["conditions"]
    assert [c["action"] for c in _calls(locate, "")] == ["cellar_tracker.locate_bottle"]
    assert "'off'" in off["conditions"]
    assert [c["action"] for c in _calls(off, "")] == ["cellar_tracker.turn_off_racks"]
    overview = _controls_choose()["default"]
    assert [c["action"] for c in _calls(overview, "")] == ["cellar_tracker.show_overview"]


def test_the_paint_automation_answers_the_dashboards_events():
    """The integration fires these by name; a renamed trigger would leave the
    dashboard's taps and filters lighting nothing, silently."""
    from cellar_tracker.const import (
        EVENT_RACK_LOCATE,
        EVENT_RACK_MANUAL,
        EVENT_RACK_PAINT,
        EVENT_RACK_SEND,
        EVENT_RACK_SENT,
    )

    listened = {t["event_type"] for t in PAINT["triggers"] if t["trigger"] == "event"}
    assert listened == {EVENT_RACK_LOCATE, EVENT_RACK_PAINT, EVENT_RACK_MANUAL, EVENT_RACK_SEND}
    assert EVENT_RACK_SENT in str(PAINT["actions"]), "the controller's sends are confirmed"


def test_each_rack_answers_only_events_for_its_own_location():
    conditions = " ".join(str(c.get("value_template")) for c in PAINT["conditions"])
    assert "trigger.event.data.location == rack_location" in conditions
    assert PAINT["variables"]["rack_location"] == "{{ state_attr(grid_sensor, 'location') }}"


# The background repaint, a board coming back during a highlight or while the
# racks are dark, and a kept picture that does not fit the rack are run, not
# read: tests/test_rack_blueprints_run.py and tests/test_rack_recovery.py.


def test_the_showing_attribute_changing_is_not_a_reason_to_repaint():
    """It changes with every dashboard request; only the grid, the levels
    and the sync themselves are. A new style (the overview attribute) comes
    as the integration's paint event, through the power budget."""
    state = [t for t in PAINT["triggers"] if t["trigger"] == "state"]
    grid = [t for t in state if t["id"] == "grid" and "attribute" not in t]
    (synced,) = [t for t in state if t["id"] == "synced"]
    assert len(grid) == 1 and "to" in grid[0] and grid[0]["to"] is None
    assert "to" in synced and synced["to"] is None
    watched = {t["attribute"] for t in state if "attribute" in t}
    assert watched == {"levels"}


def test_the_showing_values_the_blueprint_checks_are_the_integrations():
    from typing import get_args

    from cellar_tracker.rack_lights import Showing

    text = PAINT_FILE.read_text()
    quoted = set(re.findall(r"showing[^\n]*?'(\w+)'", text)) - {"showing"}
    assert quoted, "the blueprint no longer reads showing"
    assert quoted <= set(get_args(Showing))


def test_walking_in_asks_for_the_overview_only_if_the_racks_are_dark():
    (action,) = WAKE["actions"]
    assert action["action"] == "cellar_tracker.show_overview"
    assert action["data"] == {"only_if_dark": True}
    (trigger,) = WAKE["triggers"]
    assert trigger["to"] == "on"
    selector = WAKE["blueprint"]["input"]["sensors"]["selector"]["entity"]
    assert selector["multiple"] is True


def test_the_wake_blueprint_needs_no_node_names():
    """One for the whole cellar: the paint automations do the lighting."""
    assert set(WAKE["blueprint"]["input"]) == {"sensors"}


# --------------------------------------------------------------------------
# The node names box
# --------------------------------------------------------------------------
def _node_names(blueprint: dict, nodes: object) -> list[str]:
    """Render the blueprint's own node_names template, as Home Assistant would."""
    jinja2 = pytest.importorskip("jinja2")
    template = blueprint["variables"]["node_names"]
    rendered = jinja2.Environment().from_string(template).render(nodes=nodes)
    return yaml.safe_load(rendered)


def test_the_node_names_are_one_box():
    """A multi-entry text field keeps an entry only once you press Enter, and
    Home Assistant then refuses the whole form with "Missing input nodes".
    Reported 2026-10-27. One box, separated by commas, has no such step."""
    for blueprint in (PAINT, CONTROLS):
        assert blueprint["blueprint"]["input"]["nodes"]["selector"] == {"text": None}


def test_node_names_are_read_however_they_are_typed():
    for blueprint in (PAINT,):
        for typed in (
            "winerack1aled, winerack1bled",
            "winerack1aled,winerack1bled",
            " WineRack1aLED  winerack1bled ",
            "winerack1aled,\nwinerack1bled,",
        ):
            assert _node_names(blueprint, typed) == ["winerack1aled", "winerack1bled"], typed
        # ESPHome turns a dash in a node's name into an underscore in its actions.
        assert _node_names(blueprint, "rack-a, rack-b") == ["rack_a", "rack_b"]


def test_automations_saved_with_a_list_of_names_keep_working():
    """Made before the box was one, they hold a list."""
    for blueprint in (PAINT,):
        assert _node_names(blueprint, ["winerack1aled", " winerack1b-led"]) == [
            "winerack1aled",
            "winerack1b_led",
        ]


def _node_action_lambda(node: dict, name: str) -> str:
    """The C++ an action runs, including an ``if:`` condition that guards it."""
    (action,) = [a for a in node["api"]["actions"] if a["action"] == name]
    bodies = []
    for step in action["then"]:
        if "lambda" in step:
            bodies.append(step["lambda"])
        elif "if" in step and "lambda" in step["if"]["condition"]:
            bodies.append(step["if"]["condition"]["lambda"])
    return "\n".join(bodies)


def test_a_refused_bin_changes_nothing():
    """light_bin's check gates the whole action, not only its own lambda.

    Returning from an ESPHome lambda does not stop the actions after it, so a
    check that only returned would still repaint and still restart or stop a
    running locator's hold timer for a bin id it had just refused.
    """
    for name, node in NODES.items():
        (action,) = [a for a in node["api"]["actions"] if a["action"] == "light_bin"]
        (step,) = action["then"]
        check = step["if"]["condition"]["lambda"]
        assert "parse_bin_id(bin_id.c_str()" in check, name
        assert "return;" not in check, name
        assert check.rstrip().endswith("return true;"), name
        assert check.index("return false;") < check.index("start_locate(row"), name
        later = str(step["if"]["then"])
        assert "render" in later and "hold_locator" in later, name
        assert "else" not in step["if"], name


def test_the_locator_colour_comes_from_the_tested_function():
    """light_bin's r, g, b go through locate_colour, which tests/cpp compiles:
    clamped to 0-255, and all zero meaning the default colour."""
    for name, node in NODES.items():
        body = _node_action_lambda(node, "light_bin")
        assert "${locate_colour}" in body, name
        assert "locate_colour(r, g, b)" in body, name
        assert "fallback" not in body, f"{name}: the colour logic is retyped inline"


def test_both_grid_actions_check_states_with_the_same_function():
    """light_row checks states with state_ok; light_rack and replace_rack go
    through take_picture, whose accept_grid uses the same state_ok and whose
    every refusal tests/cpp/test_render.cpp runs."""
    for name, node in NODES.items():
        body = _node_action_lambda(node, "light_row")
        assert "${state_ok}" in body and "state_ok(" in body, name
        for action in ("light_rack", "replace_rack"):
            body = _node_action_lambda(node, action)
            for block in ("${state_ok}", "${accept_grid}", "${take_picture}"):
                assert block in body, f"{name} {action}"
        for action in ("light_row", "light_rack", "replace_rack"):
            body = _node_action_lambda(node, action)
            assert "strchr(" not in body, f"{name} {action}: retyped, not the shared check"
    assert "state_ok(" in NODE1A["substitutions"]["accept_grid"]


def test_light_row_refuses_rather_than_guesses():
    """A row that is not exactly one letter, a state the boards do not draw or
    more states than the row has bins leaves the rack as it was, as
    light_rack does for a bad grid."""
    for name, node in NODES.items():
        body = _node_action_lambda(node, "light_row")
        assert "${parse_row}" in body and "parse_row(row.c_str())" in body, name
        assert "states.length() > (size_t) ${rack_cols}" in body, name
        assert body.index("return false;") < body.index("id(cell_state)["), name
        # The check gates the whole action (0.0.48: a refused row is not
        # counted or reported), as light_bin's does.
        (action,) = [a for a in node["api"]["actions"] if a["action"] == "light_row"]
        assert "if" in action["then"][0], name


# --------------------------------------------------------------------------
# One behaviour on three self-contained boards
#
# Each board's file is deployable on its own, through its GitHub package URL,
# so the shared logic is pasted into each rather than included. The C++ is
# compiled from every file and run against the same expectations in
# tests/cpp/test_render.cpp; these hold the YAML around it together.
# --------------------------------------------------------------------------
def _actions(node: dict) -> dict[str, dict]:
    return {a["action"]: a for a in node["api"]["actions"]}


def test_every_board_takes_the_same_actions_with_the_same_variables():
    surfaces = {
        name: {action: a.get("variables", {}) for action, a in _actions(node).items()}
        for name, node in NODES.items()
    }
    first = surfaces["winerack1aled"]
    assert set(first) == {
        "light_rack",
        "replace_rack",
        "light_row",
        "light_bin",
        "clear_all",
        "set_manual_control",
        "set_levels",
        "light_rack_levels",
        "replace_rack_levels",
        # 0.0.48, sequenced: tests/test_board_firmware_protocol.py
        "paint_v2",
        "locate_v2",
        "levels_v2",
        "manual_v2",
        "probe_v2",
        "open_v2",
    }
    for name, surface in surfaces.items():
        assert surface == first, name
    assert first["set_manual_control"] == {"manual": "bool"}
    assert first["set_levels"] == {
        "level": "int",
        "locate_level": "int",
        "ambient_r": "int",
        "ambient_g": "int",
        "ambient_b": "int",
    }
    assert first["light_rack_levels"] == first["replace_rack_levels"] == {
        "grid": "string",
        **first["set_levels"],
    }
    assert first["light_rack"] == first["replace_rack"] == {"grid": "string"}


def test_the_render_script_and_the_ota_hooks_are_one_text_on_every_board():
    """Everything board-specific in them is a substitution."""
    for section in ("script", "ota"):
        texts = {name: yaml.safe_dump(node[section]) for name, node in NODES.items()}
        assert len(set(texts.values())) == 1, section


def test_the_picture_actions_are_one_text_on_every_board():
    """light_rack, replace_rack, clear_all and set_manual_control. (light_row's
    log message names the rack's last row, and rack 2's light_bin refuses a bin
    the rack does not have, where rack 1's halves let the half that does not
    hold it go dark.)"""
    for action in (
        "light_rack",
        "replace_rack",
        "clear_all",
        "set_manual_control",
        "set_levels",
        "light_rack_levels",
        "replace_rack_levels",
    ):
        texts = {name: yaml.safe_dump(_actions(node)[action]) for name, node in NODES.items()}
        assert len(set(texts.values())) == 1, action


def test_the_shared_cpp_is_one_text_on_every_board():
    """Byte for byte before substitution; tests/cpp compiles each board's copy."""
    from cpp.yaml_lambda import CPP_BLOCKS

    for block in CPP_BLOCKS:
        texts = {name: node["substitutions"][block] for name, node in NODES.items()}
        assert len(set(texts.values())) == 1, block


def test_a_request_made_on_purpose_ends_manual_control_on_the_board():
    """replace_rack through take_picture (run in tests/cpp); light_bin and
    clear_all in their own lambdas, once the request is accepted."""
    for name, node in NODES.items():
        bin_check = _node_action_lambda(node, "light_bin")
        # start_locate (run in tests/cpp) ends manual control and starts the
        # pulse at the board's own clock.
        started = "&id(locate_started), &id(manual_control));"
        assert started in bin_check and "millis()" in bin_check, name
        assert bin_check.index(started) > bin_check.rindex("return false;")
        clear = next(s["lambda"] for s in _actions(node)["clear_all"]["then"] if "lambda" in s)
        assert "id(manual_control) = false;" in clear, name
        replace = _node_action_lambda(node, "replace_rack")
        assert "take_picture(grid, true," in replace and "&id(manual_control)" in replace, name
        background = _node_action_lambda(node, "light_rack")
        assert "take_picture(grid, false," in background, name


def test_set_levels_rescales_what_the_board_shows_and_nothing_else():
    """Checked whole by accept_levels (run in tests/cpp), then stored and
    redrawn: no new picture, the locator keeps its hold, and Manual control
    is not ended - brightness set under it waits for Automatic."""
    for name, node in NODES.items():
        then = _actions(node)["set_levels"]["then"]
        flat = yaml.safe_dump(then)
        check = then[0]["if"]["condition"]["lambda"]
        assert "accept_levels(level, locate_level, ambient_r, ambient_g, ambient_b)" in check, name
        stored = " ".join(then[0]["if"]["then"][0]["lambda"].split())
        for line in (
            "id(overview_level) = level;",
            "id(locator_pct) = locate_level;",
            "id(ambient_red) = ambient_r;",
            "id(ambient_green) = ambient_g;",
            "id(ambient_blue) = ambient_b;",
        ):
            assert line in stored, (name, line)
        assert {"script.execute": "render"} in then[0]["if"]["then"], name
        assert "hold_locator" not in flat, name
        assert "manual_control" not in flat, name
        assert "cell_state" not in flat, name


@pytest.mark.parametrize(
    ("action", "plain", "replace"),
    [("light_rack_levels", "light_rack", False), ("replace_rack_levels", "replace_rack", True)],
)
def test_a_picture_and_its_levels_are_taken_together_or_not_at_all(action, plain, replace):
    """One call, so no other call or render can come between them: the
    levels are checked first, the picture next, and only then are both
    kept. A refused call leaves the board as it was - never the new picture
    at the old or the default brightness."""
    for name, node in NODES.items():
        body = " ".join(_node_action_lambda(node, action).split())
        levels = body.index(
            "if (!accept_levels(level, locate_level, ambient_r, ambient_g, ambient_b))"
        )
        picture = body.index(f"take_picture(grid, {'true' if replace else 'false'},")
        refused = body.index("if (verdict != kGridOk) return false;")
        kept = body.index("id(overview_level) = level;")
        assert levels < picture < refused < kept, name
        for line in (
            "id(locator_pct) = locate_level;",
            "id(ambient_red) = ambient_r;",
            "id(ambient_green) = ambient_g;",
            "id(ambient_blue) = ambient_b;",
        ):
            assert body.index(line) > refused, (name, line)
        then = yaml.safe_dump(_actions(node)[action]["then"][0]["if"]["then"])
        assert then == yaml.safe_dump(_actions(node)[plain]["then"][0]["if"]["then"]), name


def test_every_picture_the_blueprints_send_carries_its_levels():
    """The plain light_rack and replace_rack would show a new picture at
    whatever level the board had; the blueprints never send them."""
    for call in _blueprint_calls():
        action = _action(call)
        if action in ("light_rack_levels", "replace_rack_levels", "set_levels"):
            fields = set(call.get("data", {}))
            assert {"level", "locate_level", "ambient_r", "ambient_g", "ambient_b"} <= fields
            # Read when the call is made, from the grid sensor: never a value
            # the run took at its start.
            assert all("state_attr(grid_sensor, 'levels')" in str(call["data"][k])
                       for k in ("level", "locate_level", "ambient_r")), call


def test_no_action_variable_hides_a_global():
    """ESPHome turns id(x) into x->value(); an action variable named like a
    global shadows it inside that action's lambdas, and the build fails."""
    for name, node in NODES.items():
        globals_ = {g["id"] for g in node["globals"]}
        for action in node["api"]["actions"]:
            clash = globals_ & set(action.get("variables", {}))
            assert not clash, (name, action["action"], clash)


def test_the_level_logs_print_plain_ints():
    """Action int variables are int32_t on the ESP32: %d needs a cast."""
    for name, node in NODES.items():
        for action in ("set_levels", "light_rack_levels", "replace_rack_levels"):
            body = " ".join(_node_action_lambda(node, action).split())
            assert "(int) level, (int) locate_level, (int) ambient_r," in body, (name, action)


def test_the_pulse_state_starts_over_after_every_boot():
    """A board that reboots comes back dark; Home Assistant sends light_bin
    again, which starts the pulse afresh."""
    for name, node in NODES.items():
        globals_ = {g["id"]: g for g in node["globals"]}
        assert globals_["pulse_cell"]["restore_value"] is False, name
        assert globals_["pulse_cell"]["initial_value"] == "-1", name
        assert globals_["locate_started"]["type"] == "uint32_t", name
        assert globals_["locate_started"]["restore_value"] is False, name


def test_manual_control_starts_off_after_every_boot():
    """Home Assistant tells a board that comes back; a flag kept in flash would
    leave a rack ignoring the dashboard after a power cut."""
    for name, node in NODES.items():
        (flag,) = [g for g in node["globals"] if g["id"] == "manual_control"]
        assert flag["type"] == "bool" and flag["restore_value"] is False, name
        assert flag["initial_value"] == "false", name


def test_levels_start_at_full_after_every_boot():
    """Like manual control: Home Assistant sends a board that comes back its
    levels, so a board that rebooted shows 100 % until then, as before 0.0.47."""
    for name, node in NODES.items():
        globals_ = {g["id"]: g for g in node["globals"]}
        subs = node["substitutions"]
        for level in ("overview_level", "locator_pct"):
            assert globals_[level]["restore_value"] is False, name
            assert globals_[level]["initial_value"] == "100", name
        for channel, colour, value in zip(
            "rgb", ("red", "green", "blue"), ("255", "140", "40"), strict=True
        ):
            assert subs[f"colour_ambient_{channel}"] == value, name
            ambient = globals_[f"ambient_{colour}"]
            assert ambient["initial_value"] == f"${{colour_ambient_{channel}}}", name
            assert ambient["restore_value"] is False, name


def test_render_feeds_the_tested_functions_the_boards_real_state():
    """The glue between the tested C++ and ESPHome: which globals and which
    light properties go in, and full brightness when a strand is taken back."""
    render = next(s for s in NODE1A["script"] if s["id"] == "render")["then"][0]["lambda"]
    assert "hands_off(id(manual_control), id(ota_active))" in render
    assert "if (!leave_strands) {" in render
    flat = " ".join(render.split())
    assert (
        "id(pulse_cell) = pulse_target(id(locate_cell), leave_strands, id(ota_active),"
        " (uint32_t) ${locate_pulse_ms});"
    ) in flat
    # The levels and ambient colour set_levels leaves are what the picture is
    # composed at.
    assert (
        "id(ota_active), id(overview_level), id(locator_pct),"
        " Color(id(ambient_red), id(ambient_green), id(ambient_blue)), id(cell_rgb));"
    ) in flat
    for wired in (
        "strand_effect(id(pulse_cell), ${node_first_row} + s)",
        'call.set_effect(wanted == kEffectLocate ? "Locate" : "Rack");',
        "light->remote_values.is_on()",
        "light->get_current_effect_index()",
        "light->remote_values.get_brightness() >= 0.999f",
        "call.set_brightness(1.0f);",
    ):
        assert wired in render, wired
