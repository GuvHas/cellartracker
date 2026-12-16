"""The dashboard's Brightness panel (0.0.47).

Under the rack status: a preset per tap (Night, Ambient, Normal,
Presentation, Full), a brightness slider and a locator brightness slider,
for every rack at once or for one. It calls ``set_rack_lighting`` and shows
what /api/cellartracker/lighting says each rack is set to, or Mixed where the
racks differ.

A slider is the tricky part: a read of the lighting landing in the middle of
a drag must not snap it back, a drag sends while it pauses and once more on
release, never the same value twice, and the page reads the racks again
after.
"""

from __future__ import annotations

import json

from dashboard_js import check, equals, requires_node
from test_dashboard_redesign import URLS, later, loaded, page, status

pytestmark = requires_node


def rack(location, preset="full", brightness=100, locator=100, style="colours", **extra):
    fields = {
        "lit_bins": 3,
        "preset": preset,
        "style": style,
        "brightness": brightness,
        "effective_brightness": brightness,
        "power_limited": False,
        "locator_brightness": locator,
        "ambient_rgb": [255, 140, 40],
    }
    fields.update(extra)
    return status(location, "overview", **fields)


SAME = [rack("Rack 1", "night", 10), rack("Rack 2", "night", 10)]
MIXED = [rack("Rack 1", "night", 10, 100), rack("Rack 2", "full", 100, 60)]


def shown(racks) -> str:
    return f"rackLighting = {json.dumps(racks)}; renderLighting();\n"


BODIES = "posted.map((p) => p.body)"
PANEL = """
const panel = document.getElementById('brightness');
const level = document.getElementById('brightness-level');
const locatorLevel = document.getElementById('locator-level');
const presetButton = (name) => document.getElementById('brightness-presets').children
    .find((b) => b.getAttribute('data-preset') === name);
const targetButton = (label) => document.getElementById('brightness-target').children
    .find((b) => b.textContent === label);
const drag = (slider, ...values) => values.forEach((v) => { slider.value = String(v);
    slider.dispatch('input'); });
const release = (slider) => slider.dispatch('change');
"""


# --------------------------------------------------------------------------
# The rules, without the DOM
# --------------------------------------------------------------------------
def test_a_change_goes_to_every_rack_or_the_one_chosen():
    page(
        equals("brightnessTargets(['Rack 1', 'Rack 2'], '')", ["Rack 1", "Rack 2"], "every rack")
        + equals("brightnessTargets(['Rack 1', 'Rack 2'], 'Rack 2')", ["Rack 2"], "one rack")
        + equals(
            "brightnessTargets(['Rack 1', 'Rack 2'], 'Gone')",
            ["Rack 1", "Rack 2"],
            "a rack no longer configured falls back to every rack",
        )
    )


def test_every_rack_is_one_call_without_a_location():
    page(
        equals(
            "brightnessRequest(['Rack 1', 'Rack 2'], ['Rack 1', 'Rack 2'], {preset: 'night'})",
            {"service": "set_rack_lighting", "data": {"preset": "night"}},
            "every rack should be one call",
        )
        + equals(
            "brightnessRequest(['Rack 1', 'Rack 2'], ['Rack 2'], {brightness: 30})",
            {"service": "set_rack_lighting", "data": {"brightness": 30, "location": "Rack 2"}},
            "one rack should name it",
        )
    )


def test_racks_that_agree_show_their_setting():
    page(
        equals(
            f"brightnessShown({json.dumps(SAME)}, ['Rack 1', 'Rack 2'])",
            {
                "preset": "night",
                "brightness": 10,
                "brightnessRange": [10, 10],
                "locator": 100,
                "locatorRange": [100, 100],
                "effectiveRange": [10, 10],
                "limited": False,
            },
            "the shared setting",
        )
    )


def test_racks_that_differ_show_mixed():
    page(
        equals(
            f"brightnessShown({json.dumps(MIXED)}, ['Rack 1', 'Rack 2'])",
            {
                "preset": "mixed",
                "brightness": 10,
                "brightnessRange": [10, 100],
                "locator": 100,
                "locatorRange": [60, 100],
                "effectiveRange": [10, 100],
                "limited": False,
            },
            "differing racks should be mixed",
        )
        + equals(
            f"brightnessShown({json.dumps(MIXED)}, ['Rack 2']).preset",
            "full",
            "one rack is never mixed",
        )
    )


def test_an_integration_without_brightness_shows_no_panel():
    page(
        shown([status("Rack 1", "overview"), status("Rack 2", "overview")])
        + PANEL
        + check("panel.hidden", "the panel shows without settings to show")
    )


# --------------------------------------------------------------------------
# What the panel shows
# --------------------------------------------------------------------------
def test_the_panel_shows_the_racks_preset_and_levels():
    page(
        PANEL
        + shown(SAME)
        + check("!panel.hidden", "the panel is hidden")
        + equals("presetButton('night').getAttribute('aria-pressed')", "true", "night")
        + equals("presetButton('full').getAttribute('aria-pressed')", "false", "full")
        + equals("level.value", "10", "the brightness slider")
        + equals("document.getElementById('brightness-level-value').textContent", "10 %", "")
        + equals("locatorLevel.value", "100", "the locator slider")
        + equals("document.getElementById('brightness-summary').textContent", "Night", "")
    )


def test_a_slider_off_a_preset_shows_custom():
    page(
        PANEL
        + shown([rack("Rack 1", "custom", 33), rack("Rack 2", "custom", 33)])
        + equals("document.getElementById('brightness-summary').textContent", "Custom", "")
        + check(
            "['night','ambient','normal','presentation','full'].every((p) => "
            "presetButton(p).getAttribute('aria-pressed') === 'false')",
            "a preset is pressed off a preset",
        )
    )


