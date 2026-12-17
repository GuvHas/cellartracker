"""The integration's sessions on the rack boards (0.0.48, docs/board-protocol.md 5.2).

board_sessions wraps the reference model's SessionTracker for Home
Assistant: numbers live in memory only, and a board another controller keeps
taking raises the ``board_session_contested_<board>`` Repairs issue and stops
every automatic increase until it is held again (amendment 3). Nothing is
stored: there is no numbering file to lose, restore or roll back.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from cellar_tracker.board_protocol import BoardModel, NotOwned, Open
from cellar_tracker.board_report import parse_report
from cellar_tracker.board_sessions import ISSUE_KIND, BoardSessions

BOOT = 0x8FA21C04


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Hass:
    def __init__(self):
        self.data = {}
        self.issue_registry = None


def board():
    return BoardModel("Rack 2", 0, 7, 7, 7, BOOT, (255, 140, 40), (150, 120, 0), 750, 7)


def report(b):
    return parse_report(b.reports[-1])


def issues(hass):
    from homeassistant.helpers import issue_registry as ir

    return {i for (_d, i) in ir.async_get(hass).issues}


def owned(sessions, b, key="mac:r2"):
    sessions.established(key, report(b))
    for boot, nonce in sessions.opens_due(key):
        b.accept(Open(boot, nonce))
    assert sessions.observe(key, report(b)) == "owned"


def test_numbers_come_only_from_an_owned_session_and_live_in_memory():
    hass, clock, b = Hass(), Clock(), board()
    sessions = BoardSessions(hass, clock=clock)
    with pytest.raises(NotOwned):
        sessions.take("mac:r2", "p")
    owned(sessions, b)
    assert sessions.take("mac:r2", "p") == (BOOT, 1, 1)
    assert hass.data == {}, "nothing is kept beyond this run"


def _take_over(sessions, b, clock, times, key="mac:r2"):
    for i in range(times):
        clock.now += 10
        b.accept(Open(BOOT, 900 + i))  # another controller
        sessions.observe(key, report(b))


def test_a_board_taken_again_and_again_raises_a_repairs_issue_and_stops_increases():
    hass, clock, b = Hass(), Clock(), board()
    sessions = BoardSessions(hass, clock=clock)
    owned(sessions, b)
    _take_over(sessions, b, clock, 2)
    assert f"{ISSUE_KIND}_mac:r2" not in issues(hass)
    assert sessions.increases_allowed()
    _take_over(sessions, b, clock, 1)
    assert f"{ISSUE_KIND}_mac:r2" in issues(hass)
    assert not sessions.increases_allowed(), "no rack brighter while contested"


def test_the_issue_clears_once_the_board_is_held_quietly():
    hass, clock, b = Hass(), Clock(), board()
    sessions = BoardSessions(hass, clock=clock)
    owned(sessions, b)
    _take_over(sessions, b, clock, 3)
    while sessions.owned("mac:r2") is None:
        clock.now += 1
        for boot, nonce in sessions.opens_due("mac:r2"):
            b.accept(Open(boot, nonce))
            sessions.observe("mac:r2", report(b))
    clock.now += 700
    sessions.refresh()
    assert f"{ISSUE_KIND}_mac:r2" not in issues(hass)
    assert sessions.increases_allowed()


def test_unloading_removes_the_issues():
    hass, clock, b = Hass(), Clock(), board()
    sessions = BoardSessions(hass, clock=clock)
    owned(sessions, b)
    _take_over(sessions, b, clock, 3)
    sessions.unload()
    assert f"{ISSUE_KIND}_mac:r2" not in issues(hass)


def test_the_contested_issue_has_text_and_numbering_lost_is_gone():
    root = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "cellar_tracker"
    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((root / name).read_text())["issues"]
        assert "{board}" in strings[ISSUE_KIND]["title"] and strings[ISSUE_KIND]["description"]
        assert "board_numbering_lost" not in strings
