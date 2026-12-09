"""The probes the on-device access tests use, checked against a fake board.

tests/test_board_hil.py points these at a real rack controller. Here they run
against small local servers that answer the way a board would, so a probe
that misreads an answer fails here rather than passing on the real thing.
"""

from __future__ import annotations

import socket
import threading

import pytest
from board_access import (
    OTA_ENCRYPTION_REQUIRED,
    OTA_MAGIC,
    PlaintextOtaResult,
    port_open,
    probe_plaintext_ota,
)


class FakeOtaBoard:
    """Answers the first steps of ESPHome's OTA handshake, then `verdict`."""

    def __init__(self, verdict: bytes, version: bytes = b"\x00\x02"):
        self.verdict = verdict
        self.version = version
        self.received = b""
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        conn, _ = self.server.accept()
        with conn:
            self.received += conn.recv(len(OTA_MAGIC))
            conn.sendall(self.version)
            self.received += conn.recv(1)
            if self.verdict:
                conn.sendall(self.verdict)

    def close(self):
        self.server.close()


@pytest.fixture
def board():
    boards = []

    def make(verdict, **kwargs):
        boards.append(FakeOtaBoard(verdict, **kwargs))
        return boards[-1]

    yield make
    for b in boards:
        b.close()


def test_a_board_that_requires_encryption_is_reported_as_such(board):
    fake = board(bytes([OTA_ENCRYPTION_REQUIRED]))
    result = probe_plaintext_ota("127.0.0.1", fake.port)
    assert result is PlaintextOtaResult.REFUSED_ENCRYPTION_REQUIRED


def test_the_probe_offers_no_encryption_and_sends_no_image(board):
    """It must ask in plaintext - that is the question - and stop there."""
    fake = board(bytes([OTA_ENCRYPTION_REQUIRED]))
    probe_plaintext_ota("127.0.0.1", fake.port)
    fake.thread.join(timeout=5)
    assert fake.received[: len(OTA_MAGIC)] == OTA_MAGIC
    features = fake.received[len(OTA_MAGIC)]
    assert features & 0x08 == 0, "the noise (encryption) feature bit must be clear"
    assert len(fake.received) == len(OTA_MAGIC) + 1


@pytest.mark.parametrize(
    "verdict",
    [b"\x48\x00", b"\x00", b"\x01"],  # feature flags, plain OK, an auth challenge
    ids=["feature-flags", "ok", "password-auth"],
)
def test_a_board_that_would_go_on_in_plaintext_is_caught(board, verdict):
    fake = board(verdict)
    assert probe_plaintext_ota("127.0.0.1", fake.port) is PlaintextOtaResult.ACCEPTED_PLAINTEXT


def test_a_board_that_hangs_up_is_not_mistaken_for_a_refusal(board):
    fake = board(b"")
    assert probe_plaintext_ota("127.0.0.1", fake.port) is PlaintextOtaResult.NO_ANSWER


def test_a_wrong_handshake_answer_is_not_a_refusal_either(board):
    fake = board(bytes([OTA_ENCRYPTION_REQUIRED]), version=b"\x80\x00")
    assert probe_plaintext_ota("127.0.0.1", fake.port) is PlaintextOtaResult.NO_ANSWER


def test_nothing_listening_is_no_answer():
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    assert probe_plaintext_ota("127.0.0.1", port, timeout=1) is PlaintextOtaResult.NO_ANSWER


def test_port_open_sees_a_listener_and_its_absence():
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        assert port_open("127.0.0.1", port)
    assert not port_open("127.0.0.1", port, timeout=1)
