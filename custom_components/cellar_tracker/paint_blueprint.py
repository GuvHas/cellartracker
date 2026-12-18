"""Is an automation still using a paint blueprint from before 0.0.48?

From 0.0.48 the integration sends to its 0.0.48 boards itself, and the paint
blueprint must leave them alone (the grid sensor's ``driver``). An older copy
of the blueprint knows nothing of that: it keeps painting every board of its
rack on its own triggers - the boards' legacy actions, outside the power
controller - and never confirms a send to a rack of older boards. Home
Assistant keeps the imported copy in its configuration
(``blueprints/automation/<folder>/<file>.yaml``) and does not update it when
the integration is updated, so a copy without the 0.0.48 send branch that an
automation still uses is raised as a Repairs issue, while any rack is driven
by the integration (docs/board-protocol.md 8.6).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, EVENT_RACK_SEND

_LOGGER = logging.getLogger(__name__)

ISSUE_ID = "paint_blueprint_outdated"
LEARN_MORE_URL = "https://github.com/GuvHas/cellartracker/blob/main/docs/board-protocol.md"
#: How the paint blueprint names itself, in every version.
NAME = "CellarTracker: paint a wine rack"
SOURCE = "cellar_tracker/wine_rack_paint.yaml"


def outdated_paint_blueprints(root: Path) -> list[str]:
    """The paint blueprints under ``root`` (Home Assistant's
    blueprints/automation folder) without the 0.0.48 send branch, as Home
    Assistant names them (the path below ``root``). Unreadable files are
    skipped."""
    found: list[str] = []
    if not root.is_dir():
        return found
    for path in sorted(root.rglob("*.yaml")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if NAME not in text and SOURCE not in text:
            continue
        if EVENT_RACK_SEND not in text:
            found.append(path.relative_to(root).as_posix())
    return found


def _automations_with_blueprint(hass: HomeAssistant, blueprint: str) -> list[str]:
    from homeassistant.components.automation import automations_with_blueprint

    return automations_with_blueprint(hass, blueprint)


class PaintBlueprintCheck:
    """Raises or clears the issue as the files and automations stand."""

    def __init__(
        self,
        hass: HomeAssistant,
        root: Path,
        used: Callable[[HomeAssistant, str], list[str]] = _automations_with_blueprint,
    ) -> None:
        self.hass = hass
        self.root = root
        self._used = used
        self.raised = False

    async def async_check(self, driven: bool) -> None:
        """``driven``: some rack is sent to by the integration (its driver is
        ``boards`` or ``events``); otherwise an older blueprint is right."""
        outdated: list[str] = []
        if driven:
            files = await self.hass.async_add_executor_job(outdated_paint_blueprints, self.root)
            for blueprint in files:
                automations = self._used(self.hass, blueprint)
                if automations:
                    outdated.append(f"{blueprint} ({', '.join(sorted(automations))})")
        self.update(outdated)

    def update(self, outdated: list[str]) -> None:
        if outdated:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_ID,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                learn_more_url=LEARN_MORE_URL,
                translation_key=ISSUE_ID,
                translation_placeholders={"blueprints": "; ".join(outdated)},
            )
            self.raised = True
        elif self.raised:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ID)
            self.raised = False

    def unload(self) -> None:
        if self.raised:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ID)
            self.raised = False
