"""Per-rack brightness and lighting presets, in the integration.

Each rack keeps a requested brightness, a locator brightness and a style
(drinking-window colours or Ambient). They live in the integration's own
storage, loaded before any entity or paint, so a Home Assistant restart or a
disabled entity does not lose them; the number and select entities and the
``set_rack_lighting`` action are three ways to change the same thing.

The rules themselves (presets, Custom, ranges) are in
tests/test_lighting_settings.py; this file is the Home Assistant side: the
store, the entities, the action, and what the grid and lighting sensors say.
"""

from __future__ import annotations

import asyncio

import pytest

from cellar_tracker import async_setup
from cellar_tracker.const import DOMAIN, EVENT_RACK_PAINT, PLATFORMS
from cellar_tracker.lighting import LightingOptions, LightingSettings
from cellar_tracker.rack_lights import lighting, manual, rack_attributes, revision
from cellar_tracker.rack_settings import STORAGE_KEY, async_load_lighting
from cellar_tracker.racks import rack_grid
from conftest import ConfigEntry, FakeCoordinator, ServiceValidationError, ViewHass

BOTTLES = [
    {
        "unique_bottle_id": "u1",
        "Wine": "Barolo",
        "Location": "Cellar",
        "Bin": "A1",
        "BeginConsume": "2020",
        "EndConsume": "2040",
    },
    {
        "unique_bottle_id": "u2",
        "Wine": "Chablis",
        "Location": "Fridge",
        "Bin": "A1",
        "BeginConsume": "",
        "EndConsume": "",
    },
]


def make(**options):
    coordinator = FakeCoordinator(bottles=BOTTLES, year=2026, racks="Cellar: 2x2\nFridge: 1x1")
    if options:
        coordinator.lighting_options = LightingOptions(**options)
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    asyncio.run(async_setup(hass, {}))
    asyncio.run(async_load_lighting(hass))
    return hass, coordinator


def call(hass, data):
    asyncio.run(hass.services.async_call(DOMAIN, "set_rack_lighting", data))


def fired(hass, event_type):
    return [data for kind, data in hass.bus.events if kind == event_type]


def attributes(hass, coordinator, index=0):
    rack = coordinator.racks[index]
    from datetime import UTC, datetime

    return rack_attributes(
        hass,
        rack,
        coordinator.data["racks"][rack.location]["grid"],
        0,
        datetime(2026, 12, 16, tzinfo=UTC),
        coordinator.lighting_options,
    )


# --- The store ---------------------------------------------------------------


def test_every_rack_starts_at_full_brightness_in_colours():
    hass, _ = make()
    assert lighting(hass, "Cellar") == LightingSettings(100, 100, "colours")


def test_a_change_is_saved_and_comes_back_after_a_restart():
    hass, coordinator = make()
    call(hass, {"location": "Cellar", "preset": "night", "locator_brightness": 60})
    saved = hass.storage_backend[STORAGE_KEY]

    restarted = ViewHass({DOMAIN: {"a": coordinator}})
    restarted.storage_backend = {STORAGE_KEY: saved}
    asyncio.run(async_load_lighting(restarted))
    assert lighting(restarted, "Cellar") == LightingSettings(10, 60, "colours")
    assert lighting(restarted, "Fridge") == LightingSettings()


def test_the_store_is_keyed_by_location_whatever_its_case():
    hass, coordinator = make()
    call(hass, {"location": "cellar", "brightness": 40})
    assert lighting(hass, "Cellar").brightness == 40


def test_a_damaged_store_falls_back_to_full_brightness():
    coordinator = FakeCoordinator(racks="Cellar: 2x2")
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    hass.storage_backend = {
        STORAGE_KEY: {"cellar": {"brightness": "loud", "locator_brightness": 500, "style": "x"}}
    }
    asyncio.run(async_load_lighting(hass))
    assert lighting(hass, "Cellar") == LightingSettings()


def test_a_store_that_cannot_be_read_falls_back_to_full_brightness():
    coordinator = FakeCoordinator(racks="Cellar: 2x2")
    hass = ViewHass({DOMAIN: {"a": coordinator}})
    hass.storage_load_error = OSError("disk")
    asyncio.run(async_load_lighting(hass))
    assert lighting(hass, "Cellar") == LightingSettings()


