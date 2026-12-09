"""Tests for the core NUS client transport (no BLE hardware needed)."""

from __future__ import annotations

import threading
import time

import pytest

import nus_client.client as client
from nus_client.client import (
    NUS_MTU_FALLBACK,
    NUS_RX_UUID,
    NUS_SVC_UUID,
    NUS_TX_UUID,
    NUSConnection,
    detect_write_command,
    get_adapter,
    list_peripherals,
    pick_peripheral,
    scan,
)
from tests.fakes import (
    FakeAdapter,
    FakeBleError,
    FakeCharacteristic,
    FakeLegacyCharacteristic,
    FakePeripheral,
    FakeService,
    make_nus_services,
)


def make_conn(
    *,
    mtu: int = 20,
    rx_capabilities: tuple[str, ...] = ("write", "write_without_response"),
    rx_can_write_command: bool = True,
    services: list[FakeService] | None = None,
) -> tuple[NUSConnection, FakePeripheral]:
    peripheral = FakePeripheral(
        mtu=mtu,
        services=services
        if services is not None
        else make_nus_services(
            rx_capabilities=rx_capabilities,
            rx_can_write_command=rx_can_write_command,
        ),
    )
    return NUSConnection(peripheral), peripheral


# ---------------------------------------------------------------------------
# Scanning and discovery
# ---------------------------------------------------------------------------


def test_scan_calls_adapter() -> None:
    peripheral = FakePeripheral()
    adapter = FakeAdapter([peripheral])
    assert scan(adapter, 123) == [peripheral]
    assert adapter.scan_calls == [123]


def test_scan_rejects_negative_duration() -> None:
    with pytest.raises(ValueError, match="duration_ms"):
        scan(FakeAdapter(), -1)


def test_pick_peripheral_requires_a_selector() -> None:
    with pytest.raises(ValueError, match="specify"):
        pick_peripheral(FakeAdapter())


def test_pick_peripheral_rejects_negative_timeout() -> None:
    with pytest.raises(ValueError, match="timeout"):
        pick_peripheral(FakeAdapter(), name="x", timeout=-1)


def test_pick_peripheral_exact_name_is_case_insensitive() -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    adapter = FakeAdapter([FakePeripheral(identifier="AEGIS-Pico-001-extra"), target])
    assert pick_peripheral(adapter, name="aegis-pico-001", timeout=0.2) is target


def test_pick_peripheral_name_must_match_complete_name() -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    adapter = FakeAdapter([target])
    with pytest.raises(TimeoutError):
        pick_peripheral(adapter, name="AEGIS", timeout=0.01)


def test_pick_peripheral_by_address() -> None:
    target = FakePeripheral(address="AA:BB:CC:DD:EE:01")
    adapter = FakeAdapter([FakePeripheral(address="AA:BB:CC:DD:EE:02"), target])
    assert pick_peripheral(adapter, addr="aa:bb:cc:dd:ee:01", timeout=0.2) is target


def test_pick_peripheral_by_prefix_is_case_insensitive() -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    adapter = FakeAdapter([FakePeripheral(identifier="other"), target])
    assert pick_peripheral(adapter, prefix="aegis-pico", timeout=0.2) is target


def test_pick_peripheral_retries_until_target_appears() -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    adapter = FakeAdapter(
        sequence=[
            [FakePeripheral(identifier="other")],
            [target],
        ]
    )
    assert pick_peripheral(adapter, name=target.identifier(), timeout=1.0) is target
    assert len(adapter.scan_calls) >= 2


def test_pick_peripheral_respects_timeout_and_scan_slices() -> None:
    adapter = FakeAdapter()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        pick_peripheral(adapter, name="missing", timeout=0.03)
    elapsed = time.monotonic() - started
    assert elapsed >= 0.02
    assert adapter.scan_calls
    assert all(duration <= 30 for duration in adapter.scan_calls)


