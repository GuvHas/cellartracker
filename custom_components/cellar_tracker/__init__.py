"""The CellarTracker integration."""

import logging
from pathlib import Path

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .board_directory import async_setup_board_directory
from .board_link import async_setup_board_link
from .cellar_data import CellarTrackerConfigEntry, WineCellarData, async_remove_cache
from .const import DASHBOARD_FILENAME, DASHBOARD_URL, DOMAIN, PLATFORMS
from .firmware import async_setup_firmware_check
from .rack_installed import async_setup_installed
from .rack_power import async_setup_rack_power, rack_budget_a
from .rack_settings import async_load_lighting
from .services import async_put_racks_out, async_setup_services
from .views import (
    CellarTrackerDashboardView,
    CellarTrackerInventoryView,
    CellarTrackerLightingView,
    CellarTrackerSettingsView,
)

_LOGGER = logging.getLogger(__name__)

# There is nothing to configure in configuration.yaml; declaring that is also
# what hassfest requires of any integration that implements async_setup.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Shipped inside the integration directory, so that whichever way the
# integration was installed - HACS or a manual copy - the page is present.
DASHBOARD_FILE = Path(__file__).parent / "www" / DASHBOARD_FILENAME


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the component.

    Home Assistant calls this once, before the first config entry. The views
    belong here rather than in async_setup_entry: they are global to the
    component and Home Assistant offers no way to unregister one, so
    registering them per entry risked registering the same route twice after
    an unload/reload cycle. The dashboard page is static and equally global,
    so it is served from here too.
    """
    hass.http.register_view(CellarTrackerInventoryView(hass))
    hass.http.register_view(CellarTrackerSettingsView(hass))
    hass.http.register_view(CellarTrackerLightingView(hass))
    await _async_register_dashboard(hass)
    async_setup_services(hass)
    return True


async def _async_register_dashboard(hass: HomeAssistant) -> None:
    """Serve the bundled dashboard page at DASHBOARD_URL.

    Users no longer copy anything into <config>/www: the page travels with the
    integration and is served from where it was installed. Existing installs
    that copied it keep working, because /local/cellar.html is Home Assistant's
    own static mount and is untouched by this.

    A missing page must not take the whole integration down with it, so a
    partial install degrades to "no dashboard" rather than "no sensors".
    """
    if not await hass.async_add_executor_job(DASHBOARD_FILE.is_file):
        _LOGGER.warning(
            "Dashboard page %s is missing, so %s will not be served. Reinstall the "
            "integration to restore it; the sensors and the API are unaffected",
            DASHBOARD_FILE,
            DASHBOARD_URL,
        )
        return

    # A view rather than a static path, for its Cache-Control: an integration
    # update must not leave browsers serving the previous page from cache.
    hass.http.register_view(CellarTrackerDashboardView(DASHBOARD_FILE))


async def async_setup_entry(hass: HomeAssistant, entry: CellarTrackerConfigEntry) -> bool:
    """Set up CellarTracker from a config entry."""
    coordinator = WineCellarData(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    # On the entry rather than in hass.data: it is typed, it dies with the
    # entry, and nothing has to remember to clean it up. The views find it
    # through hass.config_entries, since they are registered once for the
    # component and never hold an entry of their own.
    entry.runtime_data = coordinator

    # Before any entity or paint, so the first picture and the first states
    # already have each rack's brightness and style.
    await async_load_lighting(hass)
    # Before the board link: a rack whose boards are not installed is left
    # out of the first reservation already (0.0.49).
    entry.async_on_unload(await async_setup_installed(hass))

    # Who owns the racks is settled before anything is worked out or shown
    # (docs 8.6; Gustav, 2026-12-17 20:18Z): which physical board is which,
    # read from the board store first, then the per-board power controller
    # following it. Only then does the first rebalance run, and only then do
    # the grid sensors appear and say who sends to each rack - so neither
    # ever takes the 0.0.47 path for a rack the controller owns. Read through
    # the coordinator so an options change to the LED racks is seen at the
    # next registry or state change, as well as by the reload it triggers.
    entry.async_on_unload(await async_setup_board_directory(hass, lambda: coordinator.racks))
    # Registered after the directory, so it unloads first.
    entry.async_on_unload(
        async_setup_board_link(hass, lambda: coordinator.racks, lambda: rack_budget_a(coordinator))
    )
    # The effective levels, within the power budget, before the first paint.
    # Registered after the link, so it unloads before the link closes.
    entry.async_on_unload(async_setup_rack_power(hass, coordinator))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(update_listener))

    # Once Home Assistant has started, so the rack automations are loaded to
    # hear it; at once if it already has, after an options change.
    @callback
    def put_racks_out(_hass: HomeAssistant) -> None:
        if entry.runtime_data is coordinator:
            async_put_racks_out(hass, coordinator)

    entry.async_on_unload(async_at_started(hass, put_racks_out))

    # A Repairs issue for each rack controller behind this release.
    entry.async_on_unload(async_setup_firmware_check(hass))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: CellarTrackerConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # Cleared so the views stop seeing this entry immediately, and so a
        # setup that failed before assigning it unloads without a KeyError.
        # The ignore is the price of the alias: runtime_data is typed as the
        # coordinator because that is what every reader wants it to be, and
        # this is the one line where it is deliberately not one. Home Assistant
        # deletes the attribute itself once unload returns, so this only
        # narrows the window in which a request could still find the entry.
        entry.runtime_data = None  # type: ignore[assignment]
    return unload_ok


async def update_listener(hass: HomeAssistant, entry: CellarTrackerConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: CellarTrackerConfigEntry) -> None:
    """Delete what the integration stored for an entry that is being removed.

    The inventory cache holds purchase history and free-form notes. Leaving it
    in .storage/ would mean removing the integration did not remove the user's
    cellar from their disk.
    """
    await async_remove_cache(hass, entry.entry_id)
