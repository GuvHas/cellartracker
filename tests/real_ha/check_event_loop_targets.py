"""Run against the real Home Assistant core (the mypy CI job installs it).

Gustav's re-review of 7d0895e (P1): Home Assistant runs a plain synchronous
dispatcher target as an executor job. This sets rack_power up on a real
HomeAssistant, asks Home Assistant itself how it classifies the target
connected to SIGNAL_BOARD_LINK, then sends the signal through the real
dispatcher and checks the target ran on the event loop thread.

Usage: python -I tests/real_ha/check_event_loop_targets.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "custom_components"))

from homeassistant.core import HassJobType, HomeAssistant  # noqa: E402
from homeassistant.helpers.dispatcher import (  # noqa: E402
    DATA_DISPATCHER,
    async_dispatcher_send,
    get_hassjob_callable_job_type,
)

import cellar_tracker.rack_power as rack_power  # noqa: E402
from cellar_tracker.const import SIGNAL_BOARD_LINK  # noqa: E402


class _Coordinator:
    racks = ()
    data = {"racks": {}}

    def async_add_listener(self, listener):
        return lambda: None


async def main() -> int:
    with tempfile.TemporaryDirectory() as config_dir:
        hass = HomeAssistant(config_dir)
        ran: list[int] = []
        rack_power._ownership = lambda _hass: ran.append(threading.get_ident())
        undo = rack_power.async_setup_rack_power(hass, _Coordinator())
        targets = list(hass.data[DATA_DISPATCHER][SIGNAL_BOARD_LINK])
        kinds = [get_hassjob_callable_job_type(target) for target in targets]
        async_dispatcher_send(hass, SIGNAL_BOARD_LINK)
        await asyncio.sleep(0.1)
        undo()
        await hass.async_stop(force=True)
    if not targets or any(kind != HassJobType.Callback for kind in kinds):
        print(f"SIGNAL_BOARD_LINK targets classified as {kinds}, not callbacks")
        return 1
    if ran != [threading.get_ident()]:
        print(f"the ownership listener did not run once on the event loop: {ran}")
        return 1
    print("SIGNAL_BOARD_LINK: a callback, run on the event loop")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
