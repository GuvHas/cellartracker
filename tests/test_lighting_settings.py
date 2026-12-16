"""Rack brightness, lighting presets and the Ambient picture (0.0.47).

Pure rules, no Home Assistant: what a preset sets, which preset a rack's
settings show as, what the options accept, and what the Ambient overview
looks like. The boards' side - how a level scales each pixel - is in
tests/cpp.
"""

from __future__ import annotations

import pytest

from cellar_tracker.lighting import (
    CUSTOM,
    DEFAULT_AMBIENT_RGB,
    DEFAULT_PRESET_LEVELS,
    PRESETS,
    STYLE_AMBIENT,
    STYLE_COLOURS,
    LightingSettings,
    apply_change,
    options_errors,
    overview_picture,
    preset_of,
)
from cellar_tracker.racks import AMBIENT, STATES, Rack, ambient_grid

LEVELS = dict(DEFAULT_PRESET_LEVELS)


def test_the_presets_and_their_defaults():
    assert PRESETS == ("night", "ambient", "normal", "presentation", "full")
    assert DEFAULT_PRESET_LEVELS == {
        "night": 10,
        "ambient": 25,
        "normal": 50,
        "presentation": 80,
        "full": 100,
    }
    assert DEFAULT_AMBIENT_RGB == (255, 140, 40)


def test_a_new_rack_is_full_brightness_colours_as_before():
    settings = LightingSettings()
    assert (settings.brightness, settings.locator_brightness, settings.style) == (
        100,
        100,
        STYLE_COLOURS,
    )
    assert preset_of(settings, LEVELS) == "full"


@pytest.mark.parametrize("preset", PRESETS)
def test_every_preset_sets_its_level_and_style_and_shows_as_itself(preset):
    settings = apply_change(LightingSettings(), LEVELS, preset=preset)
    assert settings.brightness == LEVELS[preset]
    assert settings.style == (STYLE_AMBIENT if preset == "ambient" else STYLE_COLOURS)
    assert preset_of(settings, LEVELS) == preset


def test_a_preset_leaves_the_locator_level_alone():
    settings = apply_change(LightingSettings(), LEVELS, locator_brightness=40)
    settings = apply_change(settings, LEVELS, preset="night")
    assert settings.locator_brightness == 40


def test_moving_the_slider_off_a_preset_is_custom_and_keeps_the_style():
    ambient = apply_change(LightingSettings(), LEVELS, preset="ambient")
    moved = apply_change(ambient, LEVELS, brightness=30)
    assert moved.style == STYLE_AMBIENT
    assert preset_of(moved, LEVELS) == CUSTOM
    colours = apply_change(LightingSettings(), LEVELS, brightness=30)
    assert colours.style == STYLE_COLOURS
    assert preset_of(colours, LEVELS) == CUSTOM


def test_ambient_at_a_colour_presets_level_is_still_custom():
    """Ambient is its own style: at 50 % it is not Normal."""
    settings = apply_change(LightingSettings(), LEVELS, preset="ambient")
    settings = apply_change(settings, LEVELS, brightness=50)
    assert preset_of(settings, LEVELS) == CUSTOM


def test_a_preset_with_a_brightness_takes_the_brightness():
    settings = apply_change(LightingSettings(), LEVELS, preset="normal", brightness=60)
    assert (settings.brightness, settings.style) == (60, STYLE_COLOURS)
    assert preset_of(settings, LEVELS) == CUSTOM


@pytest.mark.parametrize("level", [1, 100])
def test_the_boundaries_are_accepted(level):
    settings = apply_change(
        LightingSettings(), LEVELS, brightness=level, locator_brightness=level
    )
    assert (settings.brightness, settings.locator_brightness) == (level, level)


@pytest.mark.parametrize("level", [0, 101, -5])
def test_a_level_outside_1_to_100_is_refused(level):
    with pytest.raises(ValueError):
        apply_change(LightingSettings(), LEVELS, brightness=level)
    with pytest.raises(ValueError):
        apply_change(LightingSettings(), LEVELS, locator_brightness=level)


def test_custom_and_unknown_presets_are_refused():
    with pytest.raises(ValueError):
        apply_change(LightingSettings(), LEVELS, preset=CUSTOM)
    with pytest.raises(ValueError):
        apply_change(LightingSettings(), LEVELS, preset="disco")


def test_a_change_needs_something_to_change():
    with pytest.raises(ValueError):
        apply_change(LightingSettings(), LEVELS)


def test_preset_levels_changed_in_options_move_the_match():
    settings = apply_change(LightingSettings(), LEVELS, preset="night")
    assert preset_of(settings, {**LEVELS, "night": 15}) == CUSTOM
    assert preset_of(LightingSettings(brightness=15), {**LEVELS, "night": 15}) == "night"


# --------------------------------------------------------------------------
# Options
# --------------------------------------------------------------------------
def test_the_default_options_are_valid():
    assert options_errors(LEVELS, DEFAULT_AMBIENT_RGB) == {}


def test_two_colour_presets_at_the_same_level_are_refused():
    errors = options_errors({**LEVELS, "normal": 10}, DEFAULT_AMBIENT_RGB)
    assert errors == {"normal": "duplicate_preset_level"}


def test_ambient_may_share_a_level_with_a_colour_preset():
    assert options_errors({**LEVELS, "ambient": 50}, DEFAULT_AMBIENT_RGB) == {}


@pytest.mark.parametrize("level", [0, 101])
def test_a_preset_level_outside_1_to_100_is_refused(level):
    assert options_errors({**LEVELS, "full": level}, DEFAULT_AMBIENT_RGB) == {
        "full": "preset_level_range"
    }


def test_an_all_black_ambient_colour_is_refused():
    assert options_errors(LEVELS, (0, 0, 0)) == {"ambient_rgb": "ambient_black"}


def test_an_ambient_channel_outside_0_to_255_is_refused():
    assert options_errors(LEVELS, (256, 0, 0)) == {"ambient_rgb": "ambient_range"}


# --------------------------------------------------------------------------
# The Ambient picture
# --------------------------------------------------------------------------
def test_ambient_is_a_state_letter_the_integration_never_ranks():
    assert AMBIENT == "W"
    assert AMBIENT not in STATES


def test_the_ambient_grid_lights_every_real_bin_and_leaves_the_gaps_dark():
    rack = Rack("Rack 9", rows=2, cols=3, missing=frozenset({(0, 1), (1, 2)}))
    assert ambient_grid(rack) == "W.W" + "WW."


def test_the_overview_picture_follows_the_style():
    rack = Rack("Rack 9", rows=1, cols=4)
    assert overview_picture(rack, ".RAP", STYLE_COLOURS) == ".RAP"
    assert overview_picture(rack, ".RAP", STYLE_AMBIENT) == "WWWW"
