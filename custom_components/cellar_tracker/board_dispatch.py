"""How a sequenced command reaches a 0.0.48 board (stage 4B).

``action_call`` turns a board_protocol command into the ESPHome action a
board declares for it (docs/board-protocol.md 4) and its arguments, named as
the board YAMLs name them: ``paint_v2``, ``locate_v2``, ``levels_v2``,
``manual_v2``, ``probe_v2`` and ``open_v2``. The boot goes as 8 hex digits,
the session as a decimal string.
"""

from __future__ import annotations

from typing import Any

from .board_protocol import Command, Levels, Locate, Manual, Open, Paint, Probe, SetLevels


def _boot(boot: int) -> str:
    return f"{boot:08x}"


def _levels(levels: Levels) -> dict[str, int]:
    r, g, b = levels.ambient
    return {
        "level": levels.level,
        "locate_level": levels.locate,
        "ambient_r": r,
        "ambient_g": g,
        "ambient_b": b,
    }


def action_call(command: Command) -> tuple[str, dict[str, Any]]:
    """The board action for ``command`` and its arguments."""
    if isinstance(command, Paint):
        return "paint_v2", {
            "boot": _boot(command.boot),
            "session": str(command.session),
            "pseq": command.pseq,
            "lseq": command.lseq,
            "grid": command.grid,
            "replace": command.replace,
            **_levels(command.levels),
        }
    if isinstance(command, Locate):
        r, g, b = command.colour
        return "locate_v2", {
            "boot": _boot(command.boot),
            "session": str(command.session),
            "pseq": command.pseq,
            "lseq": command.lseq,
            "grid": command.grid,
            "bin_id": command.bin,
            "r": r,
            "g": g,
            "b": b,
            "seconds": command.seconds,
            **_levels(command.levels),
        }
    if isinstance(command, SetLevels):
        return "levels_v2", {
            "boot": _boot(command.boot),
            "session": str(command.session),
            "lseq": command.lseq,
            **_levels(command.levels),
        }
    if isinstance(command, Manual):
        return "manual_v2", {
            "boot": _boot(command.boot),
            "session": str(command.session),
            "pseq": command.pseq,
            "manual": command.manual,
        }
    if isinstance(command, Probe):
        return "probe_v2", {"boot": _boot(command.boot), "nonce": command.nonce}
    if isinstance(command, Open):
        return "open_v2", {"boot": _boot(command.boot), "nonce": command.nonce}
    raise TypeError(f"not a sequenced command: {command!r}")
