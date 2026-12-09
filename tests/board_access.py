"""Probes for what a rack controller lets in, used by tests/test_board_hil.py.

Kept apart from the tests so tests/test_board_access.py can check them against
a fake board: a probe that misreads an answer would otherwise pass on a real
one.

The plaintext OTA probe follows the start of ESPHome's OTA handshake
(esphome/espota2.py and components/esphome/ota): the client sends five magic
bytes, the board answers OK and its protocol version, the client sends one
byte of feature flags. A node with `ota: encryption:` answers a client that
does not offer encryption with "encryption required" and hangs up. Nothing
past that point is sent, so the probe can never start an update.
"""

from __future__ import annotations

import enum
import socket

OTA_MAGIC = bytes([0x6C, 0x26, 0xF7, 0x5C, 0x45])
OTA_RESPONSE_OK = 0x00
OTA_ENCRYPTION_REQUIRED = 0x94

# Compression, SHA-256 auth and the extended protocol, and deliberately not
# 0x08, the flag that offers encryption.
_PLAINTEXT_FEATURES = 0x01 | 0x02 | 0x04


class PlaintextOtaResult(enum.Enum):
    """How a board answered a client that offered no encryption."""

    REFUSED_ENCRYPTION_REQUIRED = "refused: encryption required"
    ACCEPTED_PLAINTEXT = "went on in plaintext"
    NO_ANSWER = "no usable answer"


def _receive(sock: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            break
        data += chunk
    return data


def probe_plaintext_ota(host: str, port: int = 3232, timeout: float = 10) -> PlaintextOtaResult:
    """Ask the board for an OTA session without offering encryption."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(OTA_MAGIC)
            hello = _receive(sock, 2)
            if len(hello) != 2 or hello[0] != OTA_RESPONSE_OK:
                return PlaintextOtaResult.NO_ANSWER
            sock.sendall(bytes([_PLAINTEXT_FEATURES]))
            verdict = _receive(sock, 1)
    except OSError:
        return PlaintextOtaResult.NO_ANSWER
    if not verdict:
        return PlaintextOtaResult.NO_ANSWER
    if verdict[0] == OTA_ENCRYPTION_REQUIRED:
        return PlaintextOtaResult.REFUSED_ENCRYPTION_REQUIRED
    return PlaintextOtaResult.ACCEPTED_PLAINTEXT


def port_open(host: str, port: int, timeout: float = 5) -> bool:
    """Whether anything accepts a TCP connection on `port`."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False
