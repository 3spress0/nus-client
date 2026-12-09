"""Real-hardware integration test (skipped unless NUS_REAL_DEVICE is set).

Run against a peripheral that echoes every received RX write back on TX::

    NUS_REAL_DEVICE="AEGIS-Pico-001" pytest tests/test_real_hardware.py -v

This test uses only the public Python API: no subprocess, PTY bridge, or
alternate BLE library.
"""

from __future__ import annotations

import os
import time

import pytest

from nus_client import NUSConnection, connect

DEVICE = os.environ.get("NUS_REAL_DEVICE")
SCAN_TIMEOUT = float(os.environ.get("NUS_REAL_SCAN_TIMEOUT", "30"))

pytestmark = pytest.mark.skipif(
    not DEVICE,
    reason="set NUS_REAL_DEVICE to an advertising NUS peripheral to run hardware tests",
)


def _read_exact(conn: NUSConnection, expected: int, timeout: float = 10.0) -> bytes:
    received = bytearray()
    deadline = time.monotonic() + timeout
    while len(received) < expected:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        chunk = conn.read(timeout=min(remaining, 1.0))
        if chunk:
            received.extend(chunk)
    return bytes(received)


def test_real_echo_roundtrip() -> None:
    assert DEVICE is not None
    payloads = [
        b"hello",
        b"\x00\x01\xfe\xff",
        bytes(range(256)) * 2,  # exactly the 512-byte ATT attribute limit
        bytes(range(256)) * 4,  # forces multi-chunk writes above the cap
    ]

    with connect(name=DEVICE, timeout=SCAN_TIMEOUT) as conn:
        assert conn.is_connected() is True
        assert conn.chunk_size >= 20

        for payload in payloads:
            conn.write(payload)
            assert _read_exact(conn, len(payload)) == payload

        # The echo server has nothing left to send once the last payload was
        # fully received.
        assert conn.read(timeout=0.3) == b""

    with pytest.raises(ConnectionError, match="not connected"):
        conn.write(b"after close")
