"""Stage 5: board health on the dashboard (docs/board-protocol.md 8.7.5).

Gustav, 22:42Z: one compact chip per board on every rack card, readable
without colour (*1A ✓*, *Rack 2 · Waiting for power*); the line *Estimated
current · 11.8 / 14.0 A* against the effective budget, over it the full
value with the reason; tapping a chip shows its delivery, reservation, last
confirmation, retries and failure reason, with elapsed times worked out in
the page. Opening or refreshing the page sends nothing to any board.
"""

from __future__ import annotations

import json

from dashboard_js import check, equals, requires_node
from test_dashboard_redesign import loaded, page, status

pytestmark = requires_node

NOW = "2026-12-17T23:00:00+00:00"


def board(label, delivery="confirmed", reason=None, **extra):
    fields = {
        "id": "id-" + label.lower().replace(" ", "-"),
        "label": label,
        "name": "winerack" + label.lower() + "led",
        "firmware": "reporting",
        "rows": "A-G",
        "status": "reporting",
        "suspect": False,
        "held_outside": False,
        "delivery": delivery,
        "pending_reason": reason,
        "reserved_a": 0.52,
        "behind": delivery != "confirmed",
        "failing_since": None,
        "last_report_at": "2026-12-17T22:58:00+00:00",
        "last_confirmed_at": "2026-12-17T22:58:00+00:00",
        "last_failure_at": None,
        "last_failure_reason": None,
        "last_confirmation_ms": 180,
        "slowest_confirmation_ms": 900,
        "slow_confirmations": 0,
        "sent": 12,
        "retried": 0,
        "failed": 0,
        "timed_out": 0,
        "dropped": 0,
        "awaiting_since": None,
        "next_resend_at": None,
        "manual_delivery": None,
    }
    fields.update(extra)
    return fields


POWER = {
    "amps": 11.8,
    "budget": 14.0,
    "budget_configured": 14.0,
    "complete": True,
    "manual_racks": [],
    "limited_racks": [],
    "uncertain_racks": [],
    "unseen_a": 0.0,
}


def lighting(rack1_boards, rack2_boards, power=None, unplaced=()):
    return {
        "racks": [
            status(
                "Rack 1",
                "overview",
                lit_bins=3,
                boards=rack1_boards,
                uncovered_rows="",
                uncovered_a=0.0,
            ),
            status(
                "Rack 2",
                "overview",
                lit_bins=2,
                boards=rack2_boards,
                uncovered_rows="",
                uncovered_a=0.0,
            ),
        ],  # fmt: skip
        "power": power or POWER,
        "unplaced_boards": list(unplaced),
    }


def test_a_chip_reads_without_colour():
    page(
        equals("boardChipText(" + json.dumps(board("1A")) + ")", "1A ✓", "confirmed")
        + equals(
            "boardChipText(" + json.dumps(board("Rack 2", "pending", "power_budget")) + ")",
            "Rack 2 · Waiting for power",
            "waiting for power",
        )
        + equals(
            "boardChipText(" + json.dumps(board("1B", "offline")) + ")",
            "1B · Offline",
            "offline",
        )
        + equals(
            "boardChipText(" + json.dumps(board("1A", "unknown", "topology_incomplete")) + ")",
            "1A · Placement not confirmed",
            "held after a reflash",
        )
        + equals(
            "boardChipText(" + json.dumps(board("1A", "pending", "dispatch_failed")) + ")",
            "1A · Not reaching the board",
            "calls failing",
        )
        + equals(
            "boardChipText("
            + json.dumps(board("Rack 2", "unconfirmed", None, firmware="older"))
            + ")",
            "Rack 2 · Unconfirmed (older firmware)",
            "older rack",
        )
    )


def test_the_power_line_uses_the_effective_budget_and_never_clips():
    over = dict(POWER, amps=23.45, complete=False, uncertain_racks=["Rack 1"], unseen_a=9.1)
    page(
        equals(
            "powerLine(" + json.dumps(POWER) + ").text",
            "Estimated current · 11.8 / 14.0 A",
            "within the budget, complete",
        )
        + equals("powerLine(" + json.dumps(POWER) + ").lines", [], "nothing to explain")
        + equals(
            "powerLine(" + json.dumps(over) + ").text",
            "Reserved current · 23.5 / 14.0 A",
            "the full value over the budget, called a reservation",
        )
        + check("powerLine(" + json.dumps(over) + ").over === true", "marked over")
        + equals(
            "powerLine(" + json.dumps(over) + ").lines[0]",
            "Brighter changes are paused until sufficient power is available.",
            "what it means",
        )
        + equals(
            "powerLine("
            + json.dumps(dict(POWER, complete=False, uncertain_racks=["Rack 1"]))
            + ").text",
            "Reserved current · 11.8 / 14.0 A",
            "an incomplete estimate is a reservation too",
        )  # fmt: skip
        + equals(
            "powerLine(" + json.dumps(dict(POWER, budget=9.5)) + ").text",
            "Reserved current · 11.8 / 9.5 A",
            "the effective budget, whatever is configured",
        )
    )


