"""The 0.0.44 dashboard: lighting controls, rack status, chips and the map.

What is under test is what the page shows and what it asks Home Assistant to
do, as in the other dashboard suites: the page's own script runs under node
with the fake DOM of dashboard_js.py, and every action call is recorded.

- **Overview**, **Lights off** and **Link lighting** are separate controls.
  Overview and Lights off say what they do and cancel a list update still
  waiting to be sent; unlinking stops the racks following the list and asks
  for nothing.
- **Opening the page never lights anything**, whatever it remembered.
- **Each rack's status** comes from /api/cellartracker/lighting: what it is
  showing, the located bin with its wine and the time left, and Manual control
  with a way back to Automatic through the rack's own switch.
- **Drink this year** and **No window** chips, with counts.
- **The map** marks the located bin, dims filtered-out bins in their own
  colour, can be zoomed and narrowed to one rack, and remembers both.
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest
from dashboard_js import CELLAR_HTML, check, equals, requires_node, run_js

pytestmark = requires_node

RACKS = ["Rack 1", "Rack 2"]
RACK_1 = {"location": "Rack 1", "rows": 3, "cols": 4, "missing": []}
RACK_2 = {"location": "Rack 2", "rows": 2, "cols": 2, "missing": [[1, 0]]}


def bottle(uid, location, bin_, begin, end, vintage="2019"):
    return {
        "unique_bottle_id": uid,
        "Wine": uid,
        "Vintage": vintage,
        "Location": location,
        "Bin": bin_,
        "BeginConsume": begin,
        "EndConsume": end,
        "Valuation": "100",
    }


def cellar() -> list:
    return [
        bottle("Barolo", "Rack 1", "A1", "2020", "2030", "2016"),
        bottle("Rioja", "Rack 1", "B2", "2018", "2026", "2012"),
        bottle("Old", "Rack 2", "A1", "2010", "2020"),
        bottle("Young", "Rack 2", "A2", "2030", "2040"),
        bottle("Mystery", "Rack 1", "C4", "", ""),
    ]


def status(location, state, **extra):
    base = {
        "location": location,
        "state": state,
        "lit_bins": None,
        "bin": None,
        "until": None,
        "seconds_left": None,
        "bottles": [],
        "manual_switch": None,
        "lighting_sensor": None,
    }
    base.update(extra)
    return base


OVERVIEW = {
    "racks": [
        status("Rack 1", "overview", lit_bins=3),
        status("Rack 2", "overview", lit_bins=2),
    ]
}


def page(extra: str, *, light=True, service_ok=True) -> str:
    """The page with a cellar, its racks and their shapes, then `extra`."""
    return run_js(
        "currentYear = 2026;\n"
        f"ledRacks = {json.dumps(RACKS)};\n"
        f"rackShapes = {json.dumps([RACK_1, RACK_2])};\n"
        f"lightRacks = {json.dumps(light)};\n"
        f"loadWines({json.dumps(cellar())});\n" + extra,
        wines=None,
        service_ok=service_ok,
    )


def loaded(extra: str, *, lighting=OVERVIEW, storage=None, hass_dark=None, width=None) -> str:
    """The page as it loads for real: its own fetches of the cellar and settings."""
    return run_js(
        "setTimeout(() => {\n" + extra + "\nif (failures) process.exit(1);\n}, 40);\n",
        wines=cellar(),
        racks=RACKS,
        rack_shapes=[RACK_1, RACK_2],
        lighting=lighting,
        storage=storage,
        hass_dark=hass_dark,
        width=width,
    )


def later(js: str, ms: int = 20) -> str:
    return f"setTimeout(() => {{\n{js}\nif (failures) process.exit(1);\n}}, {ms});\n"


URLS = "posted.map((p) => p.url.replace('/api/services/', ''))"


# --------------------------------------------------------------------------
# The chips
# --------------------------------------------------------------------------
def test_the_chips_are_in_order_with_drink_this_year_after_ready():
    html = CELLAR_HTML.read_text()
    chips = re.search(r'<div id="chips".*?</div>', html, re.S).group(0)
    assert re.findall(r'data-filter="(\w+)"', chips) == [
        "all",
        "ready",
        "urgent",
        "past",
        "aging",
        "unknown",
    ]
    assert "Drink this year" in chips and "No window" in chips


def test_the_counts_include_drink_this_year_and_no_window():
    page(
        equals(
            "filterCounts(allWines, 2026)",
            {"all": 5, "ready": 2, "urgent": 1, "past": 1, "aging": 1, "unknown": 1},
            "the counts do not describe the cellar",
        )
    )


@pytest.mark.parametrize(
    ("chip", "expected"),
    [("urgent", ["Rioja"]), ("unknown", ["Mystery"]), ("ready", ["Barolo", "Rioja"])],
)
def test_the_new_chips_select_their_bottles(chip, expected):
    page(
        equals(
            f"selectWines(allWines, {{filter: '{chip}', year: 2026}}).map((w) => w.Wine)",
            expected,
            f"the {chip} chip chose the wrong bottles",
        )
    )


def test_drink_this_year_lights_only_its_bottles():
    page(
        equals(
            "rackRequest(allWines, ledRacks, {filter: 'urgent', term: '', year: 2026})",
            {"service": "highlight_bottles", "data": {"bottles": ["Rioja"]}},
            "the racks would not show this year's bottles",
        )
    )


# --------------------------------------------------------------------------
# Overview, Lights off and Link lighting
# --------------------------------------------------------------------------
def test_overview_asks_for_the_overview_and_drops_a_waiting_update():
    page(
        "setFilter('ready'); syncRacks();\n"
        "document.getElementById('overview-racks').dispatch('click');\n"
        + later(equals(URLS, ["cellar_tracker/show_overview"], "a stale highlight followed"), 700)
    )


def test_lights_off_turns_the_racks_off_and_drops_a_waiting_update():
    page(
        "setFilter('ready'); syncRacks();\n"
        "document.getElementById('lights-off').dispatch('click');\n"
        + later(
            equals(URLS, ["cellar_tracker/turn_off_racks"], "the racks were not put out")
            + equals("posted[0].body", {}, "turn_off_racks takes nothing"),
            700,
        )
    )


def test_overview_and_lights_off_work_with_lighting_unlinked():
    """Explicit buttons are explicit: unlinking only stops the following."""
    page(
        "document.getElementById('overview-racks').dispatch('click');\n"
        "document.getElementById('lights-off').dispatch('click');\n"
        + equals(
            URLS,
            ["cellar_tracker/show_overview", "cellar_tracker/turn_off_racks"],
            "the buttons did nothing with lighting unlinked",
        ),
        light=False,
    )


def test_unlinking_stops_following_and_asks_for_nothing():
    page(
        "setFilter('ready'); syncRacks();\n"
        "const link = document.getElementById('light-racks');\n"
        "link.dispatch('click');\n"
        + equals("lightRacks", False, "the link did not switch")
        + equals("link.getAttribute('aria-pressed')", "false", "the link did not say so")
        + equals("stored.cellartracker_light_racks", "off", "the choice was not remembered")
        + "setFilter('past'); syncRacks();\n"
        + later(equals("posted.length", 0, "an unlinked page changed the racks"), 700)
    )


def test_linking_again_puts_the_list_on_the_racks():
    page(
        "setFilter('ready');\n"
        "document.getElementById('light-racks').dispatch('click');\n"
        + later(
            equals(URLS, ["cellar_tracker/highlight_bottles"], "linking did not follow the list")
            + equals("posted[0].body", {"bottles": ["Barolo", "Rioja"]}, "wrong bottles"),
            700,
        ),
        light=False,
    )


def test_the_buttons_say_when_home_assistant_refused():
    page(
        "const off = document.getElementById('lights-off');\n"
        "off.dispatch('click');\n"
        + later(
            check(
                "String(off.getAttribute('data-feedback')).indexOf('Could not') === 0",
                "a refused lights off claimed success",
            )
        ),
        service_ok=False,
    )


def test_the_controls_appear_only_with_led_racks():
    for racks, hidden in ((RACKS, False), ([], True)):
        run_js(
            later(
                equals(
                    "document.getElementById('lighting').hidden",
                    hidden,
                    f"the lighting controls hidden should be {hidden}",
                ),
                40,
            ),
            wines=cellar(),
            racks=racks,
            rack_shapes=[RACK_1] if racks else [],
        )


# --------------------------------------------------------------------------
# Opening the page never lights the racks
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "storage",
    [
        None,
        {"cellartracker_light_racks": "on", "cellartracker_rack_map": "open"},
        {"cellartracker_map_rack": "Rack 2", "cellartracker_map_zoom": "zoom"},
    ],
)
def test_opening_the_page_sends_nothing_to_the_racks(storage):
    run_js(
        later(equals("posted.length", 0, "loading the page changed the racks"), 900),
        wines=cellar(),
        racks=RACKS,
        rack_shapes=[RACK_1, RACK_2],
        lighting=OVERVIEW,
        storage=storage,
    )


def test_reading_the_lighting_again_sends_nothing():
    loaded("refreshLighting();\n" + later(equals("posted.length", 0, "a poll lit the racks")))


# --------------------------------------------------------------------------
# What each rack is showing
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("rack", "seconds", "expected"),
    [
        (status("R", "off"), None, {"label": "Off", "detail": ""}),
        (
            status("R", "overview", lit_bins=37),
            None,
            {"label": "Overview", "detail": "37 bins lit"},
        ),
        (status("R", "highlight", lit_bins=1), None, {"label": "Filtered", "detail": "1 bin lit"}),
        (
            status(
                "R",
                "locate",
                bin="H7",
                lit_bins=1,
                bottles=[{"wine": "Barolo", "vintage": 2016}],
                seconds_left=102,
            ),
            102,
            {"label": "Locating H7", "detail": "2016 Barolo · 1:42 left"},
        ),
        (
            status("R", "locate", bin="A2", bottles=[]),
            None,
            {"label": "Locating A2", "detail": "Empty bin · held"},
        ),
        (
            status("R", "locate", bin="C1", bottles=[{"wine": "Cava", "vintage": None}]),
            None,
            {"label": "Locating C1", "detail": "Cava · held"},
        ),
        (
            status("R", "manual"),
            None,
            {"label": "Manual control", "detail": "Rows set by hand"},
        ),
    ],
)
def test_each_state_reads_as_a_sentence(rack, seconds, expected):
    page(
        equals(
            f"lightingSummary({json.dumps(rack)}, {json.dumps(seconds)})",
            expected,
            "the status line is wrong",
        )
    )


@pytest.mark.parametrize(
    ("seconds", "text"), [(0, "0:00"), (9, "0:09"), (102, "1:42"), (3600, "60:00")]
)
def test_remaining_time_is_minutes_and_seconds(seconds, text):
    page(equals(f"formatRemaining({seconds})", text, "wrong countdown"))


def test_the_panel_shows_every_rack_as_the_endpoint_describes_it():
    lighting = {
        "racks": [
            status(
                "Rack 1",
                "locate",
                bin="A1",
                lit_bins=1,
                bottles=[{"wine": "Barolo", "vintage": 2016}],
                seconds_left=90,
                until="2026-12-15T18:02:00+00:00",
            ),
            status("Rack 2", "highlight", lit_bins=4),
        ]
    }
    loaded(
        "const rows = document.getElementById('rack-status').children;\n"
        + equals("rows.length", 2, "one row per rack")
        + equals(
            "rows.map((r) => r.getAttribute('data-state'))",
            ["locate", "highlight"],
            "the rows do not carry their state",
        )
        + equals(
            "rows[0].children[1].children.map((c) => c.textContent)",
            ["Rack 1", "Locating A1", "2016 Barolo · 1:30 left"],
            "the locator is not described",
        )
        + equals(
            "rows[1].children[1].children.map((c) => c.textContent)",
            ["Rack 2", "Filtered", "4 bins lit"],
            "the highlight is not described",
        ),
        lighting=lighting,
    )


def test_an_older_integration_without_the_endpoint_still_shows_the_buttons():
    loaded(
        equals("document.getElementById('lighting').hidden", False, "the controls vanished")
        + equals(
            "document.getElementById('rack-status').children.length",
            0,
            "a status was invented",
        ),
        lighting=None,
    )


def test_a_rack_under_manual_control_offers_its_way_back():
    lighting = {
        "racks": [
            status("Rack 1", "manual", manual_switch="switch.renamed_r1"),
            status("Rack 2", "overview", lit_bins=2),
        ]
    }
    loaded(
        "const row = document.getElementById('rack-status').children[0];\n"
        "const back = row.children.find((c) => c.tagName === 'BUTTON');\n"
        + check("back && back.textContent === 'Back to automatic'", "no way back offered")
        + "back.dispatch('click');\n"
        + equals(
            "posted.map((p) => [p.url, p.body])",
            [["/api/services/switch/turn_off", {"entity_id": "switch.renamed_r1"}]],
            "the rack's own switch was not turned off",
        ),
        lighting=lighting,
    )


def test_manual_control_without_a_known_switch_offers_nothing_to_tap():
    lighting = {"racks": [status("Rack 1", "manual"), status("Rack 2", "off")]}
    loaded(
        "const row = document.getElementById('rack-status').children[0];\n"
        + equals(
            "row.children.filter((c) => c.tagName === 'BUTTON').length",
            0,
            "a button with nothing to switch",
        ),
        lighting=lighting,
    )


def test_a_request_reads_the_lighting_again():
    page(
        "fetched.length = 0;\n"
        "document.getElementById('lights-off').dispatch('click');\n"
        + later(
            check(
                "fetched.some((u) => u.indexOf('/api/cellartracker/lighting') === 0)",
                "the status was not refreshed after a request",
            ),
            900,
        )
    )


# --------------------------------------------------------------------------
# The rack map
# --------------------------------------------------------------------------
MAP = """
const map = () => document.getElementById('rack-map');
const rackGrid = (i) => map().children[i].children[1];
const cellButton = (i, bin) => rackGrid(i).children.find(
    (el) => el.tagName === 'BUTTON' && String(el.title).indexOf(' ' + bin + ':') !== -1);