def test_list_peripherals_marks_advertised_nus(capsys: pytest.CaptureFixture[str]) -> None:
    nus = FakePeripheral(identifier="AEGIS-Pico-001", rssi=-41)
    other = FakePeripheral(identifier="not-nus", address="AA:BB:CC:DD:EE:02", services=(), rssi=-70)
    adapter = FakeAdapter([nus, other])
    assert list_peripherals(adapter) == 0
    captured = capsys.readouterr()
    lines = [line.strip() for line in captured.out.splitlines()]
    assert any(line.startswith("*") and "AEGIS-Pico-001" in line for line in lines)
    assert any(line.startswith("+") and "not-nus" in line for line in lines)
    assert adapter.scan_calls == [client.SCAN_DURATION_MS]


def test_list_peripherals_marks_prefix_matches(
    capsys: pytest.CaptureFixture[str],
) -> None:
    adapter = FakeAdapter(
        [
            FakePeripheral(identifier="Sensor-1", services=()),
            FakePeripheral(
                identifier="other",
                address="AA:BB:CC:DD:EE:02",
                services=(),
            ),
        ]
    )
    assert list_peripherals(adapter, prefix="sensor") == 0
    lines = [line.strip() for line in capsys.readouterr().out.splitlines()]
    assert any(line.startswith(">") and "Sensor-1" in line for line in lines)
    assert any(line.startswith("+") and "other" in line for line in lines)


def test_list_peripherals_reports_empty_scan(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert list_peripherals(FakeAdapter()) == 1
    assert "none seen" in capsys.readouterr().err


def test_list_peripherals_survives_services_error() -> None:
    broken = FakePeripheral(identifier="broken")
    broken.fail_services = FakeBleError("discovery failed")
    assert list_peripherals(FakeAdapter([broken])) == 0


def test_get_adapter_raises_when_none_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    class AdapterStub:
        @staticmethod
        def get_adapters() -> list[object]:
            return []

    monkeypatch.setattr(client.simplepyble, "Adapter", AdapterStub)
    with pytest.raises(RuntimeError, match="no BLE adapter"):
        get_adapter()


def test_get_adapter_prefers_a_powered_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    unpowered = FakeAdapter(powered=False)
    powered = FakeAdapter(powered=True)

    class AdapterStub:
        @staticmethod
        def get_adapters() -> list[FakeAdapter]:
            return [unpowered, powered]

    monkeypatch.setattr(client.simplepyble, "Adapter", AdapterStub)
    assert get_adapter() is powered


def test_get_adapter_falls_back_to_first_without_power_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class LegacyAdapter:
        pass

    first = LegacyAdapter()
    second = LegacyAdapter()

    class AdapterStub:
        @staticmethod
        def get_adapters() -> list[LegacyAdapter]:
            return [first, second]

    monkeypatch.setattr(client.simplepyble, "Adapter", AdapterStub)
    assert get_adapter() is first


# ---------------------------------------------------------------------------
# Connection setup
# ---------------------------------------------------------------------------


def test_open_connects_subscribes_and_uses_reported_payload_size(no_sleep: None) -> None:
    conn, peripheral = make_conn(mtu=244)
    conn.open()
    assert peripheral.connect_calls == 1
    assert peripheral.notify_calls == [(NUS_SVC_UUID, NUS_TX_UUID)]
    assert conn.chunk_size == 244
    assert conn.use_write_command is True
    assert conn.is_connected() is True


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        (20, 20),
        (244, 244),
        (512, 512),
        (0, NUS_MTU_FALLBACK),
        (3, NUS_MTU_FALLBACK),
        (514, 512),  # reported payload including a backend header quirk
        (524, 512),  # observed on Windows
        (65533, NUS_MTU_FALLBACK),  # unsigned underflow observed on Linux
    ],
)
def test_open_sanitizes_reported_payload_size(no_sleep: None, reported: int, expected: int) -> None:
    conn, _ = make_conn(mtu=reported)
    conn.open()
    assert conn.chunk_size == expected


