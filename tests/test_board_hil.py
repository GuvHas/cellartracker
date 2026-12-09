"""Who a real rack controller lets in. Run against a board on your network.

Skipped unless WINERACK_HOST is set, so CI never runs it. From a computer on
the same network as the boards, with requirements_esphome.txt installed:

    WINERACK_HOST=winerack2led.local \\
    WINERACK_API_KEY='<the board's api encryption key>' \\
    python -m pytest -q tests/test_board_hil.py

It changes nothing on the board: no firmware is sent, and the plaintext OTA
probe stops at the handshake, before anything that would start an update.
"""

from __future__ import annotations

import asyncio
import base64
import os

import pytest
from board_access import PlaintextOtaResult, port_open, probe_plaintext_ota

from cellar_tracker.const import FIRMWARE_VERSION, PROJECT_NAME

HOST = os.environ.get("WINERACK_HOST", "")
KEY = os.environ.get("WINERACK_API_KEY", "")

pytestmark = pytest.mark.skipif(not HOST, reason="set WINERACK_HOST to test a real board")

API_PORT = 6053
OTA_PORT = 3232


def _connect(noise_psk: str | None):
    aioesphomeapi = pytest.importorskip("aioesphomeapi")

    async def run():
        client = aioesphomeapi.APIClient(HOST, API_PORT, None, noise_psk=noise_psk)
        try:
            await asyncio.wait_for(client.connect(login=True), timeout=20)
            return await client.device_info()
        finally:
            await client.disconnect()

    return asyncio.run(run())


def test_the_api_refuses_a_client_without_the_key():
    aioesphomeapi = pytest.importorskip("aioesphomeapi")
    with pytest.raises(aioesphomeapi.RequiresEncryptionAPIError):
        _connect(None)


def test_the_api_refuses_the_wrong_key():
    aioesphomeapi = pytest.importorskip("aioesphomeapi")
    wrong = base64.b64encode(bytes(32)).decode()
    if wrong == KEY:
        wrong = base64.b64encode(bytes([1]) * 32).decode()
    with pytest.raises(aioesphomeapi.InvalidEncryptionKeyAPIError):
        _connect(wrong)


@pytest.mark.skipif(not KEY, reason="set WINERACK_API_KEY to test the right key")
def test_the_right_key_gets_in_and_the_board_runs_this_release():
    info = _connect(KEY)
    assert info.project_name == PROJECT_NAME
    assert info.project_version == FIRMWARE_VERSION


def test_a_plaintext_firmware_upload_is_refused():
    result = probe_plaintext_ota(HOST, OTA_PORT)
    assert result is PlaintextOtaResult.REFUSED_ENCRYPTION_REQUIRED


def test_there_is_no_web_server_to_upload_through():
    assert not port_open(HOST, 80)
