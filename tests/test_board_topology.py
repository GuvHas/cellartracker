"""Which physical boards exist, what each can report, and where it sits (0.0.48).

Phase 3 of confirmed board state: discovery, identity, topology and
lifecycle, before any power decision uses it. board_topology.classify is pure:
it takes what Home Assistant's registries and states say about each board,
the last-known record of every board ever seen, and the LED racks option, and
says per board what it is (reporting, legacy, unavailable, disabled, invalid,
missing, unknown Location, wrong dimensions) and per rack which rows are
confirmed-capable, unknown or legacy, with the Repairs issues that follow.

The rules (docs/board-protocol.md, section 8.4):

* A board is identified by its MAC address when the device has one, else by
  its device id: renaming the device or its entities changes nothing.
* Reporting capability is evidence-based and never silently downgraded: a
  board is legacy only while it itself reports firmware older than 0.0.48 and
  has no Display state entity. A reporting board that goes quiet, is
  disabled or disappears is unknown - reserved at its maximum - never legacy.
* The last-known topology of every board survives restarts and removal; a
  board removed from Home Assistant stays "missing" (its rows unknown) until
  it is forgotten on purpose.
"""

from __future__ import annotations

import pytest

from cellar_tracker.board_report import Report, format_report
from cellar_tracker.board_topology import (
    Board,
    Known,
    RackShape,
    classify,
    identity,
)

RACKS = [RackShape("Rack 1", 14, 13), RackShape("Rack 2", 7, 7)]


def report(location="Rack 1", first=0, rows=7, rack_rows=14, cols=13, **kw) -> str:
    fields = dict(
        location=location,
        first_row=first,
        row_count=rows,
        rack_rows=rack_rows,
        cols=cols,
        boot=0x8FA21C04,
        counter=1,
        pseq=0,
        lseq=0,
        picture=0xB78AB558,
        level=100,
        locate=100,
        ambient=(255, 140, 40),
        manual=False,
    )
    fields.update(kw)
    return format_report(Report(**fields))


def board(key, state=None, firmware="0.0.48", entity=True, disabled=False, name=None):
    return Board(
        key=key,
        device_id=f"dev-{key}",
        name=name or key,
        firmware=firmware,
        entity_id=f"sensor.{key}_display_state" if entity else None,
        disabled=disabled,
        state=state,
    )


A = report(first=0)
B = report(first=7)
R2 = report(location="Rack 2", rack_rows=7, cols=7)
ALL = {"1a": A, "1b": B, "r2": R2}


def healthy():
    return [board(k, s) for k, s in ALL.items()]


# --- identity ---------------------------------------------------------------


def test_a_board_is_known_by_its_mac_not_its_name():
    assert identity("abc", {("mac", "AA:BB:CC:DD:EE:FF")}) == "mac:aa:bb:cc:dd:ee:ff"
    assert identity("abc", set()) == "device:abc"
    assert identity("abc", {("other", "x")}) == "device:abc"


# --- the healthy installation ------------------------------------------------


def test_three_reporting_boards_cover_both_racks():
    d = classify(healthy(), {}, RACKS)
    assert {k: s.status for k, s in d.boards.items()} == {
        "1a": "reporting",
        "1b": "reporting",
        "r2": "reporting",
    }
    assert d.racks["rack 1"].unknown_rows == frozenset()
    assert d.racks["rack 1"].mode == "confirmed"
    assert d.racks["rack 2"].mode == "confirmed"
    assert d.issues == {}


def test_reporting_boards_are_remembered_with_their_rows():
    d = classify(healthy(), {}, RACKS)
    assert d.known["1b"] == Known(
        key="1b",
        name="1b",
        capability="reporting",
        location="rack 1",
        first_row=7,
        row_count=7,
        rack_rows=14,
        cols=13,
    )


# --- legacy vs unavailable ---------------------------------------------------