def test_loading_twice_does_not_undo_a_change():
    """A reload of the entry must not put back what was stored at start-up."""
    hass, _ = make()
    hass.storage_save_error = None
    call(hass, {"location": "Cellar", "brightness": 30})
    hass.storage_backend.clear()
    asyncio.run(async_load_lighting(hass))
    assert lighting(hass, "Cellar").brightness == 30


def test_the_settings_are_loaded_before_the_platforms():
    """So the first paint and the first entity state already have them."""
    import cellar_tracker
    from conftest import SetupHass

    order: list[str] = []
    hass = SetupHass()
    hass.storage_backend = {STORAGE_KEY: {"cellar": {"brightness": 20}}}

    async def forward(entry, platforms):
        order.append(f"platforms {lighting(hass, 'Cellar').brightness}")
        return True

    hass.config_entries.async_forward_entry_setups = forward

    class Coordinator(FakeCoordinator):
        def __init__(self, hass, entry):
            super().__init__(racks="Cellar: 2x2")

        async def async_config_entry_first_refresh(self):
            return None

    entry = ConfigEntry(entry_id="e1", data={})
    original = cellar_tracker.WineCellarData
    cellar_tracker.WineCellarData = Coordinator
    try:
        asyncio.run(cellar_tracker.async_setup_entry(hass, entry))
    finally:
        cellar_tracker.WineCellarData = original
    assert order == ["platforms 20"]


# --- The action --------------------------------------------------------------


def test_a_preset_sets_brightness_and_style():
    hass, _ = make()
    call(hass, {"location": "Cellar", "preset": "ambient"})
    assert lighting(hass, "Cellar") == LightingSettings(25, 100, "ambient")


def test_without_a_location_every_rack_changes():
    hass, _ = make()
    call(hass, {"preset": "presentation"})
    assert lighting(hass, "Cellar").brightness == 80
    assert lighting(hass, "Fridge").brightness == 80


def test_a_preset_uses_the_levels_from_the_options():
    hass, _ = make(levels={"night": 5})
    call(hass, {"location": "Cellar", "preset": "night"})
    assert lighting(hass, "Cellar").brightness == 5


def test_a_slider_off_a_preset_keeps_the_ambient_style():
    """Ambient then a slider: still warm white, now shown as Custom."""
    hass, _ = make()
    call(hass, {"location": "Cellar", "preset": "ambient"})
    call(hass, {"location": "Cellar", "brightness": 40})
    assert lighting(hass, "Cellar") == LightingSettings(40, 100, "ambient")


@pytest.mark.parametrize(
    "data",
    [
        {"location": "Cellar"},
        {"location": "Cellar", "preset": "custom"},
        {"location": "Cellar", "preset": "disco"},
        {"location": "Cellar", "brightness": 0},
        {"location": "Cellar", "brightness": 101},
        {"location": "Cellar", "locator_brightness": 0},
        {"location": "Attic", "brightness": 50},
    ],
)
def test_a_request_that_is_refused_changes_nothing(data):
    hass, _ = make()
    with pytest.raises((ServiceValidationError, Exception)):
        call(hass, data)
    assert lighting(hass, "Cellar") == LightingSettings()
    assert hass.storage_backend.get(STORAGE_KEY) is None


def test_an_unknown_rack_is_a_validation_error():
    hass, _ = make()
    with pytest.raises(ServiceValidationError):
        call(hass, {"location": "Attic", "brightness": 50})


def test_brightness_under_manual_control_is_kept_without_ending_it():
    hass, coordinator = make()
    from cellar_tracker.services import async_set_manual_control

    async_set_manual_control(hass, coordinator, coordinator.racks[0], True)
    call(hass, {"location": "Cellar", "brightness": 30})
    assert manual(hass, "Cellar")
    assert lighting(hass, "Cellar").brightness == 30


def test_a_brightness_change_paints_nothing_and_keeps_the_revision():
    """The boards scale what they already show; a locator stays lit."""
    hass, _ = make()
    before = revision(hass, "Cellar")
    hass.bus.events.clear()
    call(hass, {"location": "Cellar", "brightness": 30, "locator_brightness": 50})
    assert fired(hass, EVENT_RACK_PAINT) == []
    assert revision(hass, "Cellar") == before


def test_the_same_request_twice_saves_once():
    hass, _ = make()
    call(hass, {"location": "Cellar", "brightness": 30})
    saves = hass.storage_saves
    call(hass, {"location": "Cellar", "brightness": 30})
    assert hass.storage_saves == saves


