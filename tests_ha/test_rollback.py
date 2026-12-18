"""Rolling back to 0.0.47 and upgrading again (Gustav's final RC review, P2).

The released 0.0.47 integration (git tag 0.0.47) runs against 0.0.48 boards
(the reference board model) and the 0.0.48 paint blueprint - what a person
has after downgrading the integration in HACS without re-flashing or
re-importing. Then 0.0.48 again, on the same boards, the same boot and the
same stored board directory.

Each phase is its own Home Assistant (a restart), sharing the in-memory
storage. Registries start empty in each (device ids change), as in test 3.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tarfile
import types
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_test_home_assistant,
)
from test_upgrade import PAINT, legacy_calls, paint_automations, use_config_dir

from conftest import CELLAR, KEY, add_board, issues, link, setup_cellar

REPO = Path(__file__).resolve().parents[1]
RELEASED = "0.0.47"
ALL = ("1a", "1b", "r2")


def released_integration(tmp_path: Path, tag: str = RELEASED) -> Path:
    """The integration as released: ``custom_components`` from the git tag."""
    try:
        archive = subprocess.run(
            ["git", "-C", str(REPO), "archive", "--format=tar", tag, "custom_components"],
            check=True,
            capture_output=True,
        ).stdout
    except subprocess.CalledProcessError as err:  # pragma: no cover - CI fetches the tag
        pytest.fail(
            f"git tag {tag} is needed for the rollback test "
            f"(git fetch origin refs/tags/{tag}:refs/tags/{tag}): {err.stderr.decode()}"
        )
    root = tmp_path / f"release-{tag}"
    with tarfile.open(fileobj=BytesIO(archive)) as tar:
        tar.extractall(root, filter="data")
    return root


@contextmanager
def running(root: Path) -> Iterator[None]:
    """Home Assistant imports ``custom_components`` from ``root`` meanwhile.

    The candidate's modules are set aside and put back afterwards (the
    fixtures hold references to them); the released ones are dropped.
    """

    def ours(name: str) -> bool:
        return name == "custom_components" or name.startswith("custom_components.")

    kept = {name: module for name, module in sys.modules.items() if ours(name)}
    for name in kept:
        del sys.modules[name]
    package = types.ModuleType("custom_components")
    package.__path__ = [str(root / "custom_components")]
    sys.modules["custom_components"] = package
    try:
        from custom_components.cellar_tracker import const

        assert const.FIRMWARE_VERSION == RELEASED

        async def fetch(hass: Any, username: str, password: str) -> str:
            return CELLAR

        fetcher = "custom_components.cellar_tracker.cellar_data.async_fetch_inventory_payload"
        with patch(fetcher, fetch):
            yield
    finally:
        for name in [name for name in sys.modules if ours(name)]:
            del sys.modules[name]
        sys.modules.update(kept)


async def automations_at_start(hass, boards) -> None:
    """The paint automations set up while Home Assistant starts, so that
    their "started" trigger fires once it has, as after a restart."""
    hass.set_state(CoreState.not_running)
    await paint_automations(hass, boards)
    await hass.async_start()  # start, startup jobs, started
    await settle()


async def settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.fixture
def passes(freezer):
    """Time passing while the paint blueprint's runs wait in delays.

    Never async_block_till_done there: it waits for those runs, and their
    delays end only when the frozen time moves (conftest's advance does
    that between waits, which is fine while no run is delayed).
    """

    async def run(hass, seconds: int) -> None:
        for _ in range(seconds):
            freezer.tick(timedelta(seconds=1))
            async_fire_time_changed(hass)
            await settle()

    return run


# As test 3: the extra instances' registries and stores leave timers on the
# shared loop after they stop on some releases of the plugin (2026.10's): a
# harness artifact, reported as a warning instead of a failure.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_21_rollback_to_0047_and_back(hass, hass_storage, tmp_path, advance, passes):
    # --- 0.0.48 as installed: sessions open, the board directory stored.
    use_config_dir(hass, tmp_path, PAINT)
    boards = {s: add_board(hass, s) for s in ALL}
    entry = await setup_cellar(hass)
    await paint_automations(hass, boards)
    await advance(20)
    ln = link(hass)
    sessions = {s: ln.ctrl.sessions.owned(b.key) for s, b in boards.items()}
    assert all(sessions.values())
    models = {s: b.model for s, b in boards.items()}
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    directory = hass_storage["cellar_tracker.boards"]["data"]
    assert sorted(directory["boards"]) == sorted(KEY.values())

    # --- 0.0.47 from HACS, boards and blueprint left at 0.0.48.
    root = released_integration(tmp_path)
    with running(root):
        async with async_test_home_assistant() as old:
            from homeassistant import loader

            old.data.pop(loader.DATA_CUSTOM_COMPONENTS)
            old.config.config_dir = str(tmp_path)
            rolled = {s: add_board(old, s) for s in ALL}
            for short, board in rolled.items():
                board.model = models[short]  # the same physical boards, same boot
                board.publish()
            entry_old = await setup_cellar(old)
            await automations_at_start(old, rolled)
            await passes(old, 10)

            # Overview: every board painted through the blueprint's older
            # actions (no driver attribute: its 0.0.47 branch), never v2.
            for short, board in rolled.items():
                assert "replace_rack_levels" in legacy_calls(board), short
                assert board.v2_calls() == [], short
                assert board.model.grid == board.model.grid.upper()
            assert rolled["1a"].model.grid[0] != ".", "Chateau Un in A1 is lit"

            # Brightness.
            await old.services.async_call(
                "number", "set_value",
                {"entity_id": "number.cellartracker_rack_2_brightness", "value": 40},
                blocking=True,
            )  # fmt: skip
            await passes(old, 5)
            assert rolled["r2"].model.levels.level == 40

            # Locating a bottle.
            await old.services.async_call(
                "cellar_tracker", "locate_bottle",
                {"location": "Rack 2", "bin": "B2", "seconds": 60}, blocking=True,
            )  # fmt: skip
            await passes(old, 5)
            assert rolled["r2"].model.locator is not None
            assert rolled["r2"].model.locator.key()[0] == "B2"

            # Manual control on and off.
            manual = "switch.cellartracker_rack_2_manual_control"
            await old.services.async_call("switch", "turn_on", {"entity_id": manual}, blocking=True)
            await passes(old, 5)
            assert rolled["r2"].model.manual is True
            await old.services.async_call(
                "switch", "turn_off", {"entity_id": manual}, blocking=True
            )
            await passes(old, 5)
            assert rolled["r2"].model.manual is False

            # Lights off.
            await old.services.async_call("cellar_tracker", "turn_off_racks", {}, blocking=True)
            await passes(old, 5)
            assert all(set(b.model.grid) == {"."} for b in rolled.values())

            # Reconnect: the blueprint repaints a board that comes back.
            await old.services.async_call("cellar_tracker", "show_overview", {}, blocking=True)
            await passes(old, 5)
            shown = rolled["r2"].model.grid
            before = len(legacy_calls(rolled["r2"]))
            rolled["r2"].unavailable()
            await passes(old, 5)
            rolled["r2"].model.reboot(0x02020002)  # power cut: dark, new boot
            rolled["r2"].back()
            await passes(old, 10)
            assert len(legacy_calls(rolled["r2"])) > before
            assert rolled["r2"].model.grid == shown

            # Newer firmware is not outdated to 0.0.47; nothing else raised.
            assert issues(old) == []
            # 0.0.47 never touches the board directory.
            assert hass_storage["cellar_tracker.boards"]["data"] == directory
            await passes(old, 70)  # every run of the blueprint ends
            assert await old.config_entries.async_unload(entry_old.entry_id)
            await old.async_block_till_done()
            await old.async_stop(force=True)  # a restart: this one is gone

    # --- 0.0.48 again: fresh sessions, the same history, nothing raised.
    async with async_test_home_assistant() as again:
        from homeassistant import loader

        again.data.pop(loader.DATA_CUSTOM_COMPONENTS)
        again.config.config_dir = str(tmp_path)
        back = {s: add_board(again, s) for s in ALL}
        for short, board in back.items():
            board.model = models[short]
            board.publish()
        entry2 = await setup_cellar(again)
        await automations_at_start(again, back)
        await advance(20, on=again)
        ln = link(again)
        for short, board in back.items():
            owned = ln.ctrl.sessions.owned(board.key)
            assert owned is not None, short
            if short == "r2":
                assert owned[0] == 0x02020002, "the boot it came back with"
            else:
                assert owned[0] == sessions[short][0], "the same boot"
                assert owned[1] > sessions[short][1], "a new session"
            assert again.states.get(f"sensor.{board.spec.name}_delivery").state == "confirmed"
        assert ln.driver("Rack 1") == "boards" and ln.driver("Rack 2") == "boards"
        assert sorted(ln.ctrl.board_keys()) == sorted(KEY.values())
        assert all(legacy_calls(b) == [] for b in back.values()), "the blueprint stands aside"
        await again.services.async_call(
            "number", "set_value",
            {"entity_id": "number.cellartracker_rack_2_brightness", "value": 60}, blocking=True,
        )  # fmt: skip
        await advance(70, on=again)
        assert back["r2"].model.levels.level == 60
        assert all(legacy_calls(b) == [] for b in back.values()), "the controller sends"
        assert issues(again) == []
        assert await again.config_entries.async_unload(entry2.entry_id)
        await again.async_block_till_done()
        await again.async_stop(force=True)
