"""Stage 4B: who owns the racks from the first moment of setup (docs 8.6).

Gustav's re-review of 62c7916 (2026-12-17 20:18Z, P1): async_setup_entry set
up rack_power and forwarded the entity platforms before the board directory
and the board link existed, so the first rebalance took the 0.0.47 path and
the grid sensors could advertise the old paint blueprint as the rack's
sender. These tests run the real async_setup_entry and unload (in Home
Assistant's order) and check, at the moment the entity platforms are set up
and throughout, that a rack the controller owns is never advertised to the
blueprint and is never sent an uncontrolled paint.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime

import pytest
from test_board_directory import add_board, fire_timers, report
from test_board_link import add_older

from cellar_tracker.board_directory import directory_tracker
from cellar_tracker.board_link import board_link
from cellar_tracker.const import DOMAIN
from cellar_tracker.rack_lights import SIGNAL_RACK_LIGHTS, rack_attributes
from cellar_tracker.rack_power import rack_driver
from conftest import ConfigEntry, FakeCoordinator, SetupHass

NOW = datetime(2026, 12, 17, 20, tzinfo=UTC)
#: What the 0.0.47 path sends the paint blueprint: never for an owned rack.
UNCONTROLLED = (
    "cellartracker_rack_paint",
    "cellartracker_rack_locate",
    "cellartracker_rack_manual",
)


class Coordinator(FakeCoordinator):
    def __init__(self):
        super().__init__(racks="Rack 1: 14x13\nRack 2: 7x7")
        for rack in self.racks:
            self.data["racks"][rack.location]["grid"] = "U" * rack.cells
        self.listeners = []

    async def async_config_entry_first_refresh(self):
        return None

    def async_add_listener(self, listener):
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)


class Installation:
    """Home Assistant running CellarTracker through its real entry setup."""

    def __init__(self, monkeypatch):
        import cellar_tracker

        self.hass = SetupHass()
        self.hass.storage_backend = {}
        self.hass.states._states = self.hass.states.values  # add_board writes here
        self.hass.settle = self.hass.run_tasks
        self.coordinator = Coordinator()
        monkeypatch.setattr(cellar_tracker, "WineCellarData", lambda hass, entry: self.coordinator)
        #: What each rack's grid sensor would say as the platforms are set up.
        self.published: list[dict[str, str]] = []
        self.hass.config_entries.async_forward_entry_setups = self._forward
        self.entry: ConfigEntry | None = None
        asyncio.run(cellar_tracker.async_setup(self.hass, {}))

    async def _forward(self, entry, platforms):
        self.published.append(self.drivers())
        return True

    def drivers(self) -> dict[str, str]:
        found = {}
        for rack in self.coordinator.racks:
            attrs = rack_attributes(self.hass, rack, "U" * rack.cells, 0, NOW)
            found[rack.location] = attrs["driver"]
            assert rack_driver(self.hass, rack.location) == attrs["driver"]
        return found

    def setup(self):
        import cellar_tracker

        self.entry = ConfigEntry()
        assert asyncio.run(cellar_tracker.async_setup_entry(self.hass, self.entry))
        self.hass.run_tasks()

    def unload(self):
        """As Home Assistant unloads an entry: the platforms, then every
        on_unload callback, the last registered first."""
        import cellar_tracker

        assert asyncio.run(cellar_tracker.async_unload_entry(self.hass, self.entry))
        for undo in reversed(self.entry.unload_callbacks):
            if not inspect.signature(undo).parameters:
                undo()
        self.entry.unload_callbacks.clear()

    def reload(self):
        self.unload()
        self.setup()

    def uncontrolled(self) -> list[str]:
        return [kind for kind, _ in self.hass.bus.events if kind in UNCONTROLLED]

    def sends(self) -> list[str]:
        return [data["location"] for kind, data in self.hass.bus.events if kind.endswith("send")]

    def boards_up(self):
        add_board(self.hass, "1a", state=report(first=0))
        add_board(self.hass, "1b", state=report(first=7))
        add_board(self.hass, "r2", state=report("Rack 2", rack_rows=7, cols=7))

    def older_boards_up(self):
        class _Cellar:  # what add_older needs
            hass = self.hass

        for name in ("1a", "1b", "r2"):
            add_older(_Cellar, name, "on")

    def wanted(self) -> set[str]:
        link = board_link(self.hass)
        return set(link.ctrl._wants) if link is not None else set()


@pytest.fixture
def home(monkeypatch):
    return Installation(monkeypatch)


def test_normal_startup_with_upgraded_boards_never_offers_the_racks_to_the_blueprint(home):
    home.boards_up()
    home.setup()
    assert home.published == [{"Rack 1": "boards", "Rack 2": "boards"}]
    assert home.uncontrolled() == []
    # Handed to the controller at once, with nothing changed since startup.
    assert home.wanted() == {"Rack 1", "Rack 2"}


def test_the_controller_is_up_before_the_first_rebalance(home, monkeypatch):
    """Whatever the first rebalance does, it does with the link in place."""
    import cellar_tracker
    from cellar_tracker import rack_power

    seen = []
    original = rack_power.async_setup_rack_power

    def setup_power(hass, coordinator):
        seen.append((board_link(hass) is not None, directory_tracker(hass)))
        return original(hass, coordinator)

    monkeypatch.setattr(cellar_tracker, "async_setup_rack_power", setup_power)
    home.boards_up()
    home.setup()
    assert seen and seen[0][0], "the board link exists before rack_power"
    assert seen[0][1] is not None, "and the board directory was read"


def test_a_reload_while_home_assistant_runs_keeps_the_racks_owned(home):
    home.boards_up()
    home.setup()
    home.hass.bus.events.clear()
    listeners = len(home.hass.bus.listeners)
    home.reload()
    assert home.published[-1] == {"Rack 1": "boards", "Rack 2": "boards"}
    # The paint automations are listening the whole time: nothing for them.
    assert home.uncontrolled() == []
    assert len(home.hass.bus.listeners) == listeners, "one link, one directory"
    assert home.wanted() == {"Rack 1", "Rack 2"}


def test_an_unreadable_board_store_at_startup_never_offers_the_racks_to_the_blueprint(home):
    home.hass.storage_load_error = OSError("disk")
    home.setup()
    assert home.published == [{"Rack 1": "boards", "Rack 2": "boards"}]
    assert home.uncontrolled() == []


def test_esphome_registering_after_cellartracker_republishes_and_rebalances(home):
    """History unreadable at first and no board seen yet; then the store
    reads and ESPHome registers the boards. The racks stay owned, the grid
    sensors are told (driver attribute), and the controller gets the racks
    without any inventory or lighting change."""
    home.hass.storage_load_error = OSError("disk")
    home.setup()
    link = board_link(home.hass)
    asked = []
    original = link.want
    link.want = lambda location, want: (asked.append(location), original(location, want))
    home.hass.storage_load_error = None
    home.boards_up()
    home.hass.bus.deliver("device_registry_updated", {"action": "create"})
    fire_timers(home.hass, 10)  # the store is read again
    assert home.drivers() == {"Rack 1": "boards", "Rack 2": "boards"}
    # Worked out again against the new specs and reservation, unprompted.
    assert set(asked) == {"Rack 1", "Rack 2"}
    assert home.uncontrolled() == []
    assert home.wanted() == {"Rack 1", "Rack 2"}


def test_boards_appearing_on_a_fresh_install_take_the_racks_over_at_once(home):
    """A complete, empty history: the racks start as in 0.0.47. ESPHome
    registering the first boards hands them to the controller and the grid
    sensors republish, with nothing else changing."""
    home.setup()
    assert home.published == [{"Rack 1": "blueprint", "Rack 2": "blueprint"}]
    told = []
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    async_dispatcher_connect(home.hass, SIGNAL_RACK_LIGHTS, lambda *a: told.append(home.drivers()))
    home.hass.bus.events.clear()
    home.boards_up()
    home.hass.bus.deliver("device_registry_updated", {"action": "create"})
    home.hass.run_tasks()
    assert home.drivers() == {"Rack 1": "boards", "Rack 2": "boards"}
    assert told and told[-1] == {"Rack 1": "boards", "Rack 2": "boards"}
    assert home.wanted() == {"Rack 1", "Rack 2"}
    assert home.uncontrolled() == []


def test_older_boards_get_only_the_controllers_sends_through_startup_and_reload(home):
    home.older_boards_up()
    home.setup()
    assert home.published == [{"Rack 1": "events", "Rack 2": "events"}]
    assert home.uncontrolled() == []
    home.hass.bus.events.clear()
    home.reload()
    assert home.published[-1] == {"Rack 1": "events", "Rack 2": "events"}
    assert home.uncontrolled() == []


def test_unload_leaves_nothing_behind(home):
    home.boards_up()
    home.setup()
    home.unload()
    assert board_link(home.hass) is None
    assert home.hass.bus.listeners == []
    assert DOMAIN not in home.hass.data or not home.hass.data[DOMAIN]


# --- the estimated current is the controller's (re-review of 62c7916, P2) ------


def estimate(home):
    from cellar_tracker.rack_power import estimate as rack_estimate

    return rack_estimate(home.hass)


def test_the_current_estimate_is_what_the_controller_reserves(home):
    """Boards seen but not yet vouched for are reserved at their maximum:
    the sensor shows that reservation, not the 0.0.47 estimate, and says it
    is not complete."""
    home.boards_up()
    home.setup()
    link = board_link(home.hass)
    shown = estimate(home)
    assert shown["amps"] == round(link.ctrl.reserved_a(), 2)
    assert shown["amps"] > 14.0
    assert shown["complete"] is False
    assert shown["uncertain_racks"] == ["Rack 1", "Rack 2"]
    assert shown["unseen_a"] == round(link.ctrl.external_a, 2)


def test_an_older_half_of_rack_1_shows_in_the_estimate(home):
    """1A and rack 2 upgraded, 1B still older: 1B's seven rows are held at
    full white (7 x 74 x 61 mA = 31.598 A) and the estimate says so."""
    add_board(home.hass, "1a", state=report(first=0))
    add_board(home.hass, "r2", state=report("Rack 2", rack_rows=7, cols=7))

    class _Cellar:
        hass = home.hass

    add_older(_Cellar, "1b", "on")
    home.setup()
    shown = estimate(home)
    assert shown["unseen_a"] >= 31.598 - 0.01
    assert shown["amps"] >= 31.598
    assert shown["complete"] is False


def test_a_confirmation_that_releases_power_updates_the_estimate(home):
    """Older boards: the paint blueprint confirms each send; two seconds
    later the reservation falls, and the sensor is told."""
    from cellar_tracker.board_link import TICK

    home.older_boards_up()
    home.setup()
    link = board_link(home.hass)
    before = estimate(home)["amps"]
    assert before == round(link.ctrl.reserved_a(), 2)
    assert before > 14.0, "unknown at first: at their maximum"
    clock = [link.clock() + 0.0]
    link._clock = lambda: clock[0]
    told = []
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    async_dispatcher_connect(home.hass, SIGNAL_RACK_LIGHTS, lambda *a: told.append(estimate(home)))

    def tick(seconds):
        for _ in range(int(seconds / TICK)):
            clock[0] += TICK
            fire_timers(home.hass, TICK)

    # Confirm every send the controller makes until the racks have settled.
    for _ in range(30):
        for kind, data in list(home.hass.bus.events):
            if kind == "cellartracker_rack_send":
                home.hass.bus.events.remove((kind, data))
                home.hass.bus.deliver(
                    "cellartracker_rack_sent", {"location": data["location"], "op": data["op"]}
                )
        tick(3)
    assert told, "the sensor is told as reservations change"
    assert told[-1]["amps"] == round(link.ctrl.reserved_a(), 2)
    assert estimate(home)["amps"] == told[-1]["amps"]
    assert told[-1]["amps"] < before, "released once confirmed and settled"
    assert estimate(home)["uncertain_racks"] == ["Rack 1", "Rack 2"], "never confirmed: older"


# --- every target runs on the event loop (re-review of 7d0895e, P1) -------------


def test_every_dispatcher_target_listener_and_timer_runs_on_the_event_loop(home):
    """Home Assistant runs a plain (undecorated, synchronous) function as an
    executor job. Every target the integration registers - dispatcher
    signals, bus listeners and filters, timers - is a callback or a
    coroutine function. (The stubs check each registration as it happens;
    this walks what a running installation holds.)"""
    import inspect as _inspect

    home.older_boards_up()
    home.boards_up()
    home.setup()
    home.hass.bus.deliver("device_registry_updated", {"action": "create"})
    home.hass.run_tasks()
    targets = [t for ts in home.hass.data.get("_dispatcher", {}).values() for t in ts]
    targets += [listener for _, listener in home.hass.bus.listeners]
    targets += [action for _, action, cancelled in home.hass.later if not cancelled]
    from cellar_tracker.const import SIGNAL_BOARD_LINK

    board_link_targets = home.hass.data["_dispatcher"][SIGNAL_BOARD_LINK]
    assert board_link_targets, "rack_power follows the link"
    for target in board_link_targets:
        assert getattr(target, "_hass_callback", False), target
    for target in targets:
        func = getattr(target, "__func__", target)
        if not (getattr(func, "__module__", "") or "").startswith("cellar_tracker"):
            continue
        assert _inspect.iscoroutinefunction(func) or getattr(func, "_hass_callback", False), func
