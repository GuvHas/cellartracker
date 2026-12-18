"""Stage 5: the diagnostic inventory is the directory's, every board in it.

docs/board-protocol.md 8.7 (Gustav 22:42Z, P2): boards the controller
holds outside its specs (unplaced, unverified, suspect after a reflash) are
listed with their conservative reservation, uncovered rows with theirs, and
the parts add up to the controller's estimate.
"""

from __future__ import annotations

import pytest
from test_board_directory import KEY
from test_board_link import Cellar, add_older, reflashed_1a


def by_name(inventory):
    return {board["name"]: board for board in inventory["boards"]}


def adds_up(link, inventory):
    parts = sum(b["reserved_a"] for b in inventory["boards"] if not b["older"])
    parts += sum(r["older_reserved_a"] or 0.0 for r in inventory["racks"])
    parts += sum(r["uncovered_a"] for r in inventory["racks"])
    return parts == pytest.approx(link.ctrl.reserved_a())


def test_healthy_boards_are_listed_with_their_racks_and_rows():
    cellar = Cellar()
    cellar.owned_all()
    inv = cellar.link.inventory()
    boards = by_name(inv)
    assert set(boards) == {"winerack1aled", "winerack1bled", "winerackr2led"}
    assert boards["winerack1aled"]["rack"] == "Rack 1"
    assert boards["winerack1aled"]["rows"] == "A-G"
    assert boards["winerack1bled"]["rows"] == "H-N"
    assert boards["winerackr2led"]["rows"] == "A-G"
    assert all(b["held_outside"] is False for b in boards.values())
    assert all(b["status"] == "reporting" for b in boards.values())
    assert [r["uncovered_rows"] for r in inv["racks"]] == ["", ""]
    assert adds_up(cellar.link, inv)
    assert inv["budget_a"] == 14.0


def test_a_board_suspect_after_a_reflash_stays_listed_with_its_reservation():
    cellar = reflashed_1a()
    inv = cellar.link.inventory()
    a = by_name(inv)["winerack1aled"]
    assert a["held_outside"] is True
    assert a["status"] == "unverified"
    assert a["delivery"] == "unknown"
    assert a["pending_reason"] == "topology_incomplete"
    assert a["reserved_a"] >= 14 * 74 * 61 / 1000 - 1e-6, "every row of rack 1 at full white"
    assert adds_up(cellar.link, inv)


def test_mixed_firmware_on_rack_1_shows_the_uncovered_rows():
    cellar = Cellar(boards=("1a", "r2"))
    add_older(cellar, "1b", "on")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()
    inv = cellar.link.inventory()
    rack1 = next(r for r in inv["racks"] if r["location"] == "Rack 1")
    assert rack1["uncovered_rows"] == "H-N"
    assert rack1["uncovered_a"] == pytest.approx(7 * 74 * 61 / 1000)
    older = by_name(inv)["winerack1bled"]
    assert older["older"] is True and older["rack"] is None
    assert adds_up(cellar.link, inv)


def test_an_older_rack_has_its_own_delivery():
    from test_board_link import legacy_cellar

    cellar = legacy_cellar()
    inv = cellar.link.inventory()
    rack2 = next(r for r in inv["racks"] if r["location"] == "Rack 2")
    assert rack2["driver"] == "events"
    assert rack2["older"] is not None
    assert rack2["older"]["delivery"] in ("unconfirmed", "unknown")
    assert adds_up(cellar.link, inv)


def test_times_are_timestamps_that_do_not_move_while_nothing_happens():
    cellar = Cellar()
    cellar.owned_all()
    first = cellar.link.inventory()
    cellar.clock.now += 300
    later = cellar.link.inventory()
    assert by_name(first) == by_name(later), "nothing happened: nothing changed"
    report_at = by_name(first)["winerack1aled"]["last_report_at"]
    assert isinstance(report_at, str) and report_at.endswith("+00:00")


def test_board_keys_are_not_lost_but_the_inventory_names_them():
    cellar = Cellar()
    cellar.owned_all()
    keys = {b["key"] for b in cellar.link.inventory()["boards"]}
    assert keys == {KEY["1a"], KEY["1b"], KEY["r2"]}