def test_racks_that_differ_say_mixed_on_the_panel():
    page(
        PANEL
        + shown(MIXED)
        + equals("document.getElementById('brightness-summary').textContent", "Mixed", "")
        + equals(
            "document.getElementById('brightness-level-value').textContent", "Mixed · 10–100 %", ""
        )
        + equals(
            "document.getElementById('locator-level-value').textContent", "Mixed · 60–100 %", ""
        )
    )


def test_one_rack_chosen_shows_that_rack():
    page(
        PANEL
        + shown(MIXED)
        + "targetButton('Rack 2').dispatch('click');\n"
        + equals("document.getElementById('brightness-summary').textContent", "Full", "")
        + equals("level.value", "100", "Rack 2's brightness")
        + equals("targetButton('Rack 2').getAttribute('aria-pressed')", "true", "")
        + equals("stored['cellartracker_brightness_rack']", "Rack 2", "not remembered")
        + equals(URLS, [], "choosing a rack asked for something")
    )


# --------------------------------------------------------------------------
# What it asks for
# --------------------------------------------------------------------------
def test_a_preset_tap_sets_every_rack():
    page(
        PANEL
        + shown(SAME)
        + "presetButton('ambient').dispatch('click');\n"
        + equals(URLS, ["cellar_tracker/set_rack_lighting"], "")
        + equals(BODIES, [{"preset": "ambient"}], "")
    )


def test_a_preset_tap_with_one_rack_chosen_sets_that_rack():
    page(
        PANEL
        + shown(SAME)
        + "targetButton('Rack 1').dispatch('click');\n"
        + "presetButton('presentation').dispatch('click');\n"
        + equals(BODIES, [{"preset": "presentation", "location": "Rack 1"}], "")
    )


def test_a_drag_sends_once_on_release_with_the_final_value():
    page(
        PANEL
        + shown(SAME)
        + "drag(level, 20, 30, 45); release(level);\n"
        + equals(BODIES, [{"brightness": 45}], "a drag should send its final value once")
        + later(equals(BODIES, [{"brightness": 45}], "the pause sent it again"), 500)
    )


def test_a_drag_that_pauses_sends_and_release_does_not_repeat_it():
    page(
        PANEL
        + shown(SAME)
        + "drag(level, 20, 30);\n"
        + later(
            equals(BODIES, [{"brightness": 30}], "a pause should send the value")
            + "release(level);\n"
            + equals(BODIES, [{"brightness": 30}], "the release repeated the value"),
            500,
        )
    )


def test_the_locator_slider_sets_the_locator_brightness():
    page(
        PANEL
        + shown(SAME)
        + "drag(locatorLevel, 70); release(locatorLevel);\n"
        + equals(BODIES, [{"locator_brightness": 70}], "")
    )


def test_a_read_during_a_drag_does_not_snap_the_slider_back():
    page(
        PANEL
        + shown(SAME)
        + "drag(level, 60);\n"
        + shown(SAME)
        + equals("level.value", "60", "the read moved the slider under the finger")
        + equals("document.getElementById('brightness-level-value').textContent", "60 %", "")
        + "release(level);\n"
        + shown([rack("Rack 1", "custom", 60), rack("Rack 2", "custom", 60)])
        + equals("level.value", "60", "")
    )


def test_a_drag_drops_a_read_already_on_its_way():
    page(
        PANEL
        + shown(SAME)
        + "const before = lightingGeneration;\n"
        + "drag(level, 50);\n"
        + check("lightingGeneration > before", "a read started before the drag would still count")
    )


def test_after_a_release_the_racks_are_read_again():
    page(
        PANEL
        + shown(SAME)
        + "fetched.length = 0;\n"
        + "drag(level, 50); release(level);\n"
        + later(
            check(
                "fetched.some((url) => url.indexOf('/lighting') !== -1)",
                "the racks were not read after the change",
            ),
            800,
        )
    )


def test_opening_the_page_sets_nothing():
    loaded(
        PANEL + equals(URLS, [], "opening the page asked for something"),
        lighting={"racks": SAME},
    )


def test_the_locator_slider_is_called_locator_brightness():
    from dashboard_js import CELLAR_HTML

    html = CELLAR_HTML.read_text()
    assert "<span>Locator brightness</span>" in html
    assert "Located bottle" not in html


def test_the_effective_level_shows_only_while_the_budget_holds_a_rack_back():
    limited = [
        rack("Rack 1", "full", 80, effective_brightness=62, power_limited=True),
        rack("Rack 2", "full", 80, effective_brightness=62, power_limited=True),
    ]
    page(
        PANEL
        + shown(SAME)
        + check("document.getElementById('brightness-effective').hidden", "shown within budget")
        + shown(limited)
        + check("!document.getElementById('brightness-effective').hidden", "not shown")
        + equals(
            "document.getElementById('brightness-effective').textContent",
            "Effective 62 % · Power budget active",
            "",
        )
        + equals("document.getElementById('brightness-level-value').textContent", "80 %", "")
    )


def test_racks_held_back_differently_show_the_range():
    limited = [
        rack("Rack 1", "full", 100, effective_brightness=66, power_limited=True),
        rack("Rack 2", "ambient", 25, effective_brightness=16, power_limited=True, style="ambient"),
    ]
    page(
        PANEL
        + shown(limited)
        + equals(
            "document.getElementById('brightness-effective').textContent",
            "Effective 16–66 % · Power budget active",
            "",
        )
    )
