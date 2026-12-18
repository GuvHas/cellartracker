"""CellarTracker inside a real Home Assistant (docs/validation-0.0.48.md).

pytest-homeassistant-custom-component gives each test a running Home
Assistant: real config entries, registries, Repairs, Store (in memory), event
bus, state machine, timers and HTTP. Only the outside world is stood in for:

- CellarTracker's API (``async_fetch_inventory_payload`` returns a fixed
  export);
- the ESPHome integration: each board is what ESPHome creates for it (an
  ``esphome`` config entry with its ``device_name``, a device with its MAC
  connection, manufacturer and model, the ``Display state`` sensor under
  ESPHome's own unique id, its actions as ``esphome.<node>_<action>``
  services). Behind a 0.0.48 board's actions is the reference board model
  (board_protocol.BoardModel, which the C++ firmware is tested against): a
  call changes the board and it publishes its new Display state, as the
  firmware does.

Never imports from tests/: that suite installs stub Home Assistant modules.
"""

from __future__ import annotations

import asyncio
import datetime as _datetime
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.cellar_tracker import board_link as board_link_module
from custom_components.cellar_tracker.board_link import board_link
from custom_components.cellar_tracker.board_protocol import (
    BoardModel,
    Command,
    Legacy,
    Levels,
    Locate,
    Manual,
    Open,
    Paint,
    Probe,
    SetLevels,
)
from custom_components.cellar_tracker.const import DOMAIN

# Older releases of the plugin (2024.11's, for the minimum-version check)
# lack this line of its patch_time; mashumaro needs it under freezegun.
if not hasattr(_datetime, "HAFakeDatetime"):
    from pytest_homeassistant_custom_component import patch_time as _patch_time

    _datetime.HAFakeDatetime = getattr(  # type: ignore[attr-defined]
        _patch_time, "HAFakeDatetime", _datetime.datetime
    )

RACKS = "Rack 1: 14x13\nRack 2: 7x7"
HEADER = "iWine\tWine\tLocation\tBin\tValuation\tBeginConsume\tEndConsume\tVintage"
CELLAR = "\n".join(
    [
        HEADER,
        "1\tChateau Un\tRack 1\tA1\t100\t2020\t2030\t2015",
        "2\tChateau Deux\tRack 1\tH3\t80\t2020\t2030\t2016",
        "3\tBodega Tres\tRack 2\tB2\t40\t2020\t2030\t2018",
    ]
)

V2_ACTIONS = ("paint_v2", "locate_v2", "levels_v2", "manual_v2", "probe_v2", "open_v2")
#: The older firmware's actions (every board keeps them, 0.0.48 too).
LEGACY_ACTIONS = (
    "light_rack",
    "replace_rack",
    "light_rack_levels",
    "replace_rack_levels",
    "light_row",
    "light_bin",
    "clear_all",
    "set_manual_control",
    "set_levels",
)
AMBIENT = (255, 140, 40)
LOCATE = (150, 120, 0)


@dataclass
class Spec:
    """One physical board as its YAML declares it."""

    name: str  # the ESPHome node name
    mac: str
    location: str
    first_row: int
    row_count: int
    rack_rows: int
    cols: int
    strand_ma: int
    din_column: int
    boot: int


SPECS = {
    "1a": Spec("winerack1aled", "aa:00:00:00:00:1a", "Rack 1", 0, 7, 14, 13, 1300, 1, 0x1A1A0001),
    "1b": Spec("winerack1bled", "aa:00:00:00:00:1b", "Rack 1", 7, 7, 14, 13, 1300, 1, 0x1B1B0001),
    "r2": Spec("winerack2led", "aa:00:00:00:00:02", "Rack 2", 0, 7, 7, 7, 750, 7, 0x02020001),
}
KEY = {short: f"mac:{spec.mac}" for short, spec in SPECS.items()}


def command_of(action: str, data: dict[str, Any]) -> Command:
    """The board_protocol command an ESPHome action call stands for."""
    boot = int(data["boot"], 16)
    if action in ("probe_v2", "open_v2"):
        return (Probe if action == "probe_v2" else Open)(boot, data["nonce"])
    session = int(data["session"])
    if action == "manual_v2":
        return Manual(boot, data["pseq"], data["manual"], session=session)
    levels = Levels(
        data["level"],
        data["locate_level"],
        (data["ambient_r"], data["ambient_g"], data["ambient_b"]),
    )
    if action == "levels_v2":
        return SetLevels(boot, data["lseq"], levels, session=session)
    if action == "locate_v2":
        return Locate(
            boot, data["pseq"], data["lseq"], data["grid"], data["bin_id"],
            (data["r"], data["g"], data["b"]), data["seconds"], levels, session=session,
        )  # fmt: skip
    return Paint(
        boot, data["pseq"], data["lseq"], data["grid"], data["replace"], levels, session=session
    )