def test_the_action_is_declared_in_services_yaml_and_translated():
    import json
    import pathlib

    import yaml

    component = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / DOMAIN
    declared = yaml.safe_load((component / "services.yaml").read_text())
    assert set(declared["set_rack_lighting"]["fields"]) == {
        "location",
        "preset",
        "brightness",
        "locator_brightness",
    }
    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((component / name).read_text())
        assert "set_rack_lighting" in strings["services"]


# --- What the grid sensor says ----------------------------------------------


def test_the_overview_is_the_drinking_window_grid_in_colours():
    hass, coordinator = make()
    attrs = attributes(hass, coordinator)
    assert attrs["overview"] == coordinator.data["racks"]["Cellar"]["grid"]
    assert attrs["picture"] == attrs["overview"]


def test_the_overview_is_warm_white_on_every_real_bin_in_ambient():
    hass, coordinator = make()
    call(hass, {"location": "Cellar", "preset": "ambient"})
    attrs = attributes(hass, coordinator)
    assert attrs["overview"] == "WWWW"
    assert attrs["picture"] == "WWWW"
    # The other rack keeps its colours.
    assert attributes(hass, coordinator, 1)["overview"] == rack_grid(
        BOTTLES, coordinator.racks[1], 2026
    )


def test_the_levels_say_what_the_boards_should_scale_by():
    from cellar_tracker.rack_power import async_setup_rack_power

    hass, coordinator = make(ambient_rgb=(200, 90, 10))
    async_setup_rack_power(hass, coordinator)
    call(hass, {"location": "Cellar", "brightness": 30, "locator_brightness": 70})
    levels = attributes(hass, coordinator)["levels"]
    assert {k: levels[k] for k in ("overview", "locate", "ambient")} == {
        "overview": 30,
        "locate": 70,
        "ambient": [200, 90, 10],
    }


def test_a_highlight_in_ambient_keeps_its_drinking_window_colours():
    hass, coordinator = make()
    call(hass, {"location": "Cellar", "preset": "ambient"})
    hass.bus.events.clear()
    asyncio.run(
        hass.services.async_call(DOMAIN, "highlight_bottles", {"bottles": ["u1"]})
    )
    (painted, *_) = [e for e in fired(hass, EVENT_RACK_PAINT) if e["location"] == "Cellar"]
    assert "W" not in painted["grid"]
    assert painted["grid"][0] != "."


def test_the_overview_button_in_ambient_paints_warm_white():
    hass, coordinator = make()
    call(hass, {"location": "Cellar", "preset": "ambient"})
    hass.bus.events.clear()
    asyncio.run(hass.services.async_call(DOMAIN, "show_overview", {}))
    grids = {e["location"]: e["grid"] for e in fired(hass, EVENT_RACK_PAINT)}
    assert grids["Cellar"] == "WWWW"
    assert "W" not in grids["Fridge"]


def test_an_empty_highlight_in_ambient_is_all_dark():
    hass, coordinator = make()
    call(hass, {"location": "Cellar", "preset": "ambient"})
    hass.bus.events.clear()
    asyncio.run(hass.services.async_call(DOMAIN, "highlight_bottles", {"bottles": []}))
    grids = {e["location"]: e["grid"] for e in fired(hass, EVENT_RACK_PAINT)}
    assert set(grids["Cellar"]) == {"."}


def test_turning_manual_off_in_ambient_paints_warm_white():
    hass, coordinator = make()
    from cellar_tracker.services import async_set_manual_control

    call(hass, {"location": "Cellar", "preset": "ambient"})
    async_set_manual_control(hass, coordinator, coordinator.racks[0], True)
    hass.bus.events.clear()
    async_set_manual_control(hass, coordinator, coordinator.racks[0], False)
    (painted,) = fired(hass, EVENT_RACK_PAINT)
    assert painted["grid"] == "WWWW"


# --- The entities -------------------------------------------------------------


def test_the_number_and_select_platforms_are_set_up():
    assert "number" in PLATFORMS
    assert "select" in PLATFORMS


def entities(hass, coordinator, platform):
    import importlib

    module = importlib.import_module(f"cellar_tracker.{platform}")
    entry = ConfigEntry(entry_id="e1", data={})
    entry.runtime_data = coordinator
    added: list = []
    asyncio.run(module.async_setup_entry(hass, entry, added.extend))
    for entity in added:
        entity.hass = hass
    return added