"""


def test_the_located_bin_is_marked_on_the_map():
    lighting = {
        "racks": [
            status("Rack 1", "locate", bin="B2", lit_bins=1, seconds_left=60),
            status("Rack 2", "overview", lit_bins=2),
        ]
    }
    loaded(
        MAP
        + "mapOpen = true; renderMap();\n"
        + check("cellButton(0, 'B2').classList.contains('located')", "B2 is not marked")
        + check("!cellButton(0, 'A1').classList.contains('located')", "A1 is marked too")
        + check(
            "!rackGrid(1).children.some((c) => c.classList.contains('located'))",
            "a bin on the other rack is marked",
        ),
        lighting=lighting,
    )


def test_a_filtered_out_bin_keeps_its_own_colour_dimmed():
    page(
        MAP
        + "mapOpen = true; setFilter('aging');\n"
        + check(
            "cellButton(0, 'A1').className.split(' ').indexOf('was-ready') !== -1",
            "the filtered-out bin lost its colour",
        )
        + check(
            "cellButton(0, 'A1').className.split(' ').indexOf('state-other') !== -1",
            "the filtered-out bin is not marked as such",
        )
    )


def test_a_gap_is_drawn_and_cannot_be_tapped():
    page(
        MAP
        + "mapOpen = true; renderMap();\n"
        + "const gap = rackGrid(1).children.find((c) => c.classList.contains('gap')"
        + " || String(c.className).indexOf('gap') !== -1);\n"
        + check("gap && gap.disabled", "the gap is tappable")
        + check("gap.getAttribute('aria-hidden') !== 'true'", "the gap is hidden")
    )


def test_one_rack_can_be_chosen_and_is_remembered():
    page(
        MAP
        + "mapOpen = true; chooseMapRack('Rack 2');\n"
        + equals(
            "map().children.filter((c) => c.tagName === 'SECTION').length",
            1,
            "only the chosen rack should be drawn",
        )
        + equals("map().children[0].children[0].textContent.indexOf('Rack 2')", 0, "wrong rack")
        + equals("stored.cellartracker_map_rack", "Rack 2", "the rack was not remembered")
        + "chooseMapRack('all');\n"
        + equals(
            "map().children.filter((c) => c.tagName === 'SECTION').length",
            2,
            "all racks should come back",
        )
    )


def test_a_remembered_rack_and_zoom_come_back():
    loaded(
        equals("mapOpen", True, "the map view was not restored")
        + equals("mapRack", "Rack 2", "the rack was not restored")
        + equals("mapZoom", True, "the zoom was not restored"),
        storage={
            "cellartracker_rack_map": "open",
            "cellartracker_map_rack": "Rack 2",
            "cellartracker_map_zoom": "zoom",
        },
    )


def test_a_rack_that_is_gone_falls_back_to_all():
    loaded(
        equals("mapRack", "all", "a rack that no longer exists was kept"),
        storage={"cellartracker_map_rack": "Rack 9"},
    )


def test_zooming_gives_every_bin_a_thumb_sized_column():
    page(
        MAP
        + "mapOpen = true; setZoom(true);\n"
        + check(
            "rackGrid(0).style.gridTemplateColumns.indexOf('44px') !== -1",
            "a zoomed bin is smaller than a thumb",
        )
        + equals("stored.cellartracker_map_zoom", "zoom", "the zoom was not remembered")
        + "setZoom(false);\n"
        + check(
            "rackGrid(0).style.gridTemplateColumns.indexOf('44px') === -1",
            "fit should fit, not zoom",
        )
    )


def test_a_phone_starts_zoomed_and_a_desktop_does_not():
    for width, zoomed in ((360, True), (1440, False)):
        loaded(equals("mapZoom", zoomed, f"zoom at {width}px"), width=width)


def test_the_list_and_the_map_are_two_views():
    page(
        "showView('map');\n"
        + equals("mapOpen", True, "the map view did not open")
        + equals("document.getElementById('list').hidden", True, "the list is still showing")
        + equals(
            "document.getElementById('view-map').getAttribute('aria-pressed')",
            "true",
            "the map button does not say it is on",
        )
        + equals("stored.cellartracker_rack_map", "open", "the view was not remembered")
        + "showView('list');\n"
        + equals("document.getElementById('list').hidden", False, "the list did not come back")
        + equals("document.getElementById('rack-map').hidden", True, "the map stayed")
    )


# --------------------------------------------------------------------------
# Theme
# --------------------------------------------------------------------------
@pytest.mark.parametrize(("dark", "theme"), [(True, "dark"), (False, "light")])
def test_the_page_follows_home_assistants_theme(dark, theme):
    loaded(
        equals(
            "document.documentElement.getAttribute('data-theme')",
            theme,
            "the Home Assistant theme was not followed",
        ),
        hass_dark=dark,
    )


def test_outside_home_assistant_the_system_theme_decides():
    loaded(
        equals(
            "document.documentElement.getAttribute('data-theme')",
            None,
            "a theme was forced without Home Assistant",
        )
    )


def test_motion_is_only_for_those_who_have_not_asked_for_less():
    """The breathing outline sits inside a no-preference block, nowhere else."""
    css = re.search(r"<style>(.*)</style>", CELLAR_HTML.read_text(), re.S).group(1)
    assert "@keyframes" in css
    opener = "@media (prefers-reduced-motion: no-preference) {"
    outside, rest = "", css
    while opener in rest:
        before, rest = rest.split(opener, 1)
        outside += before
        depth = 1
        for at, char in enumerate(rest):
            depth += {"{": 1, "}": -1}.get(char, 0)
            if depth == 0:
                rest = rest[at + 1 :]
                break
    outside += rest
    assert "animation:" not in outside
    assert "@keyframes" not in outside


def test_the_breathing_lasts_two_seconds_like_the_boards():
    css = pathlib.Path(CELLAR_HTML).read_text()
    assert re.search(r"animation:\s*locate-breathe\s+2s", css)


# --------------------------------------------------------------------------
# Codex on #55: an open drawer follows the lighting
# --------------------------------------------------------------------------
LIT_ROW = """
function openCard(name) {
    const card = document.getElementById('list').children.find(
        (el) => el.children[0].children[0].textContent === name);
    card.children[0].dispatch('click');
    return card;
}
function litShown(card) {
    const facts = card.children[1].children[0].children;
    const dd = facts.find((el) => el.textContent === 'Lit now');
    return Boolean(dd) && !dd.hidden;
}
function lightingIs(racks) { rackLighting = racks; followLocated(); }
"""


def test_an_open_drawer_says_lit_now_once_its_bin_is_located():
    page(
        LIT_ROW
        + "const card = openCard('Barolo');\n"
        + check("!litShown(card)", "said lit before anything was located")
        + f"lightingIs({json.dumps([status('Rack 1', 'locate', bin='A1')])});\n"
        + check("litShown(card)", "the open drawer did not pick up the locate")
        + f"lightingIs({json.dumps([status('Rack 1', 'off')])});\n"
        + check("!litShown(card)", "the open drawer still says lit after lights off")
        + equals("card.getAttribute('data-open')", "true", "the drawer was closed")
    )


# --------------------------------------------------------------------------
# Reads that cross: only the newest answer counts
# --------------------------------------------------------------------------
# Every /lighting read waits until the test answers it, and every timer the
# page sets is tracked, so a test can deliver answers out of order and count
# the polls left behind.
SLOW = """
const reads = [];
const passThrough = globalThis.fetch;
globalThis.fetch = (url, options) => {
    if (String(url).indexOf('/lighting') === -1) return passThrough(url, options);
    return new Promise((resolve, reject) => reads.push({
        answer(racks) { resolve({ ok: true, status: 200, json: async () => ({ racks }) }); },
        fail() { reject(new Error('network')); },
    }));
};
const live = new Map();
const realSet = globalThis.setTimeout;
const realClear = globalThis.clearTimeout;
globalThis.setTimeout = (fn, ms) => {
    const timer = realSet(() => { live.delete(timer); fn(); }, ms);
    live.set(timer, fn);
    return timer;
};
globalThis.clearTimeout = (timer) => { live.delete(timer); realClear(timer); };
const pollsWaiting = () => [...live.values()].filter(
    (fn) => fn === pollLighting || fn === refreshLighting).length;