# --- review of 09d111f, P3-2: the actual contributing factors


def factors(power, racks, unplaced=()):
    return (
        f"powerLine({json.dumps(power)}, {json.dumps(racks)}, {json.dumps(list(unplaced))}).lines"
    )


def rack(location, boards, uncovered="", uncovered_a=0.0, state="overview"):
    return status(location, state, boards=boards, uncovered_rows=uncovered,
                  uncovered_a=uncovered_a)  # fmt: skip


def test_gustavs_screenshot_explains_its_own_factors():
    over = dict(POWER, amps=23.45, complete=False, uncertain_racks=["Rack 1"])
    racks = [
        rack("Rack 1", [
            board("1A", "unknown", "topology_incomplete", held_outside=True, reserved_a=9.1),
            board("1B", "pending", "awaiting_report", rows="H-N"),
        ]),
        rack("Rack 2", [board("Rack 2", "pending", "power_budget")]),
    ]  # fmt: skip
    page(
        equals(
            factors(over, racks),
            [
                "Brighter changes are paused until sufficient power is available.",
                "Rack 1 · Placement of 1A unconfirmed",
                "Rack 1 · Waiting for board 1B",
            ],
            "his wording, and no power wait listed as a cause",
        )
    )


def test_every_kind_of_factor_is_named():
    over = dict(POWER, amps=20.0, budget=9.5, budget_configured=14.0, complete=False,
                manual_racks=["Rack 2"], uncertain_racks=["Rack 1"])  # fmt: skip
    racks = [
        rack("Rack 1", [board("1A", "offline")], uncovered="H-N", uncovered_a=4.74),
        rack("Rack 2", [board("Rack 2", "pending", "awaiting_report")], state="manual"),
    ]
    unplaced = [board("winerack9led", "unknown", "topology_incomplete")]
    page(
        f"const lines = {factors(over, racks, unplaced)};\n"
        + check("lines.includes('Rack 1 · Board 1A offline')", "offline board")
        + check(
            "lines.includes('Rack 1 · Rows H-N not reported by a board · 4.7 A held')",
            "uncovered rows",
        )
        + check("lines.includes('Rack 2 · Manual control')", "manual")
        + check("lines.includes('Rack 2 · Waiting for its board')", "single board rack")
        + check("lines.includes('winerack9led · Not placed on a rack')", "unplaced board")
        + check("lines.includes('Budget lowered to 9.5 A (configured 14.0 A)')", "reduced budget")
    )


def test_an_older_rack_is_named_as_unconfirmed():
    incomplete = dict(POWER, complete=False, uncertain_racks=["Rack 2"])
    racks = [rack("Rack 2", [board("Rack 2", "unconfirmed", None, firmware="older")])]
    page(
        equals(
            factors(incomplete, racks),
            ["Rack 2 · Older firmware, sends unconfirmed"],
            "within the budget: just the reason it is a reservation",
        )
    )


def test_the_rack_card_shows_its_uncovered_rows():
    data = lighting([board("1A")], [board("Rack 2")])
    data["racks"][0]["uncovered_rows"] = "H-N"
    data["racks"][0]["uncovered_a"] = 4.74
    loaded(
        """
        const list = document.getElementById('rack-status');
        const texts = (el) => [el.textContent, ...el.children.flatMap(texts)];
        """
        + check(
            "texts(list).includes('Rows H-N · not reported · 4.7 A held')",
            "uncovered rows on the card",
        ),
        lighting=data,
    )


def test_an_uncertain_rack_has_a_neutral_dot():
    data = lighting([board("1A"), board("1B", "pending", "awaiting_report")], [board("Rack 2")])
    loaded(
        """
        const rows = document.getElementById('rack-status').children;
        """
        + equals("rows[0].getAttribute('data-boards')", "uncertain", "rack 1 uncertain")
        + equals("rows[1].getAttribute('data-boards')", "confirmed", "rack 2 confirmed"),
        lighting=data,
    )


def test_details_work_out_elapsed_times_in_the_page():
    failing = board(
        "Rack 2",
        "pending",
        "awaiting_report",
        retried=3,
        last_failure_reason="missed_report",
        last_failure_at="2026-12-17T22:59:00+00:00",
        failing_since="2026-12-17T22:59:00+00:00",
    )
    page(
        f"const lines = boardDetails({json.dumps(failing)}, Date.parse({json.dumps(NOW)}));\n"
        + check("lines.includes('Delivery · Pending, waiting for its report')", "delivery")
        + check("lines.includes('Rows · A-G')", "rows")
        + check("lines.includes('Reserved · 0.52 A')", "reservation")
        + check("lines.includes('Last confirmed · 2 min ago, in 0.2 s')", "last confirmation")
        + check("lines.includes('Retries · 3')", "retries")
        + check("lines.includes('Last failure · No report, 1 min ago')", "failure")
        + check("lines.includes('Failing since · 1 min ago')", "failing since")
    )