def test_two_numbers_per_rack_with_their_own_names():
    hass, coordinator = make()
    numbers = entities(hass, coordinator, "number")
    assert [(n.translation_key, n.translation_placeholders) for n in numbers] == [
        ("rack_brightness", {"rack": "Cellar"}),
        ("rack_locator_brightness", {"rack": "Cellar"}),
        ("rack_brightness", {"rack": "Fridge"}),
        ("rack_locator_brightness", {"rack": "Fridge"}),
    ]
    assert len({n.unique_id for n in numbers}) == 4
    assert all(n.unique_id.startswith("e1_rack_") for n in numbers)
    assert all(
        (n.native_min_value, n.native_max_value, n.native_step) == (1, 100, 1) for n in numbers
    )
    assert all(n.native_unit_of_measurement == "%" for n in numbers)


def test_a_number_reads_and_writes_the_stored_setting():
    hass, coordinator = make()
    brightness, locator_brightness, *_ = entities(hass, coordinator, "number")
    asyncio.run(brightness.async_set_native_value(35.0))
    asyncio.run(locator_brightness.async_set_native_value(80.0))
    assert lighting(hass, "Cellar") == LightingSettings(35, 80, "colours")
    assert brightness.native_value == 35
    assert locator_brightness.native_value == 80


def test_a_number_follows_a_change_made_by_the_action():
    hass, coordinator = make()
    brightness, *_ = entities(hass, coordinator, "number")
    asyncio.run(brightness.async_added_to_hass())
    writes = brightness.state_writes
    call(hass, {"location": "Cellar", "brightness": 45})
    assert brightness.native_value == 45
    assert brightness.state_writes > writes


def test_one_preset_select_per_rack_that_shows_custom_off_a_preset():
    hass, coordinator = make()
    cellar, fridge = entities(hass, coordinator, "select")
    assert cellar.translation_key == "rack_lighting_preset"
    assert cellar.options == ["night", "ambient", "normal", "presentation", "full", "custom"]
    assert cellar.current_option == "full"
    asyncio.run(cellar.async_select_option("night"))
    assert cellar.current_option == "night"
    assert fridge.current_option == "full"
    call(hass, {"location": "Cellar", "brightness": 33})
    assert cellar.current_option == "custom"


def test_custom_cannot_be_picked():
    hass, coordinator = make()
    cellar, _ = entities(hass, coordinator, "select")
    with pytest.raises(ServiceValidationError):
        asyncio.run(cellar.async_select_option("custom"))


def test_the_entities_are_translated():
    import json
    import pathlib

    component = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / DOMAIN
    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((component / name).read_text())["entity"]
        assert {"rack_brightness", "rack_locator_brightness"} <= set(strings["number"])
        preset = strings["select"]["rack_lighting_preset"]
        assert set(preset["state"]) == {
            "night",
            "ambient",
            "normal",
            "presentation",
            "full",
            "custom",
        }


# --- The lighting sensor -----------------------------------------------------


def test_the_lighting_status_names_preset_style_and_levels():
    from cellar_tracker.rack_status import lighting_status

    hass, coordinator = make()
    call(hass, {"location": "Cellar", "preset": "ambient", "locator_brightness": 90})
    rack = coordinator.racks[0]
    status = lighting_status(
        hass,
        rack,
        coordinator.data["racks"]["Cellar"]["grid"],
        BOTTLES,
        0,
        options=coordinator.lighting_options,
    )
    assert status["preset"] == "ambient"
    assert status["style"] == "ambient"
    assert status["brightness"] == 25
    assert status["locator_brightness"] == 90
    assert status["ambient_rgb"] == [255, 140, 40]
    # Ambient lights every real bin.
    assert status["lit_bins"] == 4


# --- The Lighting presets options --------------------------------------------


def presets_flow(options=None):
    from cellar_tracker.config_flow import CellarTrackerOptionsFlowHandler

    flow = CellarTrackerOptionsFlowHandler()
    flow.config_entry = ConfigEntry(data={"username": "a", "password": "b"}, options=options or {})
    return flow


def submit_presets(flow, presets):
    user_input = {"scan_interval": 21600, "currency": "USD", "lighting_presets": presets}
    return asyncio.run(flow.async_step_init(user_input))