const shownState = () => (rackLighting || []).map((rack) => rack.state).join(',');
const until = (ms, js) => realSet(() => { js(); if (failures) process.exit(1); }, ms);
"""


def until(ms: int, js: str) -> str:
    """Run `js` after `ms` of real time, on the page's own clock."""
    return f"until({ms}, () => {{\n{js}\n}});\n"


STALE_LOCATE = [status("Rack 1", "locate", bin="A1", seconds_left=60), status("Rack 2", "overview")]


@pytest.mark.parametrize(
    ("press", "fresh"),
    [
        ("document.getElementById('lights-off').dispatch('click')", "off"),
        ("document.getElementById('overview-racks').dispatch('click')", "overview"),
        ("locate({ Location: 'Rack 1', Bin: 'B2' })", "locate"),
    ],
    ids=["lights-off", "overview", "locate"],
)
def test_a_read_started_before_a_button_cannot_overwrite_the_newer_one(press, fresh):
    racks = [
        status("Rack 1", fresh, bin="B2" if fresh == "locate" else None),
        status("Rack 2", fresh),
    ]
    page(
        SLOW
        + "refreshLighting();\n"
        + f"{press};\n"
        + until(
            700,
            equals("reads.length", 2, "the button was not followed by a read")
            + f"reads[1].answer({json.dumps(racks)});\n"
            + until(
                20,
                "reads[0].answer("
                + json.dumps(STALE_LOCATE)
                + ");\n"
                + until(
                    20,
                    equals(
                        "shownState()",
                        f"{fresh},{fresh}",
                        "the older answer replaced the newer one",
                    )
                    + equals("pollsWaiting()", 1, "more than one poll is waiting"),
                ),
            ),
        )
    )


