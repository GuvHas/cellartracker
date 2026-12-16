"""Rack brightness and lighting presets: the rules, without Home Assistant.

Each LED rack has an overview brightness, a locator brightness and a style:
the drinking-window colours, or Ambient's warm white on every real bin. A
preset sets brightness and style together; which preset a rack is on is not
stored but read back from its settings, so a slider moved off a preset shows
as Custom and keeps the style the last preset set.

The boards scale every pixel themselves (``scale_colour`` in the node YAML);
this module only decides the levels and the picture they are applied to.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .racks import Rack, ambient_grid

STYLE_COLOURS = "colours"
STYLE_AMBIENT = "ambient"

PRESETS = ("night", "ambient", "normal", "presentation", "full")
CUSTOM = "custom"

DEFAULT_PRESET_LEVELS: dict[str, int] = {
    "night": 10,
    "ambient": 25,
    "normal": 50,
    "presentation": 80,
    "full": 100,
}
DEFAULT_AMBIENT_RGB = (255, 140, 40)

MIN_LEVEL = 1
MAX_LEVEL = 100


# Option keys: one level per preset, and Ambient's colour.
CONF_PRESET_LEVEL = "preset_level_{}"
CONF_AMBIENT_RGB = "ambient_rgb"
# Amps every LED rack together may draw, by the integration's estimate.
CONF_POWER_BUDGET = "power_budget"
DEFAULT_POWER_BUDGET = 14.0
MIN_POWER_BUDGET = 1.0
MAX_POWER_BUDGET = 16.0


def preset_style(preset: str) -> str:
    """The style a preset sets."""
    return STYLE_AMBIENT if preset == "ambient" else STYLE_COLOURS


@dataclass(frozen=True)
class LightingSettings:
    """One rack's requested levels, in %, and its style."""

    brightness: int = MAX_LEVEL
    locator_brightness: int = MAX_LEVEL
    style: str = STYLE_COLOURS


@dataclass(frozen=True)
class LightingOptions:
    """The Lighting presets options: each preset's level, and Ambient's colour."""

    levels: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_PRESET_LEVELS))
    ambient_rgb: tuple[int, int, int] = DEFAULT_AMBIENT_RGB
    budget_a: float = DEFAULT_POWER_BUDGET

    def level(self, preset: str) -> int:
        """The preset's level, the default where the options leave it out."""
        return int(self.levels.get(preset, DEFAULT_PRESET_LEVELS[preset]))


def options_from_entry(options: Mapping[str, Any]) -> LightingOptions:
    """The Lighting presets options as an entry stores them; defaults if unusable.

    The options flow refuses bad values, so anything wrong here was written by
    hand or by an older release; the defaults keep the racks working.
    """
    levels = {
        preset: options.get(CONF_PRESET_LEVEL.format(preset), DEFAULT_PRESET_LEVELS[preset])
        for preset in PRESETS
    }
    ambient = options.get(CONF_AMBIENT_RGB, DEFAULT_AMBIENT_RGB)
    try:
        budget = float(options.get(CONF_POWER_BUDGET, DEFAULT_POWER_BUDGET))
    except (TypeError, ValueError):
        budget = DEFAULT_POWER_BUDGET
    if not MIN_POWER_BUDGET <= budget <= MAX_POWER_BUDGET:
        budget = DEFAULT_POWER_BUDGET
    try:
        levels = {preset: int(level) for preset, level in levels.items()}
        rgb = tuple(int(c) for c in ambient)
    except (TypeError, ValueError):
        return LightingOptions(budget_a=budget)
    if options_errors(levels, rgb) or len(rgb) != 3:
        return LightingOptions(budget_a=budget)
    return LightingOptions(levels, (rgb[0], rgb[1], rgb[2]), budget)


def preset_of(settings: LightingSettings, levels: Mapping[str, int]) -> str:
    """The preset whose level and style the settings match, else Custom.

    The options refuse two colour presets at one level, so at most one
    matches.
    """
    for preset in PRESETS:
        if (
            preset_style(preset) == settings.style
            and levels.get(preset, DEFAULT_PRESET_LEVELS[preset]) == settings.brightness
        ):
            return preset
    return CUSTOM


def _level(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a whole number of percent")
    if not MIN_LEVEL <= value <= MAX_LEVEL:
        raise ValueError(f"{name} must be between {MIN_LEVEL} and {MAX_LEVEL} %")
    return value


def apply_change(
    settings: LightingSettings,
    levels: Mapping[str, int],
    *,
    preset: str | None = None,
    brightness: int | None = None,
    locator_brightness: int | None = None,
) -> LightingSettings:
    """The settings after a request; raises ValueError for one that is refused.

    A preset sets brightness and style; a brightness given with it wins over
    the preset's level. Custom is what a rack shows, not something to pick.
    """
    if preset is None and brightness is None and locator_brightness is None:
        raise ValueError("nothing to change: give a preset, a brightness or a locator brightness")
    changed = settings
    if preset is not None:
        if preset not in PRESETS:
            raise ValueError(f"'{preset}' is not a preset; pick one of {', '.join(PRESETS)}")
        changed = replace(
            changed,
            brightness=levels.get(preset, DEFAULT_PRESET_LEVELS[preset]),
            style=preset_style(preset),
        )
    if brightness is not None:
        changed = replace(changed, brightness=_level(brightness, "brightness"))
    if locator_brightness is not None:
        changed = replace(
            changed, locator_brightness=_level(locator_brightness, "locator brightness")
        )
    return changed


def options_errors(levels: Mapping[str, int], ambient_rgb: Sequence[int]) -> dict[str, str]:
    """What is wrong with the Lighting presets options, by field; {} when fine."""
    errors: dict[str, str] = {}
    seen: dict[int, str] = {}
    for preset in PRESETS:
        level = levels.get(preset, DEFAULT_PRESET_LEVELS[preset])
        if not MIN_LEVEL <= level <= MAX_LEVEL:
            errors[preset] = "preset_level_range"
            continue
        if preset_style(preset) != STYLE_COLOURS:
            continue
        if level in seen:
            errors[preset] = "duplicate_preset_level"
        else:
            seen[level] = preset
    channels = list(ambient_rgb)
    if len(channels) != 3 or any(not 0 <= int(c) <= 255 for c in channels):
        errors["ambient_rgb"] = "ambient_range"
    elif not any(channels):
        errors["ambient_rgb"] = "ambient_black"
    return errors


def overview_picture(rack: Rack, grid: str, style: str) -> str:
    """What the rack's overview shows: its drinking-window grid, or Ambient."""
    return ambient_grid(rack) if style == STYLE_AMBIENT else grid