def legacy_of(action: str, data: dict[str, Any]) -> Legacy:
    """An older-firmware action call, as the board takes it."""
    levels = None
    if "level" in data:
        levels = Levels(
            data["level"],
            data.get("locate_level", 100),
            (data.get("ambient_r", 0), data.get("ambient_g", 0), data.get("ambient_b", 0)),
        )
    return Legacy(
        action,
        grid=data.get("grid", ""),
        levels=levels,
        bin=data.get("bin_id", ""),
        colour=(data.get("r", 0), data.get("g", 0), data.get("b", 0)),
        seconds=data.get("seconds", 0),
        manual=bool(data.get("manual", False)),
        row=data.get("row", ""),
        states=data.get("states", ""),
    )


@dataclass
class Board:
    """One board as the ESPHome integration presents it to Home Assistant."""

    hass: HomeAssistant
    spec: Spec
    version: str
    entry: MockConfigEntry
    device_id: str
    model: BoardModel | None
    entity_id: str | None = None
    light_id: str | None = None
    #: Every action call: (action, data).
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    #: Takes its calls but publishes nothing (a lost report).
    silent: bool = False
    #: Its actions raise (ESPHome not connected to it).
    raising: bool = False
    #: Takes calls and changes nothing: no answer to probes or opens either.
    deaf: bool = False
    registered: list[str] = field(default_factory=list)
    #: While set and not open, each call waits for it (a slow board).
    gate: asyncio.Event | None = None

    @property
    def reporting(self) -> bool:
        return self.model is not None

    @property
    def key(self) -> str:
        return f"mac:{self.spec.mac}"

    def v2_calls(self) -> list[str]:
        return [a for a, _ in self.calls if a in V2_ACTIONS]

    # -- ESPHome's side

    def register_actions(self, actions: tuple[str, ...] | None = None) -> None:
        names = actions or ((*V2_ACTIONS, *LEGACY_ACTIONS) if self.reporting else LEGACY_ACTIONS)
        for action in names:
            self.hass.services.async_register(
                "esphome", f"{self.spec.name}_{action}", self._handler(action)
            )
            self.registered.append(action)

    def remove_action(self, action: str) -> None:
        self.hass.services.async_remove("esphome", f"{self.spec.name}_{action}")
        self.registered.remove(action)

    def _handler(self, action: str) -> Callable[[ServiceCall], Any]:
        async def handle(call: ServiceCall) -> None:
            self.calls.append((action, dict(call.data)))
            if self.gate is not None:
                await self.gate.wait()
            if self.raising:
                raise RuntimeError(f"{self.spec.name} is not connected")
            if self.model is None or self.deaf:
                return
            if action in V2_ACTIONS:
                self.model.accept(command_of(action, dict(call.data)))
            else:
                self.model.accept(legacy_of(action, dict(call.data)))
            if not self.silent:
                self.publish()

        return handle

    def publish(self) -> None:
        """The board's newest Display state reaches Home Assistant."""
        assert self.model is not None and self.entity_id is not None
        self.hass.states.async_set(self.entity_id, self.model.reports[-1])

    def unavailable(self) -> None:
        for entity_id in (self.entity_id, self.light_id):
            if entity_id:
                self.hass.states.async_set(entity_id, "unavailable")

    def back(self) -> None:
        if self.light_id:
            self.hass.states.async_set(self.light_id, "on")
        if self.model is not None:
            self.publish()

    def reboot(self, boot: int) -> None:
        assert self.model is not None
        self.model.reboot(boot)
        self.publish()


def make_model(spec: Spec) -> BoardModel:
    return BoardModel(
        spec.location, spec.first_row, spec.row_count, spec.rack_rows, spec.cols,
        spec.boot, AMBIENT, LOCATE, spec.strand_ma, spec.din_column,
    )  # fmt: skip


def add_board(
    hass: HomeAssistant,
    short: str,
    *,
    version: str = "0.0.48",
    entities: bool = True,
    state: bool = True,
    actions: bool = True,
) -> Board:
    """A board as ESPHome registers it: entry, device, entities, actions."""
    spec = SPECS[short]
    entry = MockConfigEntry(
        domain="esphome",
        title=spec.name,
        unique_id=spec.mac,
        data={"host": f"{spec.name}.local", "port": 6053, "device_name": spec.name},
    )
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, spec.mac)},
        manufacturer="guvhas",
        model="cellartracker",
        name=spec.name,
        sw_version=f"{version} (ESPHome 2026.12.0)",
    )
    reporting = version >= "0.0.48"
    board = Board(hass, spec, version, entry, device.id, make_model(spec) if reporting else None)
    if entities:
        add_entities(board, state=state)
    if actions:
        board.register_actions()
    return board