def test_a_failed_older_read_does_not_blank_the_newer_answer():
    page(
        SLOW
        + "refreshLighting();\n"
        + "refreshLighting();\n"
        + "reads[1].answer("
        + json.dumps(OVERVIEW["racks"])
        + ");\n"
        + until(
            20,
            "reads[0].fail();\n"
            + until(
                20,
                equals("shownState()", "overview,overview", "an older failure blanked the status")
                + equals("pollsWaiting()", 1, "more than one poll is waiting"),
            ),
        )
    )


def test_crossing_reads_leave_one_poll_waiting():
    page(
        SLOW
        + "refreshLighting(); refreshLighting(); refreshLighting();\n"
        + "reads.forEach((read) => read.answer("
        + json.dumps(OVERVIEW["racks"])
        + "));\n"
        + until(20, equals("pollsWaiting()", 1, "more than one poll is waiting"))
    )


# --------------------------------------------------------------------------
# The map follows the lighting without being rebuilt
# --------------------------------------------------------------------------
def test_an_open_bottle_on_the_map_stays_open_when_its_bin_is_located():
    page(
        MAP
        + LIT_ROW
        + "mapOpen = true; renderMap();\n"
        + "cellButton(0, 'A1').dispatch('click');\n"
        + "const detail = map().children[0].children[2];\n"
        + "const card = detail.children[1];\n"
        + "card.children[0].dispatch('click');\n"
        + equals("card.getAttribute('data-open')", "true", "the bottle did not open")
        + f"lightingIs({json.dumps([status('Rack 1', 'locate', bin='A1')])});\n"
        + check("map().children[0].children[2] === detail", "the bin's bottles were redrawn")
        + check("detail.children[1] === card", "the open bottle was replaced")
        + equals("card.getAttribute('data-open')", "true", "the open bottle was closed")
        + check("litShown(card)", "the open bottle does not say lit now")
        + check("cellButton(0, 'A1').classList.contains('located')", "A1 is not marked located")
        + check(
            "/lit now/.test(cellButton(0, 'A1').getAttribute('aria-label'))",
            "A1 does not say lit now to a screen reader",
        )
        + f"lightingIs({json.dumps([status('Rack 1', 'locate', bin='B2')])});\n"
        + check("!cellButton(0, 'A1').classList.contains('located')", "A1 is still marked")
        + check(
            "!/lit now/.test(cellButton(0, 'A1').getAttribute('aria-label'))",
            "A1 still says lit now",
        )
        + check("cellButton(0, 'B2').classList.contains('located')", "B2 is not marked")
        + check("!litShown(card)", "the open bottle still says lit now")
        + equals("card.getAttribute('data-open')", "true", "the open bottle was closed")
    )