def test_open_falls_back_when_mtu_query_fails(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    peripheral.fail_mtu = FakeBleError("mtu unsupported")
    conn.open()
    assert conn.chunk_size == NUS_MTU_FALLBACK
    assert conn.is_connected() is True


def test_open_rejects_peripheral_without_nus(no_sleep: None) -> None:
    conn, peripheral = make_conn(services=[])
    with pytest.raises(RuntimeError, match="does not expose NUS"):
        conn.open()
    assert peripheral.disconnect_calls == 1
    assert peripheral.connected is False
    assert peripheral.notify_calls == []


def test_open_rejects_nus_without_rx_characteristic(no_sleep: None) -> None:
    conn, peripheral = make_conn(services=make_nus_services(include_rx=False))
    with pytest.raises(RuntimeError, match="missing the RX"):
        conn.open()
    assert peripheral.disconnect_calls == 1
    assert peripheral.connected is False
    assert peripheral.notify_calls == []


def test_open_rejects_nus_without_tx_characteristic(no_sleep: None) -> None:
    conn, peripheral = make_conn(services=make_nus_services(include_tx=False))
    with pytest.raises(RuntimeError, match="missing the TX"):
        conn.open()
    assert peripheral.disconnect_calls == 1
    assert peripheral.connected is False
    assert peripheral.notify_calls == []


def test_open_cleans_up_when_services_discovery_fails(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    peripheral.fail_services = FakeBleError("discovery failed")
    with pytest.raises(FakeBleError, match="discovery failed"):
        conn.open()
    assert peripheral.disconnect_calls == 1
    assert peripheral.connected is False


def test_open_cleans_up_when_notification_subscription_fails(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    peripheral.fail_notify = FakeBleError("notify rejected")
    with pytest.raises(RuntimeError, match="subscribe"):
        conn.open()
    assert peripheral.disconnect_calls == 1
    assert peripheral.connected is False
    assert peripheral.unsubscribe_calls


def test_open_connect_failure_propagates(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    peripheral.fail_connect = FakeBleError("connect failed")
    with pytest.raises(FakeBleError, match="connect failed"):
        conn.open()
    assert peripheral.connect_calls == 1
    assert peripheral.notify_calls == []
    assert peripheral.connected is False
    assert peripheral.disconnect_calls == 1


def test_open_is_idempotent(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    conn.open()
    assert peripheral.connect_calls == 1
    assert peripheral.notify_calls == [(NUS_SVC_UUID, NUS_TX_UUID)]
    assert peripheral.unsubscribe_calls == []


def test_open_reconnects_after_link_loss(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.connected = False
    conn.open()
    assert peripheral.connect_calls == 2
    assert peripheral.notify_calls == [
        (NUS_SVC_UUID, NUS_TX_UUID),
        (NUS_SVC_UUID, NUS_TX_UUID),
    ]
    assert peripheral.unsubscribe_calls == [(NUS_SVC_UUID, NUS_TX_UUID)]


def test_open_preserves_buffered_data_across_reconnect(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    assert peripheral.emit(b"before reconnect")
    peripheral.connected = False
    conn.open()
    assert conn.read(timeout=0) == b"before reconnect"


def test_open_uses_legacy_capability_strings(no_sleep: None) -> None:
    legacy_rx = FakeLegacyCharacteristic(NUS_RX_UUID, ["write", "write_without_response"])
    tx = FakeCharacteristic(NUS_TX_UUID, ["notify"], can_write_command=False)
    services = [FakeService(NUS_SVC_UUID, [tx, legacy_rx])]
    conn, _ = make_conn(services=services)
    conn.open()
    assert conn.use_write_command is True
    assert detect_write_command(FakePeripheral(services=services)) is True


def test_open_uses_write_request_when_command_is_not_supported(no_sleep: None) -> None:
    conn, _ = make_conn(rx_capabilities=("write",), rx_can_write_command=False)
    conn.open()
    assert conn.use_write_command is False


def test_detect_write_command_is_false_without_nus_or_rx() -> None:
    assert detect_write_command(FakePeripheral(services=[])) is False
    without_rx = make_nus_services(include_rx=False)
    assert detect_write_command(FakePeripheral(services=without_rx)) is False


def test_open_rejects_bad_payload_type(no_sleep: None) -> None:
    conn, _ = make_conn()
    conn.open()
    with pytest.raises(TypeError, match="data must be"):
        conn.write(123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def test_write_chunks_at_payload_size(no_sleep: None) -> None:
    conn, peripheral = make_conn(mtu=20)
    conn.open()
    payload = b"A" * 50
    conn.write(payload)
    assert peripheral.write_calls == [
        ("command", payload[:20]),
        ("command", payload[20:40]),
        ("command", payload[40:]),
    ]


def test_write_uses_request_when_command_is_unavailable(no_sleep: None) -> None:
    conn, peripheral = make_conn(rx_capabilities=("write",), rx_can_write_command=False)
    conn.open()
    conn.write(b"hi")
    assert peripheral.write_calls == [("request", b"hi")]


def test_write_large_payload_is_exact_and_ordered(no_sleep: None) -> None:
    conn, peripheral = make_conn(mtu=244)
    conn.open()
    payload = bytes(range(256)) * 4
    conn.write(payload)
    assert all(len(chunk) <= 244 for _, chunk in peripheral.write_calls)
    assert b"".join(chunk for _, chunk in peripheral.write_calls) == payload


def test_write_accepts_text_and_bytes_like(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    conn.write("héllo")
    conn.write(bytearray(b"!"))
    conn.write(memoryview(b"?"))
    assert b"".join(chunk for _, chunk in peripheral.write_calls) == "héllo!?".encode()


def test_write_empty_payload_is_a_noop(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    conn.write(b"")
    assert peripheral.write_calls == []


def test_write_after_disconnect_raises(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.connected = False
    with pytest.raises(ConnectionError, match="not connected"):
        conn.write(b"nope")
    assert peripheral.write_calls == []


def test_write_detects_link_loss_between_chunks(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.disconnect_after_writes = 1
    with pytest.raises(ConnectionError, match="during write"):
        conn.write(b"A" * 40)
    assert peripheral.write_calls == [("command", b"A" * 20)]


def test_write_propagates_connected_write_error(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.fail_write = FakeBleError("write rejected")
    with pytest.raises(FakeBleError, match="write rejected"):
        conn.write(b"x")
    assert peripheral.write_calls == []


def test_write_propagates_error_after_partial_send(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.fail_after_writes = 1
    with pytest.raises(FakeBleError, match="write failed"):
        conn.write(b"A" * 40)
    assert peripheral.write_calls == [("command", b"A" * 20)]
    assert peripheral.connected is True


def test_write_sleeps_between_chunks(no_sleep: None, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, peripheral = make_conn()
    conn.open()
    monkeypatch.setattr(client, "WRITE_CMD_DELAY_S", 0.01)
    sleeps: list[float] = []
    monkeypatch.setattr(client.time, "sleep", sleeps.append)
    conn.write(b"A" * 50)
    assert len(peripheral.write_calls) == 3
    assert sleeps == [0.01, 0.01]


def test_write_guards_against_zero_chunk_size(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    conn.chunk_size = 0
    conn.write(b"A" * 25)
    assert peripheral.write_calls == [
        ("command", b"A" * 20),
        ("command", b"A" * 5),
    ]


def test_concurrent_writes_keep_each_call_contiguous(
    no_sleep: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _ = make_conn()
    conn.open()
    conn.chunk_size = 4
    written: list[bytes] = []

    def fake_send(peripheral: FakePeripheral, chunk: bytes, use_command: bool) -> None:
        written.append(bytes(chunk))
        time.sleep(0.002)

    monkeypatch.setattr(client, "send_rx", fake_send)
    payloads = [b"A" * 20, b"B" * 20]
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker(payload: bytes) -> None:
        try:
            barrier.wait()
            conn.write(payload)
        except BaseException as exc:  # noqa: BLE001 - surface worker failures
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(payload,)) for payload in payloads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2.0)
    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    combined = b"".join(written)
    assert combined in (payloads[0] + payloads[1], payloads[1] + payloads[0])


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def test_read_timeout_zero_is_nonblocking(no_sleep: None) -> None:
    conn, _ = make_conn()
    conn.open()
    started = time.monotonic()
    assert conn.read(timeout=0) == b""
    assert time.monotonic() - started < 0.1


def test_read_returns_buffered_notifications(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    assert peripheral.emit(b"a")
    assert peripheral.emit(b"bc")
    assert conn.read(timeout=0) == b"abc"


def test_read_waits_for_data(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()

    def deliver() -> None:
        time.sleep(0.02)
        peripheral.emit(b"hello")

    thread = threading.Thread(target=deliver)
    thread.start()
    try:
        assert conn.read(timeout=1.0) == b"hello"
    finally:
        thread.join()


def test_read_returns_empty_after_timeout(no_sleep: None) -> None:
    conn, _ = make_conn()
    conn.open()
    started = time.monotonic()
    assert conn.read(timeout=0.05) == b""
    elapsed = time.monotonic() - started
    assert 0.03 <= elapsed < 0.5


def test_read_ignores_empty_notifications(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    assert peripheral.emit(b"")

    def deliver() -> None:
        time.sleep(0.02)
        peripheral.emit(b"real")

    thread = threading.Thread(target=deliver)
    thread.start()
    try:
        assert conn.read(timeout=1.0) == b"real"
    finally:
        thread.join()


def test_read_returns_buffered_data_after_disconnect(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.emit(b"last words")
    peripheral.connected = False
    assert conn.read(timeout=1.0) == b"last words"
    assert conn.read(timeout=0) == b""


def test_read_wakes_when_connection_is_lost(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    result: list[bytes] = []

    def reader() -> None:
        result.append(conn.read(timeout=2.0))

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        time.sleep(0.02)
        peripheral.connected = False
        thread.join(timeout=1.0)
        assert not thread.is_alive()
        assert result == [b""]
    finally:
        thread.join(timeout=1.0)


def test_read_rejects_negative_timeout(no_sleep: None) -> None:
    conn, _ = make_conn()
    conn.open()
    with pytest.raises(ValueError, match="timeout"):
        conn.read(timeout=-0.1)


def test_read_after_close_preserves_received_data(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.emit(b"late")
    conn.close()
    assert conn.read(timeout=0) == b"late"


def test_notifications_from_thread_are_not_lost_or_duplicated(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    chunks = [index.to_bytes(4, "big") for index in range(200)]

    def produce() -> None:
        for chunk in chunks:
            peripheral.emit(chunk)

    thread = threading.Thread(target=produce)
    thread.start()
    received = b""
    deadline = time.monotonic() + 2.0
    try:
        while len(received) < sum(len(chunk) for chunk in chunks):
            assert time.monotonic() < deadline
            received += conn.read(timeout=0.1)
    finally:
        thread.join()
    assert received == b"".join(chunks)


# ---------------------------------------------------------------------------
# Closing and lifecycle
# ---------------------------------------------------------------------------


def test_close_unsubscribes_and_disconnects(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    conn.close()
    assert peripheral.unsubscribe_calls == [(NUS_SVC_UUID, NUS_TX_UUID)]
    assert peripheral.disconnect_calls == 1
    assert peripheral.connected is False


def test_close_is_idempotent(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    conn.close()
    conn.close()
    assert peripheral.disconnect_calls == 1
    assert peripheral.unsubscribe_calls == [(NUS_SVC_UUID, NUS_TX_UUID)]


def test_close_before_open_is_a_noop(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.close()
    assert peripheral.disconnect_calls == 0


def test_close_tolerates_platform_errors(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.fail_unsubscribe = FakeBleError("already unsubscribed")
    peripheral.fail_disconnect = FakeBleError("already disconnected")
    conn.close()


def test_close_does_not_sleep_when_link_is_already_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, peripheral = make_conn()
    conn.open()
    peripheral.connected = False
    sleeps: list[float] = []
    monkeypatch.setattr(client.time, "sleep", sleeps.append)
    conn.close()
    assert peripheral.disconnect_calls == 1
    assert sleeps == []


def test_context_manager_closes_on_exception(no_sleep: None) -> None:
    conn, peripheral = make_conn()
    with pytest.raises(RuntimeError, match="boom"), conn:
        assert peripheral.connected is True
        raise RuntimeError("boom")
    assert peripheral.connected is False
    assert peripheral.disconnect_calls == 1