def test_a_board_on_old_firmware_is_legacy_and_its_rack_settles_as_before():
    boards = [board(k, None, firmware="0.0.47", entity=False) for k in ("1a", "1b")]
    d = classify(boards + [board("r2", R2)], {}, RACKS)
    assert d.boards["1a"].status == "legacy"
    assert d.racks["rack 1"].mode == "legacy"
    assert d.racks["rack 2"].mode == "confirmed"


def test_a_reporting_board_that_goes_quiet_is_unavailable_not_legacy():
    first = classify(healthy(), {}, RACKS)
    quiet = [board("1a", A), board("1b", "unavailable"), board("r2", R2)]
    d = classify(quiet, first.known, RACKS)
    assert d.boards["1b"].status == "unavailable"
    assert d.racks["rack 1"].mode == "unknown"
    assert d.racks["rack 1"].unknown_rows == frozenset(range(7, 14))
    assert d.known["1b"] == first.known["1b"], "last-known rows kept"


def test_new_firmware_without_its_entity_yet_is_unavailable():
    d = classify([board("1a", None, firmware="0.0.48", entity=False)], {}, RACKS)
    assert d.boards["1a"].status == "unavailable"
    assert d.boards["1a"].capability == "reporting"


def test_a_known_reporting_board_with_unknown_firmware_stays_reporting():
    first = classify(healthy(), {}, RACKS)
    d = classify([board("1b", None, firmware=None, entity=False)], first.known, RACKS)
    assert d.boards["1b"].status == "unavailable"


def test_a_board_reflashed_to_old_firmware_is_legacy_again():
    """The board itself says so: explicit evidence, not an absence."""
    first = classify(healthy(), {}, RACKS)
    d = classify([board("1b", None, firmware="0.0.47", entity=False)], first.known, RACKS)
    assert d.boards["1b"].status == "legacy"
    assert d.known["1b"].capability == "legacy"


# --- 1B removed or disabled while 1A stays online ----------------------------


@pytest.mark.parametrize(
    "half",
    [
        pytest.param(None, id="1B removed from Home Assistant"),
        pytest.param(board("1b", B, disabled=True), id="1B Display state disabled"),
        pytest.param(board("1b", "unavailable"), id="1B offline"),
    ],
)
def test_rack_1_keeps_the_missing_halfs_rows_unknown(half):
    first = classify(healthy(), {}, RACKS)
    boards = [board("1a", A), board("r2", R2)] + ([half] if half else [])
    d = classify(boards, first.known, RACKS)
    rack = d.racks["rack 1"]
    assert rack.mode == "unknown", "never silently back to legacy settlement"
    assert rack.unknown_rows == frozenset(range(7, 14))
    assert rack.confirmed_rows == frozenset(range(7))
    assert d.boards["1a"].status == "reporting"
    assert "1b" in d.boards and d.boards["1b"].status in ("missing", "disabled", "unavailable")


def test_a_removed_board_raises_an_issue_until_forgotten():
    first = classify(healthy(), {}, RACKS)
    d = classify([board("1a", A), board("r2", R2)], first.known, RACKS)
    assert "board_missing_1b" in d.issues
    known = {k: v for k, v in d.known.items() if k != "1b"}  # forget_board
    d = classify([board("1a", A), board("r2", R2)], known, RACKS)
    assert "board_missing_1b" not in d.issues
    assert d.racks["rack 1"].unknown_rows == frozenset(range(7, 14)), "rows still unclaimed"
    assert "rack_rows_missing_rack_1" in d.issues


def test_a_disabled_display_state_raises_an_issue_that_clears():
    d = classify([board("1a", A, disabled=True), board("1b", B), board("r2", R2)], {}, RACKS)
    assert d.boards["1a"].status == "disabled"
    assert "board_reporting_disabled_1a" in d.issues
    assert classify(healthy(), d.known, RACKS).issues == {}


# --- topology checks ----------------------------------------------------------


