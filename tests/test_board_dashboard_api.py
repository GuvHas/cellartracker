"""Stage 5: the lighting API lists each rack's boards for the dashboard.

docs/board-protocol.md 8.7 section 5 (Gustav 22:42Z): per rack, a ``boards``
list with each board's chip label, rows, delivery, pending reason,
reservation, last confirmation, retries and failure reason, plus the rack's
uncovered rows; and the controller's estimate with the effective budget.
Reading it changes nothing: opening the page sends nothing to any board.
"""

from __future__ import annotations

from test_board_directory import KEY
from test_board_link import Cellar, add_older, legacy_cellar, reflashed_1a

from cellar_tracker.board_link import CHIP_FIELDS, rack_boards
from cellar_tracker.board_power import Want
from cellar_tracker.board_protocol import Levels

AMBER = (255, 140, 40)


def test_each_rack_lists_its_boards_with_short_labels():
    cellar = Cellar()
    cellar.owned_all()
    cellar.link.want("Rack 2", Want("U" * 7 + "." * 42, None, Levels(50, 100, AMBER)))
    cellar.ticks(10)
    found = rack_boards(cellar.hass)
    rack1, rack2 = found["racks"]["Rack 1"], found["racks"]["Rack 2"]
    assert [b["label"] for b in rack1["boards"]] == ["1A", "1B"]
    assert [b["rows"] for b in rack1["boards"]] == ["A-G", "H-N"]
    assert [b["label"] for b in rack2["boards"]] == ["Rack 2"], "one board: the rack's name"
    r2 = rack2["boards"][0]
    assert r2["delivery"] == "confirmed"
    assert isinstance(r2["last_confirmed_at"], str)
    assert set(r2) == set(CHIP_FIELDS) | {"id", "label", "name"}
    assert rack1["uncovered_rows"] == "" and rack1["uncovered_a"] == 0.0
    assert found["unplaced"] == []


def test_a_board_held_after_a_reflash_stays_on_its_rack_with_its_reservation():
    cellar = reflashed_1a()
    a = rack_boards(cellar.hass)["racks"]["Rack 1"]["boards"][0]
    assert a["label"] == "1A"
    assert a["delivery"] == "unknown"
    assert a["pending_reason"] == "topology_incomplete"
    assert a["held_outside"] is True
    assert a["reserved_a"] > 9


def test_mixed_firmware_shows_the_uncovered_rows():
    cellar = Cellar(boards=("1a", "r2"))
    add_older(cellar, "1b", "on")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()
    rack1 = rack_boards(cellar.hass)["racks"]["Rack 1"]
    assert [b["label"] for b in rack1["boards"]] == ["1A"]
    assert rack1["uncovered_rows"] == "H-N"
    assert rack1["uncovered_a"] > 4
    # The estimate says it is incomplete, and names the rack (the page
    # explains it under the current line).
    assert "Rack 1" in cellar.link.estimate()[1]


def test_a_rack_of_older_boards_is_one_chip():
    cellar = legacy_cellar()
    rack2 = rack_boards(cellar.hass)["racks"]["Rack 2"]
    assert [b["label"] for b in rack2["boards"]] == ["Rack 2"]
    assert rack2["boards"][0]["firmware"] == "older"
    assert rack2["boards"][0]["delivery"] in ("unconfirmed", "unknown")


def test_reading_it_repeatedly_sends_nothing():
    cellar = Cellar()
    cellar.owned_all()
    cellar.ticks(10)
    sent = len(cellar.sent)
    for _ in range(50):
        rack_boards(cellar.hass)
    assert len(cellar.sent) == sent
    assert cellar.link.ctrl.board_keys() == sorted(cellar.link.ctrl.board_keys())
    assert KEY["r2"] in cellar.link.ctrl.board_keys()


def test_no_link_no_boards():
    from test_board_link import Hass

    assert rack_boards(Hass()) == {"racks": {}, "unplaced": []}


# --- review of 09d111f, P2-3: labels stay with the board through faults


def labels(found, location="Rack 1"):
    return [b["label"] for b in found["racks"][location]["boards"]]


def test_1b_stays_1b_while_1a_is_suspect_after_a_reflash():
    cellar = reflashed_1a()
    found = rack_boards(cellar.hass)
    assert found["racks"]["Rack 1"]["uncovered_rows"] == "A-G", "1A's rows held apart"
    assert labels(found) == ["1A", "1B"]


def test_1b_stays_1b_while_1a_is_offline_or_forgotten():
    import asyncio

    from homeassistant.helpers import device_registry as dr

    from cellar_tracker.board_directory import async_forget_board

    cellar = Cellar()
    cellar.owned_all()
    cellar.set_state("1a", "unavailable")
    assert labels(rack_boards(cellar.hass)) == ["1A", "1B"]
    dr.async_get(cellar.hass).remove("dev_1a")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "remove"})
    cellar.hass.settle()
    assert asyncio.run(async_forget_board(cellar.hass, KEY["1a"]))
    cellar.hass.settle()
    assert labels(rack_boards(cellar.hass)) == ["1B"], "its rows uncovered keep the letter"


def test_overlapping_boards_get_labels_that_tell_them_apart():
    from cellar_tracker.board_link import board_chips

    def board(key, name, first_row, rows):
        return {"key": key, "name": name, "older": False, "rack": "Rack 1",
                "first_row": first_row, "rows": rows, "delivery": "confirmed"}  # fmt: skip

    inventory = {
        "boards": [
            board("mac:1", "winerack1aled", 0, "A-G"),
            board("mac:2", "spare-board", 0, "A-G"),
            board("mac:3", "winerack1bled", 7, "H-N"),
        ],
        "racks": [
            {
                "location": "Rack 1",
                "older": None,
                "uncovered_rows": "",
                "uncovered_starts": [],
                "uncovered_a": 0.0,
            },
        ],  # fmt: skip
    }
    found = labels(board_chips(inventory))
    assert len(set(found)) == 3, found
    assert found[2] == "1B"
    assert all(label.startswith("1A") for label in found[:2])


def test_overlapping_boards_with_the_same_name_stay_distinct():
    """Re-review of 58e9c4d, P3: a replacement flashed with the same node
    name before the old board was forgotten."""
    from cellar_tracker.board_link import board_chips

    def board(key, first_row, rows):
        return {"key": key, "name": "a", "older": False, "rack": "Rack 1",
                "first_row": first_row, "rows": rows, "delivery": "confirmed"}  # fmt: skip

    inventory = {
        "boards": [board("mac:1", 0, "A-G"), board("mac:2", 0, "A-G"), board("mac:3", 7, "H-N")],
        "racks": [
            {
                "location": "Rack 1",
                "older": None,
                "uncovered_rows": "",
                "uncovered_starts": [],
                "uncovered_a": 0.0,
            },
        ],  # fmt: skip
    }
    chips = board_chips(inventory)["racks"]["Rack 1"]["boards"]
    assert len({c["label"] for c in chips}) == 3, [c["label"] for c in chips]
    assert chips[2]["label"] == "1B", "no suffix without a collision"
    assert len({c["id"] for c in chips}) == 3
    again = board_chips(inventory)["racks"]["Rack 1"]["boards"]
    assert [c["id"] for c in again] == [c["id"] for c in chips], "stable"
    assert all("mac" not in c["id"] and ":" not in c["id"] for c in chips), "opaque"
