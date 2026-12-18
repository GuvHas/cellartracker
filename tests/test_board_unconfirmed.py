"""Stage 5: Repairs ``board_unconfirmed`` for genuine delivery failures only.

docs/board-protocol.md 8.7 section 3 (Gustav 22:42Z): an online board whose
commands go unanswered, or whose calls fail, raises the issue 60 s after the
ORIGINAL failure - retries never restart the count - and it clears itself
once the board confirms. A board waiting for power never raises it.
"""

from __future__ import annotations

from test_board_directory import KEY
from test_board_link import Cellar

from cellar_tracker.board_power import Want
from cellar_tracker.board_protocol import Levels, Open, Probe

ISSUE = ("cellar_tracker", "board_unconfirmed")
AMBER = (255, 140, 40)
WHITE = (255, 255, 255)
ROW = "U" * 7 + "." * 42


def issues(cellar):
    return cellar.hass.issue_registry.issues if hasattr(cellar.hass, "issue_registry") else {}


def raised(cellar):
    return ISSUE in issues(cellar)


class Lossy(Cellar):
    """Commands to ``lost`` boards never arrive (probes and opens do)."""

    lost: set[str] = set()

    def send(self, key, command):
        if key in self.lost and not isinstance(command, (Probe, Open)):
            self.sent.append((key, command))
            return
        super().send(key, command)


def test_a_rack_waiting_for_power_for_ten_minutes_raises_nothing():
    cellar = Cellar()
    cellar.owned_all()
    cellar.set_state("1a", "v1|garbage")  # held at the largest board maximum
    cellar.link.want("Rack 2", Want("W" * 49, None, Levels(100, 100, WHITE)))
    cellar.ticks(600)
    health = cellar.link.ctrl.health(KEY["r2"], cellar.clock.now)
    assert health["pending_reason"] == "power_budget"
    assert health["failing_since"] is None
    assert not raised(cellar)


def test_a_lost_command_raises_60_s_after_the_original_failure_and_clears():
    cellar = Lossy()
    cellar.owned_all()
    cellar.lost = {KEY["r2"]}
    cellar.link.want("Rack 2", Want(ROW, None, Levels(50, 100, AMBER)))
    cellar.ticks(10)
    ctrl = cellar.link.ctrl
    since = ctrl.health(KEY["r2"], cellar.clock.now)["failing_since"]
    assert since is not None
    retried = ctrl.health(KEY["r2"], cellar.clock.now)["retried"]
    while cellar.clock.now < since + 59:
        cellar.ticks(1)
        assert not raised(cellar), cellar.clock.now - since
    assert ctrl.health(KEY["r2"], cellar.clock.now)["retried"] > retried, "retries kept going"
    assert ctrl.health(KEY["r2"], cellar.clock.now)["failing_since"] == since
    cellar.ticks(1)
    assert raised(cellar)
    issue = issues(cellar)[ISSUE]
    assert issue.translation_placeholders == {"boards": "winerackr2led"}
    # The board answers again 75 s after the failure: confirmed, cleared.
    while cellar.clock.now < since + 75:
        cellar.ticks(1)
    cellar.lost = set()
    cellar.ticks(70)
    assert ctrl.delivery(KEY["r2"]) == "confirmed"
    assert not raised(cellar)


def test_an_unplaced_board_never_raises_it():
    from test_board_link import reflashed_1a

    cellar = reflashed_1a()
    cellar.ticks(120)
    assert not raised(cellar)


def test_unloading_takes_the_issue_with_it():
    cellar = Lossy()
    cellar.owned_all()
    cellar.lost = {KEY["r2"]}
    cellar.link.want("Rack 2", Want(ROW, None, Levels(50, 100, AMBER)))
    cellar.ticks(80)
    assert raised(cellar)
    cellar.unload()
    assert not raised(cellar)


class Deaf(Cellar):
    """Nothing sent to ``deaf`` boards arrives, probes and opens included."""

    deaf: set[str] = set()

    def send(self, key, command):
        if key in self.deaf:
            self.sent.append((key, command))
            return
        super().send(key, command)


def test_a_rebooted_board_that_never_answers_its_probes_raises_it():
    """Review of 09d111f, P2-1: the old session stays owned while the new
    boot waits for its challenge; that is a communication failure."""
    from test_board_link import SPEC_R2, model

    cellar = Deaf()
    cellar.owned_all()
    cellar.deaf = {KEY["r2"]}
    cellar.models["r2"] = model(SPEC_R2, cellar.models["r2"].boot + 0x101)
    cellar.publish("r2")
    rebooted_at = cellar.clock.now
    cellar.ticks(59)
    assert not raised(cellar)
    cellar.ticks(2)
    assert raised(cellar)
    assert cellar.link.ctrl.health(KEY["r2"], cellar.clock.now)["failing_since"] == rebooted_at
    cellar.deaf = set()
    cellar.ticks(120)
    assert cellar.link.ctrl.session_owned(KEY["r2"])
    assert not raised(cellar)