def test_overlapping_rows_are_reported_and_unknown():
    clash = report(first=5)  # rows F-L overlap 1A's F, G
    d = classify([board("1a", A), board("1b", clash), board("r2", R2)], {}, RACKS)
    assert "rack_rows_overlap_rack_1" in d.issues
    assert {5, 6} <= d.racks["rack 1"].unknown_rows
    assert d.racks["rack 1"].mode == "unknown"


def test_two_boards_claiming_the_same_rows_are_duplicates():
    d = classify([board("1a", A), board("1x", A), board("1b", B)], {}, RACKS)
    assert "rack_rows_overlap_rack_1" in d.issues
    assert d.issues["rack_rows_overlap_rack_1"]["rows"] == "A-G"


def test_rows_no_board_claims_are_missing():
    d = classify([board("1a", A), board("r2", R2)], {}, RACKS)
    assert d.issues["rack_rows_missing_rack_1"]["rows"] == "H-N"
    assert d.racks["rack 1"].unknown_rows == frozenset(range(7, 14))


def test_a_location_the_led_racks_option_does_not_name():
    d = classify([board("x", report(location="Rack 9"))], {}, RACKS)
    assert d.boards["x"].status == "unknown_location"
    assert "board_unknown_location_x" in d.issues


def test_locations_match_like_the_led_racks_option():
    d = classify([board("r2", report(location="rack  2", rack_rows=7, cols=7))], {}, RACKS)
    assert d.boards["r2"].status == "reporting"


def test_dimensions_that_disagree_with_the_led_racks_option():
    d = classify([board("r2", report(location="Rack 2", rack_rows=7, cols=8))], {}, RACKS)
    assert d.boards["r2"].status == "wrong_dimensions"
    assert "board_wrong_dimensions_r2" in d.issues
    assert d.racks["rack 2"].unknown_rows == frozenset(range(7))


def test_an_invalid_report_is_unknown_with_an_issue():
    d = classify([board("r2", "v9|nonsense")], {}, RACKS)
    assert d.boards["r2"].status == "invalid"
    assert d.boards["r2"].reason == "fields"
    assert "board_invalid_report_r2" in d.issues


def test_a_board_that_moves_rows_is_remembered_where_it_is_now():
    first = classify(healthy(), {}, RACKS)
    moved = [board("1a", B), board("1b", A), board("r2", R2)]  # halves swapped
    d = classify(moved, first.known, RACKS)
    assert d.issues == {}
    assert d.known["1a"].first_row == 7


def test_classification_is_independent_per_board():
    d = classify([board("1a", A), board("1b", "unavailable"), board("r2", "v9")], {}, RACKS)
    assert [d.boards[k].status for k in ("1a", "1b", "r2")] == [
        "reporting",
        "unavailable",
        "invalid",
    ]


BOARD_PLACEHOLDERS = {"name", "location", "shape", "expected", "reason", "rows"}


def test_every_board_issue_names_all_its_placeholders():
    first = classify(healthy(), {}, RACKS)
    d = classify(
        [
            board("1a", A, disabled=True),
            board("r2", report(location="Rack 2", rack_rows=7, cols=8)),
            board("x", report(location="Rack 9")),
            board("y", "v9|nonsense"),
        ],
        first.known,
        RACKS,
    )
    kinds = {i.rsplit("_", 1)[0] for i in d.issues if i.startswith("board_")}
    assert kinds == {
        "board_reporting_disabled",
        "board_wrong_dimensions",
        "board_unknown_location",
        "board_invalid_report",
        "board_missing",
    }
    for issue_id, placeholders in d.issues.items():
        if issue_id.startswith("board_"):
            assert set(placeholders) == BOARD_PLACEHOLDERS, issue_id
    wrong = d.issues["board_wrong_dimensions_r2"]
    assert (wrong["location"], wrong["shape"], wrong["expected"]) == ("Rack 2", "7 x 8", "7 x 7")
    missing = d.issues["board_missing_1b"]
    assert (missing["location"], missing["rows"]) == ("Rack 1", "H-N")
    assert d.issues["board_invalid_report_y"]["reason"] == "fields"
