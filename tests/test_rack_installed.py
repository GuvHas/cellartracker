"""A rack whose boards are not installed yet (0.0.49).

The integration cannot tell an unpowered board from one that dropped off
Wi-Fi with its LEDs lit, so a rack of boards that are not there was reserved
at its maximum (rack 1, 63 A on Gustav's cellar, 2026-12-18) and every
increase on every rack waited for ever. The person says so instead: a rack
marked "boards not installed" reserves nothing and is sent nothing - unless a
reporting board places itself on it, which is proof it is there.
"""

from __future__ import annotations

import pytest
from test_board_directory import RACKS
from test_board_link import Cellar, add_older

from cellar_tracker.board_link import board_accounting
from cellar_tracker.board_topology import Directory, RackStatus
from cellar_tracker.rack_installed import absent, set_installed


def cellar_without_rack_1():
    """Gustav's cellar: rack 2 on 0.0.48, 1A and 1B older and not connected."""
    cellar = Cellar(boards=("r2",))
    add_older(cellar, "1a", "unavailable")
    add_older(cellar, "1b", "unavailable", mac="AA:00:00:00:00:B2")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()
    return cellar


def test_boards_not_there_block_everything_until_marked():
    cellar = cellar_without_rack_1()
    reserved, _, _ = cellar.link.estimate()
    assert reserved > 14.0, "rack 1 held at its maximum"
    assert cellar.link.driver("Rack 1") == "events"


def test_a_rack_marked_not_installed_reserves_nothing_and_is_not_driven():
    cellar = cellar_without_rack_1()
    set_installed(cellar.hass, "Rack 1", False)
    cellar.hass.settle()
    link = cellar.link
    assert absent(cellar.hass) == frozenset({"rack 1"})
    assert "rack:rack 1" not in link.ctrl.board_keys()
    reserved, uncertain, unseen = link.estimate()
    assert reserved < 14.0 and unseen == 0.0
    assert "Rack 1" not in uncertain
    assert link.driver("Rack 1") == "not_installed"
    assert link.driver("Rack 2") == "boards"
    # Installed again: held at its maximum until its boards are heard from.
    set_installed(cellar.hass, "rack 1", True)
    cellar.hass.settle()
    assert "rack:rack 1" in link.ctrl.board_keys()
    assert link.estimate()[0] > 14.0


def test_uncovered_rows_of_a_rack_marked_not_installed_reserve_nothing():
    result = Directory(
        racks={"rack 1": RackStatus("rack 1", "unknown", frozenset(), frozenset(range(14)), ())}
    )
    both = board_accounting(result, RACKS)
    found = board_accounting(result, RACKS, frozenset({"rack 1"}))
    assert both.uncovered["rack 1"][1] == pytest.approx(14 * 74 * 61 / 1000)
    assert "rack 1" not in found.uncovered
    assert found.external_a == pytest.approx(both.external_a - 14 * 74 * 61 / 1000)


def test_a_reporting_board_on_a_rack_marked_not_installed_still_counts():
    """The switch stands in only for boards that are not there: a board that
    reports from the rack is, and draws what it draws."""
    cellar = Cellar(boards=("1a", "1b", "r2"))
    cellar.owned_all()
    set_installed(cellar.hass, "Rack 1", False)
    cellar.hass.settle()
    link = cellar.link
    assert link.driver("Rack 1") == "boards"
    assert sorted(link.ctrl.board_keys()) == sorted(
        k for k in link.ctrl.board_keys() if k.startswith("mac:")
    )
    assert len(link.ctrl.board_keys()) == 3


@pytest.mark.parametrize("location", ["Rack 1", "rack  1", "RACK 1"])
def test_marks_follow_the_location_key(location):
    cellar = cellar_without_rack_1()
    set_installed(cellar.hass, location, False)
    assert absent(cellar.hass) == frozenset({"rack 1"})


# --- the switch -------------------------------------------------------------


def switches():
    import asyncio

    from cellar_tracker.switch import RackBoardsInstalledSwitch, async_setup_entry
    from conftest import ConfigEntry, FakeCoordinator, ViewHass

    hass = ViewHass({})
    coordinator = FakeCoordinator(racks="Rack 1: 14x13\nRack 2: 7x7")
    entry = ConfigEntry(entry_id="e1", data={})
    entry.runtime_data = coordinator
    added: list = []
    asyncio.run(async_setup_entry(hass, entry, added.extend))
    found = [s for s in added if isinstance(s, RackBoardsInstalledSwitch)]
    for switch in found:
        switch.hass = hass
    return hass, found


def test_one_boards_installed_switch_per_rack_on_by_default():
    _, found = switches()
    assert [s.translation_placeholders for s in found] == [{"rack": "Rack 1"}, {"rack": "Rack 2"}]
    assert all(s.translation_key == "rack_boards_installed" for s in found)
    assert all(s.unique_id.startswith("e1_rack_boards_installed_rack_") for s in found)
    assert len({s.unique_id for s in found}) == 2
    assert all(s.is_on for s in found)
    assert all(s.entity_category == "config" for s in found)


def test_turning_it_off_is_saved_and_read_back_after_a_restart():
    import asyncio

    from cellar_tracker import rack_installed

    hass, (rack1, rack2) = switches()
    asyncio.run(rack1.async_turn_off())
    assert not rack1.is_on and rack2.is_on
    assert absent(hass) == frozenset({"rack 1"})
    stored = hass.__dict__["storage_backend"][rack_installed.STORAGE_KEY]
    assert stored == {"not_installed": ["rack 1"]}
    # A restart: memory gone, the file read before the link starts.
    for key in [k for k in hass.data if k.startswith("cellar_tracker_racks_not_installed")]:
        del hass.data[key]
    assert absent(hass) == frozenset()
    asyncio.run(rack_installed.async_load_installed(hass))
    assert absent(hass) == frozenset({"rack 1"})
    asyncio.run(rack1.async_turn_on())
    assert absent(hass) == frozenset() and rack1.is_on


def test_an_unreadable_file_marks_nothing():
    import asyncio

    from cellar_tracker import rack_installed
    from conftest import ViewHass

    hass = ViewHass({})
    hass.__dict__.setdefault("storage_backend", {})[rack_installed.STORAGE_KEY] = {
        "not_installed": "rack 1"
    }
    asyncio.run(rack_installed.async_load_installed(hass))
    assert absent(hass) == frozenset()


def test_the_dashboard_api_says_a_rack_has_no_boards_installed():
    from cellar_tracker.board_link import rack_boards

    cellar = cellar_without_rack_1()
    before = rack_boards(cellar.hass)["racks"]
    assert before["Rack 1"]["not_installed"] is False
    set_installed(cellar.hass, "Rack 1", False)
    cellar.hass.settle()
    racks = rack_boards(cellar.hass)["racks"]
    assert racks["Rack 1"] == {
        "boards": [],
        "uncovered_rows": "",
        "uncovered_a": 0.0,
        "not_installed": True,
    }
    assert racks["Rack 2"]["not_installed"] is False