def test_the_zoomed_map_keeps_its_sideways_scroll_across_a_filter():
    page(
        MAP
        + "mapOpen = true; setZoom(true);\n"
        + "rackGrid(0).scrollLeft = 300;\n"
        + "rackGrid(1).scrollLeft = 40;\n"
        + "setFilter('aging');\n"
        + equals("rackGrid(0).scrollLeft", 300, "rack 1 scrolled back to the start")
        + equals("rackGrid(1).scrollLeft", 40, "rack 2 scrolled back to the start")
        + "setFilter('all');\n"
        + equals("rackGrid(0).scrollLeft", 300, "rack 1 lost its place on the second redraw")
    )


def test_a_newly_located_bin_still_scrolls_into_view_on_the_zoomed_map():
    page(
        MAP
        + LIT_ROW
        + "mapOpen = true; setZoom(true);\n"
        + "rackGrid(0).scrollLeft = 300;\n"
        + "let scrolled = null;\n"
        + "const button = cellButton(0, 'A1');\n"
        + "button.scrollIntoView = (how) => { scrolled = how; };\n"
        + f"lightingIs({json.dumps([status('Rack 1', 'locate', bin='A1')])});\n"
        + check("scrolled !== null", "the newly located bin was not scrolled to")
        + "scrolled = null;\n"
        + f"lightingIs({json.dumps([status('Rack 1', 'locate', bin='A1')])});\n"
        + check("scrolled === null", "the same located bin pulled the map back")
    )


