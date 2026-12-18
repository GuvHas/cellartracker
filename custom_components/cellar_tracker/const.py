"""Constants for the CellarTracker integration."""

import logging

_LOGGER = logging.getLogger(__name__)

DOMAIN = "cellar_tracker"
PLATFORMS = ["number", "select", "sensor", "switch"]

# The dashboard page ships inside the integration directory so that a HACS
# download installs it - HACS copies custom_components/cellar_tracker and
# nothing else, so a page kept beside it was never present on the user's
# system. The integration serves it itself at DASHBOARD_URL; nothing has to be
# copied into <config>/www.
DASHBOARD_FILENAME = "cellar.html"
DASHBOARD_URL = f"/cellartracker/{DASHBOARD_FILENAME}"

# The columns the bundled dashboard renders. ``?view=compact`` on the inventory
# endpoint serves only these, which is roughly a tenth of the bytes: the export
# carries 66 columns and the page shows seven of them.
COMPACT_FIELDS = (
    "unique_bottle_id",
    "iWine",
    "Wine",
    "Vintage",
    "Location",
    "Bin",
    # The dashboard searches it and shows it in a bottle's drawer, which is
    # what a phone at the rack is for. It is one short string per row, and it
    # already identifies a bottle to the coordinator (IDENTITY_FIELDS).
    "Barcode",
    "BeginConsume",
    "EndConsume",
    "Valuation",
)

# Fired when the set of bottles changes between two successful polls. The name
# is fixed by the integration's public contract; it does not derive from DOMAIN.
EVENT_INVENTORY_CHANGED = "cellartracker_inventory_changed"

# Asks whatever drives a rack's LEDs to paint or to point at a bin. The
# integration knows the racks and the bottles but not the boards, so it says
# what to show and the rack's automation (blueprints/automation/cellar_tracker/
# wine_rack_paint.yaml) decides how. Every event names its rack by Location.
EVENT_RACK_PAINT = "cellartracker_rack_paint"
EVENT_RACK_LOCATE = "cellartracker_rack_locate"
# A rack's Manual control switch was turned on: its boards are to leave their
# strands alone. (Turning it off is a paint event: the picture comes back.)
EVENT_RACK_MANUAL = "cellartracker_rack_manual"
# 0.0.48: the power controller's send to a rack of older boards (0.0.47
# firmware): the calls to make, numbered. The paint blueprint makes them and
# answers with EVENT_RACK_SENT (location, op) once every call was made; only
# that answer starts the two seconds (docs/board-protocol.md 8.6).
EVENT_RACK_SEND = "cellartracker_rack_send"
EVENT_RACK_SENT = "cellartracker_rack_sent"

# How long a highlight from the dashboard stays before the overview comes back,
# and how long a located bin stays lit. The second matches the node's own
# default and the controls script's.
DEFAULT_HIGHLIGHT_SECONDS = 600
DEFAULT_LOCATE_SECONDS = 120

# What an event carries per bottle: enough to say which bottle and where it
# was, and nothing that belongs to the owner alone. The event bus is not a
# place for tasting notes or what was paid.
EVENT_BOTTLE_FIELDS = ("unique_bottle_id", "iWine", "Wine", "Vintage", "Location", "Bin")

# Per list. A large first sync from an empty cellar would otherwise push
# hundreds of kilobytes through the event bus in one message.
MAX_EVENT_BOTTLES = 50

CONF_CURRENCY = "currency"
# Free text, one rack per line - see racks.py for the format.
CONF_RACKS = "racks"
# Seconds after the latest request before every LED rack goes dark. 0 keeps the
# overview lit all the time, which is how the racks behaved before.
CONF_RACKS_IDLE_OFF = "racks_idle_off"
DEFAULT_RACKS_IDLE_OFF = 0
MAX_RACKS_IDLE_OFF = 3600
DEFAULT_CURRENCY = "USD"
DEFAULT_SCAN_INTERVAL = 21600
MIN_SCAN_INTERVAL = 900

CURRENCY_OPTIONS = {
    "USD": "USD ($)",
    "EUR": "EUR (€)",
    "GBP": "GBP (£)",
    "CHF": "CHF",
    "CAD": "CAD (CA$)",
    "AUD": "AUD (AU$)",
    "JPY": "JPY (¥)",
    "SEK": "SEK (kr)",
    "NOK": "NOK (kr)",
    "DKK": "DKK (kr)",
    "BRL": "BRL (R$)",
    "INR": "INR (₹)",
    "ZAR": "ZAR",
    "NZD": "NZD (NZ$)",
}

CURRENCY_SYMBOLS = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "CHF": "CHF",
    "CAD": "CA$",
    "AUD": "AU$",
    "JPY": "¥",
    "SEK": "kr",
    "NOK": "kr",
    "DKK": "kr",
    "BRL": "R$",
    "INR": "₹",
    "ZAR": "ZAR",
    "NZD": "NZ$",
}

LEGACY_CURRENCY_MAP = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "CA$": "CAD",
    "AU$": "AUD",
    "¥": "JPY",
    "kr": "SEK",
    "R$": "BRL",
    "₹": "INR",
    "NZ$": "NZD",
}


def normalize_currency(value: str | None) -> str:
    """Normalize currency values to ISO 4217-style codes used by HA monetary sensors."""
    if not value:
        return DEFAULT_CURRENCY

    value_upper = value.upper()
    if value_upper in CURRENCY_OPTIONS:
        return value_upper

    if value in LEGACY_CURRENCY_MAP:
        return LEGACY_CURRENCY_MAP[value]

    # Only reachable from entry data written before the flows constrained the
    # choice - which is exactly where labelling someone's cellar in the wrong
    # currency would go unnoticed.
    _LOGGER.warning(
        "Unrecognised CellarTracker currency %r; falling back to %s. Set the "
        "currency again in the integration options to correct it.",
        value,
        DEFAULT_CURRENCY,
    )
    return DEFAULT_CURRENCY


# The rack controllers' `esphome: project:`. Home Assistant's ESPHome
# integration splits the name on its dot into the device's manufacturer and
# model, which is how the firmware check finds the boards.
PROJECT_NAME = "guvhas.cellartracker"

# The release that last changed the example ESPHome nodes, and so the project
# version a board must report to be current. Bump it, and the nodes'
# `esphome: project: version:`, only in a release whose notes say to re-flash;
# a release that leaves the boards alone keeps it, so nobody is told to
# re-flash for nothing. tests/test_firmware_check.py holds the three together.
FIRMWARE_VERSION = "0.0.48"

#: The board link reconfigured from the board directory (docs 8.6): who owns
#: each rack, the board specs or the external reservation may have changed.
#: rack_power rebalances and the grid sensors republish their driver.
SIGNAL_BOARD_LINK = f"{DOMAIN}_board_link"
# The link's diagnostic inventory changed (docs 8.7): delivery sensors,
# Repairs and the lighting API read it again.
SIGNAL_BOARD_HEALTH = f"{DOMAIN}_board_health"
