"""Stage 4B: an automation still using a paint blueprint from before 0.0.48.

Gustav (17:51Z item 2): new integration, new firmware, OLD imported paint
blueprint must never be a silent duplicate sender. The copy Home Assistant
keeps under blueprints/automation is checked for the 0.0.48 send branch; one
an automation still uses raises a Repairs issue while the integration drives
any rack.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest
from test_board_directory import Hass, issues

from cellar_tracker.paint_blueprint import (
    ISSUE_ID,
    PaintBlueprintCheck,
    outdated_paint_blueprints,
)

REPO = Path(__file__).resolve().parent.parent
CURRENT = REPO / "blueprints/automation/cellar_tracker/wine_rack_paint.yaml"
OLD = Path(__file__).parent / "fixtures/wine_rack_paint_0.0.47.yaml"
WAKE = REPO / "blueprints/automation/cellar_tracker/wine_rack_wake.yaml"


def folder(tmp_path, **files):
    root = tmp_path / "blueprints" / "automation"
    for name, source in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, target)
    return root


def test_the_0_0_47_copy_is_outdated_and_the_current_one_is_not(tmp_path):
    root = folder(
        tmp_path,
        **{
            "GuvHas/wine_rack_paint.yaml": OLD,
            "cellar_tracker/wine_rack_paint.yaml": CURRENT,
            "GuvHas/renamed_by_hand.yaml": OLD,
        },
    )
    assert outdated_paint_blueprints(root) == [
        "GuvHas/renamed_by_hand.yaml",
        "GuvHas/wine_rack_paint.yaml",
    ]


def test_other_blueprints_and_unreadable_files_are_left_alone(tmp_path):
    root = folder(tmp_path, **{"GuvHas/wine_rack_wake.yaml": WAKE})
    (root / "broken.yaml").write_bytes(b"\xff\xfe\x00 not text")
    assert outdated_paint_blueprints(root) == []
    assert outdated_paint_blueprints(tmp_path / "missing") == []


def check(tmp_path, *, driven=True, used=None, files=None):
    hass = Hass()
    root = folder(tmp_path, **(files or {"GuvHas/wine_rack_paint.yaml": OLD}))
    users = used if used is not None else {"GuvHas/wine_rack_paint.yaml": ["automation.rack_1"]}
    checker = PaintBlueprintCheck(hass, root, lambda _hass, path: users.get(path, []))
    asyncio.run(checker.async_check(driven))
    return hass, checker


def test_an_outdated_copy_in_use_while_the_integration_drives_is_raised(tmp_path):
    hass, _ = check(tmp_path)
    assert issues(hass) == {ISSUE_ID}
    from homeassistant.helpers import issue_registry as ir

    issue = ir.async_get(hass).issues[("cellar_tracker", ISSUE_ID)]
    assert "GuvHas/wine_rack_paint.yaml (automation.rack_1)" in issue.translation_placeholders[
        "blueprints"
    ]


def test_an_outdated_copy_no_automation_uses_is_not_raised(tmp_path):
    hass, _ = check(tmp_path, used={})
    assert issues(hass) == set()


def test_with_no_rack_driven_an_older_blueprint_is_right(tmp_path):
    hass, _ = check(tmp_path, driven=False)
    assert issues(hass) == set()


def test_re_importing_clears_the_issue(tmp_path):
    hass, checker = check(tmp_path)
    shutil.copy(CURRENT, checker.root / "GuvHas/wine_rack_paint.yaml")
    asyncio.run(checker.async_check(True))
    assert issues(hass) == set()


def test_unloading_clears_the_issue(tmp_path):
    hass, checker = check(tmp_path)
    checker.unload()
    assert issues(hass) == set()


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json"])
@pytest.mark.parametrize(
    ("issue", "placeholder"),
    [
        ("paint_blueprint_outdated", "{blueprints}"),
        ("rack_sends_unconfirmed", "{racks}"),
        ("board_outside_actions", "{boards}"),
    ],
)
def test_every_new_issue_has_text(name, issue, placeholder):
    import json

    strings = json.loads((REPO / "custom_components/cellar_tracker" / name).read_text())["issues"]
    text = strings[issue]["title"] + strings[issue]["description"]
    assert placeholder in text


def test_the_link_checks_at_start_and_when_automations_reload(tmp_path, monkeypatch):
    """With rack boards known (a rack driven), an outdated copy in use is
    raised when the link starts; re-imported, the next automation reload
    clears it."""
    import types

    import test_board_link

    from cellar_tracker import paint_blueprint

    root = folder(tmp_path, **{"GuvHas/wine_rack_paint.yaml": OLD})
    monkeypatch.setattr(
        paint_blueprint, "_automations_with_blueprint", lambda hass, path: ["automation.rack_1"]
    )
    monkeypatch.setattr(
        paint_blueprint.PaintBlueprintCheck.__init__,
        "__defaults__",
        (paint_blueprint._automations_with_blueprint,),
    )
    original = test_board_link.Hass.__init__

    def with_config(self):
        original(self)
        self.config = types.SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts)))

    monkeypatch.setattr(test_board_link.Hass, "__init__", with_config)
    cellar = test_board_link.Cellar()
    cellar.hass.settle()
    assert ISSUE_ID in issues(cellar.hass)
    shutil.copy(CURRENT, root / "GuvHas/wine_rack_paint.yaml")
    cellar.hass.bus.deliver("automation_reloaded", {})
    cellar.hass.settle()
    assert ISSUE_ID not in issues(cellar.hass)