# --------------------------------------------------------------------------
# Locators on both racks: the map goes to the one that just changed
# --------------------------------------------------------------------------
SCROLLS = """
const scrolledTo = [];
function watchScrolls() {
    [0, 1].forEach((i) => rackGrid(i).children.forEach((button) => {
        button.scrollIntoView = () => scrolledTo.push(button.title.split(':')[0]);
    }));
}
"""


def test_a_new_locate_on_rack_1_is_scrolled_to_while_rack_2_keeps_its_own():
    rack_2_only = [status("Rack 1", "overview"), status("Rack 2", "locate", bin="A1")]
    both = [status("Rack 1", "locate", bin="C4"), status("Rack 2", "locate", bin="A1")]
    page(
        MAP
        + LIT_ROW
        + SCROLLS
        + "mapOpen = true; setZoom(true); watchScrolls();\n"
        + f"lightingIs({json.dumps(rack_2_only)});\n"
        + equals("scrolledTo", ["Rack 2 A1"], "rack 2's locate was not scrolled to")
        + f"lightingIs({json.dumps(both)});\n"
        + equals(
            "scrolledTo",
            ["Rack 2 A1", "Rack 1 C4"],
            "the map went to rack 2 instead of rack 1's new locate",
        )
        + check("cellButton(0, 'C4').classList.contains('located')", "C4 is not marked")
        + check("cellButton(1, 'A1').classList.contains('located')", "rack 2's A1 lost its mark")
    )


