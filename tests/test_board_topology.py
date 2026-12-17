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
* Placement is trusted only from a report the boot-freshness tracker vouches
  for (``fresh``); any other report placing a board elsewhere leaves it
  "unverified" where it was trusted to be. A reporting board with no trusted
  placement is unplaced, and while one exists no rack settles as legacy.

Most tests below stand for a tracker that vouches for every report on show
(``classify`` here passes them all as fresh); the trusted-placement tests
call ``classify_as_seen`` with exactly what the tracker has established.
"""

from __future__ import annotations

import contextlib
from dataclasses import replace

import pytest

from cellar_tracker.board_report import Report, ReportError, format_report, parse_report
from cellar_tracker.board_topology import (
    Board,
    Known,
    RackShape,
    identity,
)
from cellar_tracker.board_topology import classify as classify_as_seen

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
        strand_ma=1300 if cols == 13 else 750,
        din_column=1 if cols == 13 else cols,
    )
    fields.update(kw)
    return format_report(Report(**fields))


def vouched(boards) -> dict[str, Report]:
    """Every readable report on show, as an established tracker would pass it."""
    out = {}
    for b in boards:
        with contextlib.suppress(ReportError):
            out[b.key] = parse_report(b.state or "")
    return out


def classify(boards, known, racks, **kw):
    boards = list(boards)
    return classify_as_seen(boards, known, racks, vouched(boards), **kw)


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
        device_id="dev-1b",
        strand_ma=1300,
        din_column=1,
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
    assert d.unplaced == {"1a"}
    assert d.racks["rack 1"].mode == "unknown", "it may be any rack's board"
    assert d.racks["rack 2"].mode == "unknown"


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


# --- unplaced boards: missing evidence is never evidence of legacy ------------


def test_first_start_with_every_entity_still_missing_is_unknown_everywhere():
    boards = [board(k, None, entity=False) for k in ("1a", "1b", "r2")]
    d = classify_as_seen(boards, {}, RACKS, {}, grace_over=False)
    assert d.unplaced == {"1a", "1b", "r2"}
    assert {r.mode for r in d.racks.values()} == {"unknown"}
    assert d.racks["rack 2"].unknown_rows == frozenset(range(7))
    assert not d.topology_complete
    assert not [i for i in d.issues if i.startswith("board_unplaced_")], "still starting"
    d = classify_as_seen(boards, {}, RACKS, {}, grace_over=True)
    assert {i for i in d.issues if i.startswith("board_unplaced_")} == {
        "board_unplaced_1a",
        "board_unplaced_1b",
        "board_unplaced_r2",
    }


def test_rack_2_reporting_without_a_trusted_placement_is_not_legacy():
    boards = [board("1a", A), board("1b", B), board("r2", R2)]
    fresh = vouched(boards[:2])  # rack 2's boot not established yet
    d = classify_as_seen(boards, {}, RACKS, fresh)
    assert d.boards["r2"].status == "unverified"
    assert d.unplaced == {"r2"}
    assert d.racks["rack 1"].mode == "confirmed"
    assert d.racks["rack 2"].mode == "unknown"
    assert "r2" not in d.known or d.known["r2"].location is None


@pytest.mark.parametrize("state", [report(location="Rack 9"), "v9|nonsense"])
def test_a_first_report_that_places_nothing_leaves_the_board_unplaced(state):
    d = classify([board("1a", A), board("1b", B), board("r2", state)], {}, RACKS)
    assert d.unplaced == {"r2"}
    assert d.racks["rack 2"].mode == "unknown"


def test_genuinely_legacy_boards_still_settle_as_before():
    old = [board(k, None, firmware="0.0.47", entity=False) for k in ("1a", "1b", "r2")]
    d = classify_as_seen(old, {}, RACKS, {})
    assert d.unplaced == frozenset()
    assert {r.mode for r in d.racks.values()} == {"legacy"}
    assert d.topology_complete


# --- trusted placement --------------------------------------------------------


def trusted_installation():
    boards = healthy()
    return classify_as_seen(boards, {}, RACKS, vouched(boards))


def test_a_delayed_report_claiming_another_rack_keeps_the_trusted_placement():
    first = trusted_installation()
    stray = report(first=7)  # Rack 1 H-N, e.g. a delayed report from another boot
    boards = [board("1a", A), board("1b", B), board("r2", stray)]
    fresh = vouched(healthy())  # the tracker has established nothing newer
    d = classify_as_seen(boards, first.known, RACKS, fresh)
    assert d.boards["r2"].status == "unverified"
    assert d.boards["r2"].location == "rack 2"
    assert d.known["r2"] == replace(first.known["r2"], suspect=True), (
        "storage keeps the trusted placement, in doubt"
    )
    assert d.racks["rack 1"].mode == "confirmed", "no overlap from an unproven report"
    assert d.racks["rack 2"].mode == "unknown", "never legacy"
    assert "rack_rows_overlap_rack_1" not in d.issues
    reloaded = classify_as_seen([board("1a", A), board("1b", B)], d.known, RACKS, {})
    assert reloaded.boards["r2"].status == "missing"
    assert reloaded.boards["r2"].location == "rack 2"


def test_a_wrong_dimensions_report_naming_another_rack_keeps_the_original():
    first = trusted_installation()
    odd = report(location="Rack 1", rack_rows=14, cols=12)
    boards = [board("1a", A), board("1b", B), board("r2", odd)]
    d = classify(boards, first.known, RACKS)
    assert d.boards["r2"].status == "wrong_dimensions"
    assert (d.boards["r2"].location, d.boards["r2"].rows) == ("rack 2", frozenset(range(7)))
    assert d.racks["rack 2"].mode == "unknown"
    assert d.racks["rack 2"].boards == ("r2",)
    issue = d.issues["board_wrong_dimensions_r2"]
    assert (issue["location"], issue["shape"], issue["expected"]) == (
        "Rack 1",
        "14 x 12",
        "14 x 13",
    )
    assert d.known["r2"] == replace(first.known["r2"], suspect=True)


def test_a_relocation_commits_once_the_tracker_vouches_for_it():
    first = trusted_installation()
    moved = report(location="Rack 2", rack_rows=7, cols=7, first=0)
    boards = [board("1a", A), board("1b", B), board("r2", moved)]
    d = classify_as_seen(boards, first.known, RACKS, vouched(boards))
    assert d.boards["r2"].status == "reporting"
    assert d.known["r2"] == first.known["r2"]  # same placement, nothing moved
    relocated = report(location="Rack 1", first=7)
    boards = [board("1a", A), board("r2", relocated)]
    d = classify_as_seen(boards, first.known, RACKS, {"r2": vouched(boards)["r2"]})
    assert d.boards["r2"].status == "reporting"
    assert d.known["r2"].location == "rack 1" and d.known["r2"].first_row == 7
    assert d.boards["1b"].status == "missing"
    assert "rack_rows_overlap_rack_1" in d.issues, "1B's trusted rows are still 1B's"


def test_a_fresh_report_the_racks_option_rejects_moves_nothing():
    first = trusted_installation()
    odd = report(location="Rack 9")
    boards = [board("1a", A), board("1b", B), board("r2", odd)]
    d = classify_as_seen(boards, first.known, RACKS, vouched(boards))
    assert d.known["r2"] == replace(first.known["r2"], suspect=True)
    assert d.boards["r2"].status == "unknown_location"


# --- firmware evidence --------------------------------------------------------


@pytest.mark.parametrize("version", ["0.0.48-dev", "garbage", "", None])
def test_an_unreadable_version_never_downgrades_a_reporting_board(version):
    first = trusted_installation()
    boards = [board("1a", A), board("1b", None, firmware=version, entity=False), board("r2", R2)]
    d = classify(boards, first.known, RACKS)
    assert d.boards["1b"].status == "unavailable"
    assert d.known["1b"] == first.known["1b"]
    assert d.racks["rack 1"].mode == "unknown"


def test_an_unreadable_version_on_a_new_board_is_not_legacy_either():
    d = classify([board("x", None, firmware="0.0.48-dev", entity=False)], {}, RACKS)
    assert d.boards["x"].capability == "reporting"
    assert d.unplaced == {"x"}


# --- identity migration -------------------------------------------------------


def test_a_device_that_gains_a_mac_keeps_its_record():
    first = trusted_installation()
    known = dict(first.known)
    record = known.pop("1b")
    known["device:dev-1b"] = Known(**{**record.__dict__, "key": "device:dev-1b"})
    mac = identity("dev-1b", {("mac", "AA:00:00:00:00:1B")})
    gained = Board(mac, "dev-1b", "1b", "0.0.48", "sensor.x", False, "unavailable")
    d = classify_as_seen([board("1a", A), gained, board("r2", R2)], known, RACKS, {})
    assert "device:dev-1b" not in d.known and "device:dev-1b" not in d.boards
    assert d.known[mac].first_row == 7
    assert d.boards[mac].rows == frozenset(range(7, 14))
    assert not [i for i in d.issues if "overlap" in i or "missing" in i]


def test_records_are_not_merged_by_name_or_rows():
    first = trusted_installation()
    stranger = Board("mac:ff", "dev-other", "1b", "0.0.48", "sensor.y", False, "unavailable")
    d = classify_as_seen([board("1a", A), stranger, board("r2", R2)], first.known, RACKS, {})
    assert d.boards["1b"].status == "missing"
    assert d.boards["mac:ff"].status == "unavailable"


# --- trusted placements the racks option no longer accepts (re-review P1) -------

STALE_CASES = [
    pytest.param(
        [RackShape("Rack 1", 14, 13), RackShape("Cellar", 7, 7)], "r2", id="rack 2 renamed"
    ),
    pytest.param([RackShape("Rack 1", 14, 13)], "r2", id="rack 2 removed"),
    pytest.param(
        [RackShape("Rack 1", 12, 13), RackShape("Rack 2", 7, 7)], "1b", id="rack 1 smaller"
    ),
]


@pytest.mark.parametrize(("racks", "stale"), STALE_CASES)
def test_a_placement_the_racks_option_no_longer_accepts_is_unplaced(racks, stale):
    first = trusted_installation()
    d = classify(healthy(), first.known, racks)
    assert stale in d.unplaced, "held at a board's maximum on its own"
    assert d.boards[stale].status != "reporting"
    assert (d.boards[stale].location, d.boards[stale].rows) == (None, frozenset())
    assert not d.topology_complete
    assert "legacy" not in {r.mode for r in d.racks.values()}
    assert replace(d.known[stale], suspect=False) == first.known[stale], (
        "history kept for diagnostics"
    )


@pytest.mark.parametrize(("racks", "stale"), STALE_CASES)
def test_a_missing_board_with_an_obsolete_placement_is_unplaced(racks, stale):
    first = trusted_installation()
    present = [b for b in healthy() if b.key != stale]
    d = classify(present, first.known, racks)
    assert d.boards[stale].status == "missing"
    assert stale in d.unplaced
    assert not d.topology_complete
    assert f"board_missing_{stale}" in d.issues


def test_putting_the_racks_option_back_restores_the_placement():
    first = trusted_installation()
    renamed = [RackShape("Rack 1", 14, 13), RackShape("Cellar", 7, 7)]
    classify(healthy(), first.known, renamed)
    d = classify(healthy(), first.known, RACKS)
    assert d.unplaced == frozenset() and d.topology_complete


# --- identity: only device: -> mac: is a migration (re-review P2) -----------------


def test_a_new_mac_on_the_same_device_is_a_different_board():
    first = trusted_installation()
    old = first.known["1b"]
    known = {k: v for k, v in first.known.items() if k != "1b"}
    known["mac:aa"] = Known(**{**old.__dict__, "key": "mac:aa"})  # device dev-1b
    replacement = Board("mac:bb", "dev-1b", "1b", "0.0.48", "sensor.x", False, B)
    d = classify_as_seen([board("1a", A), replacement, board("r2", R2)], known, RACKS, {})
    assert d.boards["mac:aa"].status == "missing", "kept until forgotten"
    assert d.boards["mac:bb"].status == "unverified"
    assert "mac:bb" in d.unplaced, "trust is not inherited"
    assert not d.topology_complete


# --- the strand limit and feed column (h field, stage 4A review) -------------


def test_a_fresh_report_makes_its_strand_limit_and_feed_column_trusted():
    d = classify(healthy(), {}, RACKS)
    assert (d.known["r2"].strand_ma, d.known["r2"].din_column) == (750, 7)
    assert (d.boards["r2"].strand_ma, d.boards["r2"].din_column) == (750, 7)
    assert (d.boards["1a"].strand_ma, d.boards["1a"].din_column) == (1300, 1)


def test_a_report_with_other_limits_is_unverified_until_vouched_for():
    """A raised strand limit (or another feed end) is trusted only from a
    fresh report: a delayed report may speak of an earlier boot."""
    first = trusted_installation()
    raised = report(location="Rack 2", rack_rows=7, cols=7, strand_ma=900)
    boards = [board("1a", A), board("1b", B), board("r2", raised)]
    d = classify_as_seen(boards, first.known, RACKS, vouched(healthy()))
    assert d.boards["r2"].status == "unverified"
    assert d.boards["r2"].strand_ma == 750, "the trusted limit stands"
    d = classify_as_seen(boards, first.known, RACKS, vouched(boards))
    assert d.boards["r2"].status == "reporting"
    assert d.known["r2"].strand_ma == 900


def test_a_record_from_before_the_h_field_has_no_trusted_limits():
    from dataclasses import replace

    first = trusted_installation()
    old = {k: replace(v, strand_ma=None, din_column=None) for k, v in first.known.items()}
    d = classify_as_seen(healthy(), old, RACKS, {})
    assert d.boards["r2"].status == "unverified", "its report says more than is trusted"
    assert d.boards["r2"].strand_ma is None and d.boards["r2"].din_column is None
