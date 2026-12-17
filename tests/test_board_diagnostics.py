"""Stage 5: the boards section of the diagnostics download.

docs/board-protocol.md 8.7 section 4 (Gustav 22:42Z, P2 privacy): built by an
explicit allowlist, rack names and board identifiers replaced by consistent
aliases, reports exported as decoded fields without the Location, and no
MAC, device id, entity id or Location anywhere - checked by searching the
whole serialized download.
"""

from __future__ import annotations

import json

from test_board_directory import KEY, MACS
from test_board_link import Cellar, add_older, legacy_cellar, reflashed_1a

from cellar_tracker.board_power import Want
from cellar_tracker.board_protocol import Levels
from cellar_tracker.diagnostics import BOARD_FIELDS, board_diagnostics

AMBER = (255, 140, 40)


def forbidden(cellar) -> list[str]:
    """Everything that must not appear, in every spelling."""
    words = ["Rack 1", "Rack 2", "rack 1", "rack 2", "Rack", "winerack", "dev_", "sensor."]
    for mac in MACS.values():
        plain = mac.replace(":", "")
        words += [mac, mac.lower(), plain, plain.lower(), mac.replace(":", "-").lower()]
    words += list(KEY.values())
    registry = cellar.hass.device_registry
    words += [device_id for device_id in registry.devices]
    return words


def leaks(cellar, found) -> list[str]:
    text = json.dumps(found, default=str)
    return [w for w in forbidden(cellar) if w in text]


def test_healthy_boards_are_listed_under_aliases_with_decoded_reports():
    cellar = Cellar()
    cellar.owned_all()
    cellar.link.want("Rack 2", Want("U" * 7 + "." * 42, None, Levels(50, 100, AMBER)))
    cellar.ticks(10)
    found = board_diagnostics(cellar.hass)
    assert [b["board"] for b in found["boards"]] == ["board_1", "board_2", "board_3"]
    assert {b["rack"] for b in found["boards"]} == {"rack_1", "rack_2"}
    assert [r["rack"] for r in found["racks"]] == ["rack_1", "rack_2"]
    confirmed = [b for b in found["boards"] if b["delivery"] == "confirmed"]
    assert len(confirmed) == 1 and confirmed[0]["rows"] == "A-G"
    report = confirmed[0]["report"]
    assert report["cols"] == 7 and report["strand_ma"] == 750
    assert report["level"] == 50
    assert "location" not in report
    assert found["budget_a"] == 14.0
    assert leaks(cellar, found) == []


def test_the_aliases_are_consistent_within_one_download():
    cellar = Cellar()
    cellar.owned_all()
    cellar.set_state("1a", "v1|garbage")
    found = board_diagnostics(cellar.hass)
    assert set(found["uncertain_racks"]) <= {"rack_1", "rack_2"}
    assert leaks(cellar, found) == []


def test_suspect_older_and_mixed_boards_leak_nothing():
    for cellar in (reflashed_1a(), legacy_cellar()):
        found = board_diagnostics(cellar.hass)
        assert leaks(cellar, found) == [], found
    cellar = Cellar(boards=("1a", "r2"))
    add_older(cellar, "1b", "on")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.owned_all()
    found = board_diagnostics(cellar.hass)
    rack1 = found["racks"][0]
    assert rack1["uncovered_rows"] == "H-N"
    assert leaks(cellar, found) == []


def test_a_board_report_never_carries_its_location_even_when_unplaced():
    cellar = reflashed_1a()
    found = board_diagnostics(cellar.hass)
    for board in found["boards"]:
        assert set(board) <= set(BOARD_FIELDS) | {"board", "rack", "report"}
        if board["report"] is not None:
            assert "location" not in board["report"]


def test_no_link_no_boards_section():
    from test_board_link import Hass

    assert board_diagnostics(Hass()) is None


def test_the_full_download_includes_the_boards_section():
    import asyncio

    from conftest import ConfigEntry

    from cellar_tracker.diagnostics import async_get_config_entry_diagnostics

    cellar = legacy_cellar()

    class _Coordinator:
        racks = ()
        data = None
        currency = "SEK"
        last_update_success = True
        update_interval = scan_interval = "6:00:00"
        last_success = None
        serving_cached_data = False
        consecutive_backoffs = 0
        last_error = None

    entry = ConfigEntry(entry_id="a", title="me", data={}, options={"racks": "Rack 1: 14x13"})
    entry.runtime_data = _Coordinator()
    found = asyncio.run(async_get_config_entry_diagnostics(cellar.hass, entry))
    assert found["boards"]["racks"]
    assert leaks(cellar, found["boards"]) == []