def test_a_new_locate_on_rack_2_is_scrolled_to_while_rack_1_keeps_its_own():
    rack_1_only = [status("Rack 1", "locate", bin="C4"), status("Rack 2", "overview")]
    both = [status("Rack 1", "locate", bin="C4"), status("Rack 2", "locate", bin="A2")]
    page(
        MAP
        + LIT_ROW
        + SCROLLS
        + "mapOpen = true; setZoom(true); watchScrolls();\n"
        + f"lightingIs({json.dumps(rack_1_only)});\n"
        + f"lightingIs({json.dumps(both)});\n"
        + equals("scrolledTo", ["Rack 1 C4", "Rack 2 A2"], "the map did not go to rack 2")
        + "lightingIs("
        + json.dumps(both)
        + ");\n"
        + equals("scrolledTo", ["Rack 1 C4", "Rack 2 A2"], "an unchanged poll moved the map")
    )


def test_a_locator_ending_on_one_rack_does_not_pull_the_map_to_the_other():
    both = [status("Rack 1", "locate", bin="C4"), status("Rack 2", "locate", bin="A1")]
    rack_1_ends = [status("Rack 1", "overview"), status("Rack 2", "locate", bin="A1")]
    page(
        MAP
        + LIT_ROW
        + SCROLLS
        + "mapOpen = true; setZoom(true); watchScrolls();\n"
        + f"lightingIs({json.dumps(both)});\n"
        + "scrolledTo.length = 0;\n"
        + f"lightingIs({json.dumps(rack_1_ends)});\n"
        + equals("scrolledTo", [], "an ending locator scrolled the map to the other rack")
    )