def test_the_presets_are_a_collapsed_section_of_the_options():
    result = asyncio.run(presets_flow().async_step_init(None))
    (key,) = [k for k in result["data_schema"].schema if k == "lighting_presets"]
    section = result["data_schema"].schema[key]
    assert section.options == {"collapsed": True}
    assert {str(k) for k in section.schema.schema} == {
        "preset_level_night",
        "preset_level_ambient",
        "preset_level_normal",
        "preset_level_presentation",
        "preset_level_full",
        "ambient_rgb",
        "power_budget",
    }


def test_a_budget_below_what_the_racks_draw_at_1_percent_is_refused():
    """Gustav's review of d31b460: below it, nothing is left to dim."""
    user_input = {
        "scan_interval": 21600,
        "currency": "USD",
        "racks": "Rack 1: 14x13\nRack 2: 7x7",
        "lighting_presets": {"power_budget": 1.5},
    }
    result = asyncio.run(presets_flow().async_step_init(user_input))
    assert result["type"] == "form"
    assert result["errors"] == {"base": "power_budget_too_low"}
    assert result["description_placeholders"]["least_budget"] == "1.9"
    user_input["lighting_presets"] = {"power_budget": 1.9}
    result = asyncio.run(presets_flow().async_step_init(user_input))
    assert result["type"] == "create_entry"


def test_the_budget_is_saved_and_read_back():
    from cellar_tracker.lighting import options_from_entry

    result = submit_presets(presets_flow(), {"power_budget": 12.5})
    assert result["type"] == "create_entry"
    assert options_from_entry(result["data"]).budget_a == 12.5
    assert options_from_entry({}).budget_a == 14.0
    assert options_from_entry({"power_budget": 40}).budget_a == 14.0


def test_the_presets_are_saved_flat_and_read_back():
    from cellar_tracker.lighting import options_from_entry

    result = submit_presets(
        presets_flow(),
        {
            "preset_level_night": 5,
            "preset_level_ambient": 30,
            "preset_level_normal": 45,
            "preset_level_presentation": 75,
            "preset_level_full": 100,
            "ambient_rgb": [250, 120, 30],
        },
    )
    assert result["type"] == "create_entry"
    assert "lighting_presets" not in result["data"]
    options = options_from_entry(result["data"])
    assert options.level("night") == 5
    assert options.ambient_rgb == (250, 120, 30)


def test_the_form_shows_the_saved_presets():
    result = asyncio.run(
        presets_flow({"preset_level_night": 7, "ambient_rgb": [1, 2, 3]}).async_step_init(None)
    )
    (key,) = [k for k in result["data_schema"].schema if k == "lighting_presets"]
    defaults = {str(k): k.default() for k in result["data_schema"].schema[key].schema.schema}
    assert defaults["preset_level_night"] == 7
    assert defaults["preset_level_full"] == 100
    assert defaults["ambient_rgb"] == [1, 2, 3]


@pytest.mark.parametrize(
    ("presets", "error"),
    [
        ({"preset_level_night": 50, "preset_level_normal": 50}, "duplicate_preset_level"),
        ({"ambient_rgb": [0, 0, 0]}, "ambient_black"),
    ],
)
def test_bad_presets_are_refused(presets, error):
    result = submit_presets(presets_flow(), presets)
    assert result["type"] == "form"
    assert result["errors"] == {"base": error}


def test_ambient_may_share_a_level_with_a_colour_preset():
    """Ambient differs by style, so matching it back is still unambiguous."""
    result = submit_presets(presets_flow(), {"preset_level_ambient": 50})
    assert result["type"] == "create_entry"


def test_a_submit_without_the_section_keeps_the_saved_presets():
    flow = presets_flow({"preset_level_night": 7})
    result = asyncio.run(flow.async_step_init({"scan_interval": 21600, "currency": "USD"}))
    assert result["data"]["preset_level_night"] == 7


def test_the_options_text_explains_the_presets():
    import json
    import pathlib

    component = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / DOMAIN
    for name in ("strings.json", "translations/en.json"):
        options = json.loads((component / name).read_text())["options"]
        presets = options["step"]["init"]["sections"]["lighting_presets"]
        assert set(presets["data"]) == {
            "preset_level_night",
            "preset_level_ambient",
            "preset_level_normal",
            "preset_level_presentation",
            "preset_level_full",
            "ambient_rgb",
            "power_budget",
        }
        assert {"duplicate_preset_level", "ambient_black", "ambient_range",
                "preset_level_range"} <= set(options["error"])