def add_entities(board: Board, *, state: bool = True) -> None:
    registry = er.async_get(board.hass)
    spec = board.spec
    if board.reporting:
        entity = registry.async_get_or_create(
            "sensor",
            "esphome",
            f"{spec.mac}/0/text_sensor/Display state",
            config_entry=board.entry,
            device_id=board.device_id,
            suggested_object_id=f"{spec.name}_display_state",
            original_name="Display state",
        )
        board.entity_id = entity.entity_id
    light = registry.async_get_or_create(
        "light",
        "esphome",
        f"{spec.mac}/0/light/Rack",
        config_entry=board.entry,
        device_id=board.device_id,
        suggested_object_id=f"{spec.name}_rack",
        original_name="Rack",
    )
    board.light_id = light.entity_id
    if state:
        board.back()


async def setup_cellar(
    hass: HomeAssistant, *, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="CellarTracker",
        unique_id="cellar",
        data={"username": "cellar", "password": "secret"},
        options={"racks": RACKS, **(options or {})},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def issues(hass: HomeAssistant, prefix: str = "") -> list[str]:
    return sorted(
        issue_id
        for (domain, issue_id) in ir.async_get(hass).issues
        if domain == DOMAIN and issue_id.startswith(prefix)
    )


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """CellarTracker is a custom integration."""


def full_cellar() -> str:
    """Every bin of both racks holds a bottle: the heaviest picture."""
    rows = [HEADER]
    n = 0
    for location, height, width in (("Rack 1", 14, 13), ("Rack 2", 7, 7)):
        for r in range(height):
            for c in range(width):
                n += 1
                rows.append(
                    f"{n}\tWine {n}\t{location}\t{chr(65 + r)}{c + 1}\t50\t2020\t2040\t2015"
                )
    return "\n".join(rows)


@pytest.fixture
def cellar_payload() -> str:
    """The export CellarTracker returns (a module may override it)."""
    return CELLAR


@pytest.fixture(autouse=True)
def cellartracker_api(cellar_payload: str):
    """CellarTracker's API answers with a fixed export."""

    async def fetch(hass: HomeAssistant, username: str, password: str) -> str:
        return cellar_payload

    with patch("custom_components.cellar_tracker.cellar_data.async_fetch_inventory_payload", fetch):
        yield


@pytest.fixture(autouse=True)
def storage_reads_like_files(hass_storage: dict[str, Any]):
    """The in-memory storage read like the files it stands for.

    pytest-homeassistant-custom-component's mock load leaves what it read in
    the Store's pending-write slot, so a second load through the same
    instance returns the first read, not what was written since. Home
    Assistant's file store reads the file again (the slot only holds a write
    not yet made). The board directory reads its writes back through
    separate instances (board_store.VerifiedStore), which the mock would
    otherwise always fail.
    """
    from homeassistant.helpers import storage

    mocked = storage.Store._async_load

    async def load(store: storage.Store) -> Any:
        pending = store._data is not None
        try:
            return await mocked(store)
        finally:
            if not pending:
                store._data = None

    with patch.object(storage.Store, "_async_load", load):
        yield


@pytest.fixture(autouse=True)
def controller_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The board link's clock follows Home Assistant's (frozen) time.

    In production it is time.monotonic; here it reads dt_util.utcnow, so that
    time travel (freezer + async_fire_time_changed) moves the controller and
    Home Assistant's timers together. This is the only seam.
    """
    defaults = board_link_module.async_setup_board_link.__defaults__
    assert defaults is not None and len(defaults) == 2
    monkeypatch.setattr(
        board_link_module.async_setup_board_link,
        "__defaults__",
        (defaults[0], lambda: dt_util.utcnow().timestamp()),
    )


@pytest.fixture
def advance(hass: HomeAssistant, freezer):
    """Let time pass in one-second steps, as the link's tick timer does."""

    async def run(seconds: float, step: float = 1.0, on: HomeAssistant | None = None) -> None:
        target = on or hass
        left = seconds
        while left > 0:
            d = min(step, left)
            freezer.tick(timedelta(seconds=d))
            async_fire_time_changed(target)
            await target.async_block_till_done()
            left -= d
        # Calls made in the last step may still be running.
        await asyncio.sleep(0)
        await target.async_block_till_done()

    return run


def link(hass: HomeAssistant):
    found = board_link(hass)
    assert found is not None
    return found