def test_a_locate_on_a_rack_left_off_the_map_is_scrolled_to_when_it_is_chosen():
    both = [status("Rack 1", "locate", bin="C4"), status("Rack 2", "locate", bin="A1")]
    page(
        MAP
        + LIT_ROW
        + "const scrolled = [];\n"
        + "const make = document.createElement;\n"
        + "document.createElement = (tag) => {\n"
        + "    const el = make(tag);\n"
        + "    el.scrollIntoView = () => scrolled.push(String(el.title).split(':')[0]);\n"
        + "    return el;\n"
        + "};\n"
        + "mapOpen = true; setZoom(true); chooseMapRack('Rack 1');\n"
        + f"lightingIs({json.dumps(both)});\n"
        + equals("scrolled", ["Rack 1 C4"], "rack 1's locate was not scrolled to")
        + "chooseMapRack('Rack 2');\n"
        + equals("scrolled", ["Rack 1 C4", "Rack 2 A1"], "rack 2's locate counted as seen")
        + "chooseMapRack('Rack 2');\n"
        + equals("scrolled", ["Rack 1 C4", "Rack 2 A1"], "a redraw went back to it")
    )


# --------------------------------------------------------------------------
# Map -> List -> Map keeps each rack where it was scrolled
# --------------------------------------------------------------------------
# A browser reads scrollLeft as 0 once the map is hidden, so the fake grids
# do the same: the page has to note where each rack was before it hides it.
BROWSER_SCROLL = """
function browserScroll() {
    [0, 1].forEach((i) => {
        const grid = rackGrid(i);
        let left = 0;
        Object.defineProperty(grid, 'scrollLeft', {
            get: () => (map().hidden ? 0 : left),
            set: (value) => { left = value; },
        });
    });
}
"""


def test_the_map_keeps_its_scroll_across_a_trip_to_the_list():
    lit = [status("Rack 1", "locate", bin="C4"), status("Rack 2", "overview")]
    page(
        MAP
        + LIT_ROW
        + BROWSER_SCROLL
        + "mapOpen = true; setZoom(true);\n"
        + f"lightingIs({json.dumps(lit)});\n"
        + "browserScroll();\n"
        + "rackGrid(0).scrollLeft = 300; rackGrid(1).scrollLeft = 40;\n"
        + "showView('list');\n"
        + "const scrolled = [];\n"
        + "const make = document.createElement;\n"
        + "document.createElement = (tag) => {\n"
        + "    const el = make(tag);\n"
        + "    el.scrollIntoView = () => scrolled.push(String(el.title).split(':')[0]);\n"
        + "    return el;\n"
        + "};\n"
        + "showView('map');\n"
        + equals("rackGrid(0).scrollLeft", 300, "rack 1 went back to the start")
        + equals("rackGrid(1).scrollLeft", 40, "rack 2 went back to the start")
        + equals("scrolled", [], "the located bin pulled the map away from where it was")
        + "browserScroll(); rackGrid(0).scrollLeft = 120;\n"
        + "showView('list'); showView('map');\n"
        + equals("rackGrid(0).scrollLeft", 120, "the second trip lost the newer position")
    )


def test_a_bin_located_while_the_list_was_shown_is_scrolled_to_on_return():
    first = [status("Rack 1", "locate", bin="A1"), status("Rack 2", "overview")]
    later_locate = [status("Rack 1", "locate", bin="C4"), status("Rack 2", "overview")]
    page(
        MAP
        + LIT_ROW
        + BROWSER_SCROLL
        + "mapOpen = true; setZoom(true);\n"
        + f"lightingIs({json.dumps(first)});\n"
        + "browserScroll(); rackGrid(0).scrollLeft = 300;\n"
        + "showView('list');\n"
        + f"lightingIs({json.dumps(later_locate)});\n"
        + "const scrolled = [];\n"
        + "const make = document.createElement;\n"
        + "document.createElement = (tag) => {\n"
        + "    const el = make(tag);\n"
        + "    el.scrollIntoView = () => scrolled.push(String(el.title).split(':')[0]);\n"
        + "    return el;\n"
        + "};\n"
        + "showView('map');\n"
        + equals("scrolled", ["Rack 1 C4"], "the bin located meanwhile was not scrolled to")
    )