def test_every_rack_card_shows_its_chips_and_the_power_line():
    data = lighting(
        [board("1A"), board("1B", rows="H-N")],
        [board("Rack 2", "pending", "power_budget")],
    )
    loaded(
        """
        const list = document.getElementById('rack-status');
        const texts = (el) => [el.textContent, ...el.children.flatMap(texts)];
        const all = texts(list);
        """
        + check("all.includes('1A ✓')", "1A chip")
        + check("all.includes('1B ✓')", "1B chip")
        + check("all.includes('Rack 2 · Waiting for power')", "rack 2 chip")
        + equals(
            "document.getElementById('rack-power').textContent",
            "Estimated current · 11.8 / 14.0 A",
            "power line",
        ),
        lighting=data,
    )


def test_tapping_a_chip_shows_its_details_and_sends_nothing():
    data = lighting([board("1A"), board("1B", rows="H-N")], [board("Rack 2")])
    loaded(
        """
        const list = document.getElementById('rack-status');
        const find = (el, cls) => [el, ...el.children].flatMap((c) =>
            c === el ? (el.className.split(' ').includes(cls) ? [el] : [])
                     : find(c, cls));
        const chips = find(list, 'board-chip');
        """
        + check("chips.length === 3", "three chips")
        + check("chips[0].getAttribute('aria-expanded') === 'false'", "closed at first")
        + """
        chips[0].dispatch('click');
        const again = find(document.getElementById('rack-status'), 'board-chip');
        const details = find(document.getElementById('rack-status'), 'board-details');
        """
        + check("again[0].getAttribute('aria-expanded') === 'true'", "open after a tap")
        + check("details.length === 1", "one details panel")
        + check(
            "details[0].children.some((c) => c.textContent === 'Rows · A-G')",
            "details show rows",
        )
        + "renderLighting();\n"
        + check(
            "find(document.getElementById('rack-status'), 'board-details').length === 1",
            "stays open when the page renders again",
        )
        + check("posted.length === 0", "nothing sent")
        + check(
            "fetched.every((url) => !/services|esphome/.test(url))",
            "only reads",
        ),
        lighting=data,
    )


def test_opening_the_page_repeatedly_sends_nothing():
    data = lighting([board("1A")], [board("Rack 2")])
    loaded(
        "for (let i = 0; i < 20; i += 1) { refreshLighting(); renderLighting(); }\n"
        + check("posted.length === 0", "no action called"),
        lighting=data,
    )


def test_boards_on_no_rack_are_still_shown():
    data = lighting(
        [board("1A")],
        [board("Rack 2")],
        unplaced=[board("winerack9led", "unknown", "topology_incomplete")],
    )
    loaded(
        """
        const list = document.getElementById('rack-status');
        const texts = (el) => [el.textContent, ...el.children.flatMap(texts)];
        """
        + check(
            "texts(list).includes('winerack9led · Placement not confirmed')",
            "unplaced chip",
        ),
        lighting=data,
    )


def test_an_older_integration_without_boards_shows_no_chips():
    from test_dashboard_redesign import OVERVIEW

    loaded(
        """
        const list = document.getElementById('rack-status');
        const texts = (el) => [el.textContent, ...el.children.flatMap(texts)];
        """
        + check("!texts(list).some((t) => /✓/.test(t))", "no chips")
        + check("document.getElementById('rack-power').hidden === true", "no power line"),
        lighting=OVERVIEW,
    )


def test_chips_with_the_same_label_open_separately():
    """Re-review of 58e9c4d, P3: the chip's own id, not its label, says
    which one is open."""
    twin = [board("1A", name="a", id="one"), board("1A", name="a", id="two")]
    data = lighting(twin, [board("Rack 2")])
    loaded(
        """
        const find = (el, cls) => [el, ...el.children].flatMap((c) =>
            c === el ? (el.className.split(' ').includes(cls) ? [el] : [])
                     : find(c, cls));
        const list = () => document.getElementById('rack-status');
        find(list(), 'board-chip')[1].dispatch('click');
        const chips = find(list(), 'board-chip');
        """
        + equals(
            "chips.map((c) => c.getAttribute('aria-expanded'))",
            ["false", "true", "false"],
            "only the tapped one is open",
        ),
        lighting=data,
    )


def test_a_rack_without_boards_installed_says_so():
    data = lighting([], [board("Rack 2")])
    data["racks"][0]["not_installed"] = True
    loaded(
        """
        const list = document.getElementById('rack-status');
        const texts = (el) => [el.textContent, ...el.children.flatMap(texts)];
        """
        + check("texts(list).includes('Boards not installed')", "named on the card"),
        lighting=data,
    )
