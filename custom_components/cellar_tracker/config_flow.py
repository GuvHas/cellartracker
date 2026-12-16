"""Config and options flow for the CellarTracker integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

# Classify failures by exception type: the library raises these bare, so
# `str(err)` is always "" and message sniffing can never match.
from cellartracker.errors import AuthenticationError, CannotConnect
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_SCAN_INTERVAL, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    ColorRGBSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from .cellar_data import async_fetch_inventory_payload
from .const import (
    CONF_CURRENCY,
    CONF_RACKS,
    CONF_RACKS_IDLE_OFF,
    CURRENCY_OPTIONS,
    DEFAULT_CURRENCY,
    DEFAULT_RACKS_IDLE_OFF,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_RACKS_IDLE_OFF,
    MIN_SCAN_INTERVAL,
    normalize_currency,
)
from .lighting import (
    CONF_AMBIENT_RGB,
    CONF_POWER_BUDGET,
    CONF_PRESET_LEVEL,
    DEFAULT_AMBIENT_RGB,
    DEFAULT_POWER_BUDGET,
    DEFAULT_PRESET_LEVELS,
    MAX_LEVEL,
    MAX_POWER_BUDGET,
    MIN_LEVEL,
    MIN_POWER_BUDGET,
    PRESETS,
    options_errors,
)
from .power import least_budget_a
from .racks import parse_racks

# The options form's collapsed section for each lighting preset's level and
# Ambient's colour. Saved flat in the entry's options, beside the racks.
SECTION_LIGHTING_PRESETS = "lighting_presets"
_PRESET_KEYS = [CONF_PRESET_LEVEL.format(preset) for preset in PRESETS]

_LOGGER = logging.getLogger(__name__)

DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL)
        ),
        vol.Optional(CONF_CURRENCY, default=DEFAULT_CURRENCY): vol.In(CURRENCY_OPTIONS),
    }
)

REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): str})


class CellarTrackerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for CellarTracker."""

    VERSION = 1

    async def _async_check_credentials(self, username: str, password: str) -> dict[str, str]:
        """Return a form-errors dict; empty means the credentials are valid."""
        try:
            # The same non-blocking fetch the coordinator uses, so a hung
            # server cannot stall setup on a worker thread.
            await async_fetch_inventory_payload(self.hass, username, password)
        except AuthenticationError:
            _LOGGER.warning("CellarTracker rejected the credentials for %s", username)
            return {"base": "invalid_auth"}
        except (CannotConnect, TimeoutError, OSError) as err:
            _LOGGER.warning("Cannot reach CellarTracker while validating: %r", err)
            return {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error validating CellarTracker credentials")
            return {"base": "unknown"}
        return {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> Any:
        """Handle the initial user step."""
        # One CellarTracker account per installation. Checked before anything
        # else so a duplicate is refused without a round trip to CellarTracker,
        # and checked via the entry list rather than the unique id alone so
        # that legacy entries - keyed on the username - also block.
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        errors = {}

        if user_input is not None:
            user_input[CONF_CURRENCY] = normalize_currency(
                user_input.get(CONF_CURRENCY, DEFAULT_CURRENCY)
            )

            errors = await self._async_check_credentials(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if not errors:
                # The domain, not the username: a second entry is a duplicate
                # whichever account it names.
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=user_input[CONF_USERNAME], data=user_input)

        return self.async_show_form(step_id="user", data_schema=DATA_SCHEMA, errors=errors)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> Any:
        """Entry point when the coordinator raises ConfigEntryAuthFailed."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> Any:
        """Ask for a new password for the existing account."""
        entry = self._get_reauth_entry()
        username = entry.data[CONF_USERNAME]
        errors = {}

        if user_input is not None:
            errors = await self._async_check_credentials(username, user_input[CONF_PASSWORD])
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={"username": username},
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> CellarTrackerOptionsFlowHandler:
        """Return the options flow handler."""
        return CellarTrackerOptionsFlowHandler()


class CellarTrackerOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options flow for CellarTracker."""

    # `self.config_entry` is provided automatically by the base class.

    def _current_currency(self) -> str:
        return normalize_currency(
            self.config_entry.options.get(
                CONF_CURRENCY, self.config_entry.data.get(CONF_CURRENCY, DEFAULT_CURRENCY)
            )
        )

    def _saved_presets(self) -> dict[str, Any]:
        """The Lighting presets as saved, with defaults for any left out."""
        options = self.config_entry.options
        saved: dict[str, Any] = {
            key: options.get(key, DEFAULT_PRESET_LEVELS[preset])
            for key, preset in zip(_PRESET_KEYS, PRESETS, strict=True)
        }
        saved[CONF_AMBIENT_RGB] = list(options.get(CONF_AMBIENT_RGB, DEFAULT_AMBIENT_RGB))
        saved[CONF_POWER_BUDGET] = options.get(CONF_POWER_BUDGET, DEFAULT_POWER_BUDGET)
        return saved

    def _presets_schema(self, shown: dict[str, Any]) -> vol.Schema:
        level = NumberSelector(
            NumberSelectorConfig(
                min=MIN_LEVEL,
                max=MAX_LEVEL,
                step=1,
                unit_of_measurement="%",
                mode=NumberSelectorMode.SLIDER,
            )
        )
        fields: dict[Any, Any] = {
            vol.Optional(key, default=shown[key]): level for key in _PRESET_KEYS
        }
        fields[vol.Optional(CONF_AMBIENT_RGB, default=shown[CONF_AMBIENT_RGB])] = (
            ColorRGBSelector()
        )
        fields[vol.Optional(CONF_POWER_BUDGET, default=shown[CONF_POWER_BUDGET])] = (
            NumberSelector(
                NumberSelectorConfig(
                    min=MIN_POWER_BUDGET,
                    max=MAX_POWER_BUDGET,
                    step=0.5,
                    unit_of_measurement="A",
                    mode=NumberSelectorMode.BOX,
                )
            )
        )
        return vol.Schema(fields)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        """Manage the options."""
        errors: dict[str, str] = {}
        racks_problem = ""
        least_budget = ""
        racks = []
        presets = self._saved_presets()
        if user_input is not None:
            try:
                racks = parse_racks(user_input.get(CONF_RACKS))
            except ValueError as err:
                errors[CONF_RACKS] = "invalid_racks"
                racks_problem = str(err)
            # Flattened into the options: the section is only how the form
            # groups them.
            presets.update(user_input.pop(SECTION_LIGHTING_PRESETS, None) or {})
            presets = {
                key: [int(c) for c in value]
                if key == CONF_AMBIENT_RGB
                else float(value)
                if key == CONF_POWER_BUDGET
                else int(value)
                for key, value in presets.items()
            }
            preset_errors = options_errors(
                {preset: presets[key] for key, preset in zip(_PRESET_KEYS, PRESETS, strict=True)},
                presets[CONF_AMBIENT_RGB],
            )
            least = least_budget_a(racks, presets[CONF_AMBIENT_RGB]) if racks else 0.0
            if not preset_errors and presets[CONF_POWER_BUDGET] < least:
                # Below it the racks can draw more at 1 % than the budget
                # allows, with nothing left to dim.
                preset_errors = {CONF_POWER_BUDGET: "power_budget_too_low"}
                least_budget = f"{least:.1f}"
            if preset_errors:
                # One message for the section: the form shows it above the
                # fields, wherever in the section the problem is.
                errors["base"] = next(iter(preset_errors.values()))
            else:
                user_input.update(presets)

        if user_input is not None and not errors:
            previous = self._current_currency()
            user_input[CONF_CURRENCY] = normalize_currency(
                user_input.get(CONF_CURRENCY, DEFAULT_CURRENCY)
            )
            if user_input[CONF_CURRENCY] != previous:
                # The cellar value is a long-term statistic, and Home Assistant
                # treats a unit change on an existing statistic as an error: it
                # logs a mismatch and stops recording until the statistic is
                # cleared. Say so here, where the user has just done it and can
                # still act, rather than leaving them to find it in the log.
                _LOGGER.warning(
                    "CellarTracker currency changed from %s to %s. This relabels "
                    "the cellar value rather than converting it, and Home "
                    "Assistant will refuse to record the value sensor's "
                    "long-term statistic until its existing statistic is "
                    "cleared in Developer tools > Statistics.",
                    previous,
                    user_input[CONF_CURRENCY],
                )
            return self.async_create_entry(title="", data=user_input)

        current_scan_interval = self.config_entry.options.get(
            CONF_SCAN_INTERVAL,
            self.config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        current_currency = self._current_currency()
        # What the user just typed survives a rejected submit, so a typo in one
        # line does not cost them the other racks.
        current_racks = (
            user_input.get(CONF_RACKS, "")
            if user_input is not None
            else self.config_entry.options.get(CONF_RACKS, "")
        )

        options_schema = vol.Schema(
            {
                vol.Optional(CONF_SCAN_INTERVAL, default=current_scan_interval): vol.All(
                    vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL)
                ),
                vol.Optional(CONF_CURRENCY, default=current_currency): vol.In(CURRENCY_OPTIONS),
                # Optional and empty by default: most cellars have no LEDs.
                vol.Optional(
                    CONF_RACKS, description={"suggested_value": current_racks}
                ): TextSelector(TextSelectorConfig(multiline=True)),
                vol.Optional(
                    CONF_RACKS_IDLE_OFF,
                    default=self.config_entry.options.get(
                        CONF_RACKS_IDLE_OFF, DEFAULT_RACKS_IDLE_OFF
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_RACKS_IDLE_OFF)),
                vol.Optional(SECTION_LIGHTING_PRESETS): section(
                    self._presets_schema(presets), {"collapsed": True}
                ),
            }
        )

        return self.async_show_form(
            step_id="init",
            data_schema=options_schema,
            errors=errors,
            description_placeholders={
                "racks_problem": racks_problem,
                "least_budget": least_budget,
            },
        )
