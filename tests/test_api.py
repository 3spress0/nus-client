"""Tests for the public Python API surface and multi-connection behaviour."""

from __future__ import annotations

import sys
import threading
import time
import typing
from pathlib import Path

import pytest

import nus_client
import nus_client.client as client
from nus_client import NUS_SERVICE_UUID, NUSConnection, connect
from tests.fakes import FakeAdapter, FakeBleError, FakePeripheral


def test_public_api_names_are_exported() -> None:
    expected = {
        "NUSConnection",
        "connect",
        "get_adapter",
        "scan",
        "pick_peripheral",
        "list_peripherals",
        "has_nus",
        "detect_write_command",
        "send_rx",
        "NUS_SVC_UUID",
        "NUS_SERVICE_UUID",
        "NUS_RX_UUID",
        "NUS_TX_UUID",
        "__version__",
    }
    assert expected <= set(nus_client.__all__)
    for name in expected:
        assert hasattr(nus_client, name)


def test_py_typed_marker_is_shipped() -> None:
    package_dir = Path(nus_client.__file__).parent
    assert (package_dir / "py.typed").is_file()


def test_service_uuid_alias() -> None:
    assert NUS_SERVICE_UUID == nus_client.NUS_SVC_UUID


def test_connect_factory_returns_an_open_connection(no_sleep: None) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    adapter = FakeAdapter([target])
    conn = connect(name="AEGIS-Pico-001", adapter=adapter, timeout=0.5)
    try:
        assert conn.is_connected() is True
        conn.write(b"hello")
        assert b"".join(chunk for _, chunk in target.write_calls) == b"hello"
    finally:
        conn.close()


def test_connect_requires_a_selector() -> None:
    with pytest.raises(ValueError, match="specify"):
        connect(adapter=FakeAdapter())


def test_connect_rejects_multiple_selectors() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        connect(
            name="AEGIS-Pico-001",
            addr="AA:BB:CC:DD:EE:FF",
            adapter=FakeAdapter(),
        )


def test_connect_propagates_scan_timeout() -> None:
    with pytest.raises(TimeoutError):
        connect(name="missing", adapter=FakeAdapter(), timeout=0.01)


def test_connect_cleans_up_when_nus_is_missing(no_sleep: None) -> None:
    target = FakePeripheral(services=[])
    adapter = FakeAdapter([target])
    with pytest.raises(RuntimeError, match="does not expose NUS"):
        connect(name=target.identifier(), adapter=adapter, timeout=0.2)
    assert target.connected is False
    assert target.disconnect_calls == 1


def test_connect_uses_configured_adapter(no_sleep: None, monkeypatch: pytest.MonkeyPatch) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    adapter = FakeAdapter([target])
    monkeypatch.setattr(client, "get_adapter", lambda: adapter)
    conn = connect(name=target.identifier(), timeout=0.2)
    try:
        assert conn.is_connected() is True
    finally:
        conn.close()
    assert adapter.scan_calls


def test_two_connections_do_not_interfere(no_sleep: None) -> None:
    left = FakePeripheral(identifier="left", address="AA:BB:CC:DD:EE:01")
    right = FakePeripheral(identifier="right", address="AA:BB:CC:DD:EE:02")
    left_conn = NUSConnection(left)
    right_conn = NUSConnection(right)
    left_conn.open()
    right_conn.open()
    try:
        left_conn.write(b"left data")
        assert b"".join(chunk for _, chunk in left.write_calls) == b"left data"
        assert right.write_calls == []

        right.emit(b"right notification")
        assert right_conn.read(timeout=0) == b"right notification"
        assert left_conn.read(timeout=0) == b""

        left_conn.close()
        assert right.connected is True
        right_conn.write(b"still works")
        assert b"".join(chunk for _, chunk in right.write_calls) == b"still works"
    finally:
        left_conn.close()
        right_conn.close()


def test_read_timeout_does_not_block_another_connection(no_sleep: None) -> None:
    idle = NUSConnection(FakePeripheral(identifier="idle"))
    active = NUSConnection(FakePeripheral(identifier="active"))
    idle.open()
    active.open()
    result: list[bytes] = []
    try:
        reader = threading.Thread(target=lambda: result.append(idle.read(timeout=0.5)))
        reader.start()
        started = time.monotonic()
        active.write(b"x")
        # The main thread (and the other connection) keeps working while the
        # first connection waits for a notification.
        assert time.monotonic() - started < 0.2
        assert b"".join(chunk for _, chunk in active.peripheral.write_calls) == b"x"
        reader.join(timeout=1.0)
        assert not reader.is_alive()
        assert result == [b""]
    finally:
        idle.close()
        active.close()


@pytest.mark.skipif(
    sys.version_info < (3, 10),
    reason="get_type_hints cannot evaluate PEP 604 unions on Python 3.9",
)
def test_documented_return_annotations() -> None:
    assert typing.get_type_hints(NUSConnection.read)["return"] is bytes
    assert typing.get_type_hints(NUSConnection.drain_tx)["return"] is bytes
    assert typing.get_type_hints(NUSConnection.is_connected)["return"] is bool
    assert typing.get_type_hints(NUSConnection.open)["return"] is type(None)
    assert typing.get_type_hints(NUSConnection.close)["return"] is type(None)
    assert typing.get_type_hints(NUSConnection.write)["return"] is type(None)
    assert typing.get_type_hints(connect)["return"] is NUSConnection


def test_is_connected_returns_false_when_the_backend_raises() -> None:
    peripheral = FakePeripheral()
    conn = NUSConnection(peripheral)
    peripheral.fail_is_connected = FakeBleError("adapter busy")
    assert conn.is_connected() is False


def test_repr_does_not_raise(no_sleep: None) -> None:
    conn = NUSConnection(FakePeripheral())
    assert "NUSConnection" in repr(conn)
    conn.open()
    try:
        assert "connected=True" in repr(conn)
    finally:
        conn.close()
