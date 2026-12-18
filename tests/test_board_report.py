"""The Display state report a board publishes, and its picture fingerprint.

0.0.48: each board reports what it holds and the last sequenced commands it
accepted (the design doc's "Report protocol"). The integration decodes the
report and computes the same fingerprint from what it sent; the boards
compute it in C++ (tests/cpp/test_board_report.cpp), against the same
vectors in tests/board_report_vectors.txt.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cellar_tracker.board_report import (
    BOOT_PICTURE,
    Report,
    ReportError,
    fingerprint,
    fingerprint_text,
    format_report,
    locate_colour,
    parse_report,
)

VECTORS = Path(__file__).with_name("board_report_vectors.txt")
GRID = "RUUPANW" * 7
DEFAULT_LOCATE = (150, 120, 0)


def vectors() -> list[tuple[str, int]]:
    out = []
    for line in VECTORS.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        text, crc = line.split("\t")
        out.append((text, int(crc, 16)))
    return out


def test_the_vectors_are_crc32_iso_hdlc():
    assert ("123456789", 0xCBF43926) in vectors()


@pytest.mark.parametrize(("text", "crc"), vectors())
def test_the_fingerprint_is_the_crc_of_its_text(text, crc):
    from cellar_tracker.board_report import crc32

    assert crc32(text) == crc


def test_fingerprint_text_of_a_picture_without_locator():
    assert fingerprint_text(GRID.lower(), None) == f"{GRID}|-|0.0.0|0"


def test_fingerprint_text_of_the_empty_boot_picture():
    assert fingerprint_text(BOOT_PICTURE, None) == "-|-|0.0.0|0"
    assert fingerprint(BOOT_PICTURE, None) != fingerprint("." * 49, None)


def test_fingerprint_text_of_a_locator_names_its_bin_colour_and_command():
    text = fingerprint_text(GRID, ("c5", (255, 255, 255), 7, 42))
    assert text == f"{GRID}|C5|255.255.255|7.42"


def test_a_legacy_locator_is_identified_by_0():
    assert fingerprint_text(GRID, ("C5", (150, 120, 0), 0, 0)) == f"{GRID}|C5|150.120.0|0"


def test_the_same_bin_located_by_another_command_differs():
    first = fingerprint(GRID, ("C5", (150, 120, 0), 7, 41))
    again = fingerprint(GRID, ("C5", (150, 120, 0), 7, 42))
    assert first != again


def test_the_same_number_in_another_session_is_another_locator():
    """Numbers restart every session (5.5): the session is in the identity."""
    first = fingerprint(GRID, ("C5", (150, 120, 0), 7, 41))
    again = fingerprint(GRID, ("C5", (150, 120, 0), 8, 41))
    assert first != again


def test_locate_colour_matches_the_boards():
    """The firmware's locate_colour: 0,0,0 is the configured colour, every
    channel clamped to 0-255."""
    assert locate_colour((0, 0, 0), DEFAULT_LOCATE) == DEFAULT_LOCATE
    assert locate_colour((300, -1, 40), DEFAULT_LOCATE) == (255, 0, 40)
    assert locate_colour((0, 0, 1), DEFAULT_LOCATE) == (0, 0, 1)


REPORT = (
    "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e3.1849302211"
    "|h1300.1"
)


def test_a_report_decodes():
    r = parse_report(REPORT)
    assert r == Report(
        location="Rack 1",
        first_row=0,
        row_count=7,
        rack_rows=14,
        cols=13,
        boot=0x8FA21C04,
        counter=184,
        pseq=41,
        lseq=9,
        picture=0x3F9A21C0,
        level=50,
        locate=70,
        ambient=(255, 140, 40),
        manual=False,
        legacy=0,
        refused=0,
        probe=0,
        session=3,
        session_nonce=1849302211,
        strand_ma=1300,
        din_column=1,
    )


def test_a_report_round_trips():
    assert format_report(parse_report(REPORT)) == REPORT


@pytest.mark.parametrize(
    ("text", "why"),
    [
        (
            "v2|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "version",
        ),
        ("v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40", "fields"),
        (
            "v1||0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "location",
        ),
        (
            "v1|" + "x" * 33 + "|0.7.14.13|b8fa21c04|s1|c0.0|p00000000|l50.70.1.1.1|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "location",
        ),
        (
            "v1|Rack 1|0.0.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "rows",
        ),
        (
            "v1|Rack 1|10.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "rows",
        ),
        (
            "v1|Rack 1|0.7.14.0|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "rows",
        ),
        (
            "v1|Rack 1|0.7.14.13|bzzzz|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "boot",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s-1|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "counter",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "sequence",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c|l50.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "picture",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l0.70.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "levels",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.101.255.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "levels",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.256.140.40|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "levels",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.0.0.0|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "levels",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m2|x0.0|q0|e1.1"
            "|h1300.1",
            "manual",
        ),
        ("", "fields"),
        (None, "fields"),
        (
            "v1|Rack 1|0.7.14.13|b00000000|s1|c0.0|p00000000|l50.70.1.1.1|m0|x0.0|q0|e1.1|h1300.1",
            "boot",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s1|c2147483648.0|p00000000|l50.70.1.1.1|m0|x0.0|q0|e1.1"
            "|h1300.1",
            "sequence",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s1|c0.0|p00000000|l50.70.1.1.1|m0|x0|q0|e1.1|h1300.1",
            "unsequenced",
        ),
        (
            "v1|Rack 1|0.7.14.13|b8fa21c04|s1|c0.0|p00000000|l50.70.1.1.1|m0|y0.0|q0|e1.1|h1300.1",
            "unsequenced",
        ),
    ],
)
def test_a_bad_report_is_refused_with_its_reason(text, why):
    with pytest.raises(ReportError) as caught:
        parse_report(text)
    assert caught.value.reason == why


def test_a_location_with_a_delimiter_cannot_be_formatted():
    r = parse_report(REPORT)
    from dataclasses import replace

    with pytest.raises(ReportError):
        format_report(replace(r, location="Rack|1"))


def test_a_report_counts_unsequenced_and_refused_commands():
    """x<legacy>.<refused>: unsequenced actions the board took this boot, and
    sequenced ones it refused (wrong boot, bad content) - so a board an old
    blueprint is still painting can never look confirmed."""
    r = parse_report(REPORT.replace("|x0.0", "|x3.12"))
    assert (r.legacy, r.refused) == (3, 12)
    assert format_report(r).endswith("|m0|x3.12|q0|e3.1849302211|h1300.1")


def test_a_report_echoes_the_last_probe_challenge():
    r = parse_report(REPORT.replace("|q0|", "|q2147483647|"))
    assert r.probe == 2147483647
    assert "|q2147483647|" in format_report(r)


@pytest.mark.parametrize("bad", ["|q", "|q-1", "|q2147483648", "|z1"])
def test_a_bad_probe_echo_is_refused(bad):
    with pytest.raises(ReportError) as caught:
        parse_report(REPORT.replace("|q0|", bad + "|"))
    assert caught.value.reason == "probe"


def test_a_report_names_the_session_and_the_nonce_that_opened_it():
    r = parse_report(REPORT)
    assert (r.session, r.session_nonce) == (3, 1849302211)
    first = parse_report(REPORT.replace("|e3.1849302211", "|e0.0"))
    assert (first.session, first.session_nonce) == (0, 0)


@pytest.mark.parametrize(
    "bad",
    ["|e", "|e3", "|e0.5", "|e3.0", "|e4294967296.1", "|e3.2147483648", "|e-1.1", "|f3.1"],
)
def test_a_bad_session_is_refused(bad):
    with pytest.raises(ReportError) as caught:
        parse_report(REPORT.replace("|e3.1849302211", bad))
    assert caught.value.reason == "session"


def test_a_twelve_field_report_is_refused():
    """0.0.48 before the h field: never trusted (it cannot say its limits)."""
    with pytest.raises(ReportError) as caught:
        parse_report(REPORT.replace("|h1300.1", ""))
    assert caught.value.reason == "fields"


def test_a_report_carries_its_strand_limit_and_feed_column():
    """h<strand_max_current_ma>.<din_column>: what the board's firmware is
    configured with, so the integration never assumes either."""
    r = parse_report(REPORT.replace("|h1300.1", "|h1500.13"))
    assert (r.strand_ma, r.din_column) == (1500, 13)
    assert parse_report(REPORT.replace("|h1300.1", "|h74.1")).strand_ma == 74, "standing only"
    assert format_report(r).endswith("|e3.1849302211|h1500.13")


@pytest.mark.parametrize(
    "bad",
    ["|h", "|h1300", "|h0.1", "|h65536.1", "|h1300.0", "|h1300.14", "|h1300.1.2", "|g1300.1",
     "|h01300.1", "|h1300.-1",
     "|h73.1",  # below the row's standing current (74 LEDs at 1 mA)
     "|h1300.5"],  # DIN enters a row at either end: column 1 or 13
)  # fmt: skip
def test_a_bad_strand_limit_or_feed_column_is_refused(bad):
    with pytest.raises(ReportError) as caught:
        parse_report(REPORT.replace("|h1300.1", bad))
    assert caught.value.reason == "hardware"


def test_a_report_without_its_limits_cannot_be_formatted():
    from dataclasses import replace

    with pytest.raises(ReportError) as caught:
        format_report(replace(parse_report(REPORT), strand_ma=0))
    assert caught.value.reason == "hardware"


@pytest.mark.parametrize("location", ["Räck 1", "Rack\t1", "Rack\x7f"])
def test_a_location_is_printable_ascii(location):
    with pytest.raises(ReportError) as caught:
        parse_report(REPORT.replace("Rack 1", location))
    assert caught.value.reason == "location"


def test_the_longest_report_fits_a_text_sensor():
    longest = (
        "v1|" + "~" * 32 + "|0.255.255.255|bffffffff|s4294967295"
        "|c2147483647.2147483647|pffffffff|l100.100.255.255.255|m1|x4294967295.4294967295"
        "|q2147483647|e4294967295.2147483647|h65535.255"
    )
    assert parse_report(longest).probe == 2147483647
    assert len(longest.encode()) == 197
    assert len(longest.encode()) <= 208  # bytes, as the boards' buffer


def test_reports_and_stored_records_share_one_hardware_rule():
    from cellar_tracker.board_report import hardware_ok

    assert hardware_ok(1300, 1, 13) and hardware_ok(750, 7, 7) and hardware_ok(40, 1, 7)
    for strand, din, cols in [(0, 1, 7), (1, 7, 7), (39, 7, 7), (65536, 1, 7), (750, 3, 7),
                              (750, 0, 7), (750, 8, 7), (True, 1, 7), (750.0, 1, 7)]:  # fmt: skip
        assert not hardware_ok(strand, din, cols), (strand, din, cols)
