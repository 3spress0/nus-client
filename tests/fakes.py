"""Stateful fakes for the small part of SimplePyBLE that nus-client uses.

These are deliberately ordinary Python objects, not MagicMocks: tests can
assert call order, simulate disconnects mid-write, and invoke notification
callbacks exactly as a BLE stack would.
"""

from __future__ import annotations

from collections.abc import Callable

NUS_SVC_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NUS_TX_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"


class FakeBleError(RuntimeError):
    """Stand-in for a SimplePyBLE platform error."""


class FakeCharacteristic:
    def __init__(
        self,
        uuid: str,
        capabilities: list[str] | tuple[str, ...] = (),
        *,
        can_write_command: bool = True,
    ):
        self._uuid = uuid
        self._capabilities = list(capabilities)
        self._can_write_command = can_write_command

    def uuid(self) -> str:
        return self._uuid

    def capabilities(self) -> list[str]:
        return list(self._capabilities)

    def can_write_command(self) -> bool:
        return self._can_write_command


class FakeLegacyCharacteristic:
    """A characteristic from a SimplePyBLE version without can_write_command()."""

    def __init__(self, uuid: str, capabilities: list[str] | tuple[str, ...]):
        self._uuid = uuid
        self._capabilities = list(capabilities)

    def uuid(self) -> str:
        return self._uuid

    def capabilities(self) -> list[str]:
        return list(self._capabilities)


class FakeService:
    def __init__(self, uuid: str, characteristics: list[object] | None = None):
        self._uuid = uuid
        self._characteristics = list(characteristics or [])

    def uuid(self) -> str:
        return self._uuid

    def characteristics(self) -> list[object]:
        return list(self._characteristics)


def make_nus_services(
    *,
    include_nus: bool = True,
    rx_capabilities: tuple[str, ...] = ("write", "write_without_response"),
    rx_can_write_command: bool = True,
    include_tx: bool = True,
    include_rx: bool = True,
) -> list[FakeService]:
    if not include_nus:
        return []
    characteristics: list[object] = []
    if include_tx:
        characteristics.append(FakeCharacteristic(NUS_TX_UUID, ["notify"], can_write_command=False))
    if include_rx:
        characteristics.append(
            FakeCharacteristic(
                NUS_RX_UUID, list(rx_capabilities), can_write_command=rx_can_write_command
            )
        )
    return [FakeService(NUS_SVC_UUID, characteristics)]


class FakePeripheral:
    def __init__(
        self,
        *,
        identifier: str = "AEGIS-Pico-001",
        address: str = "AA:BB:CC:DD:EE:FF",
        rssi: int = -40,
        connectable: bool = True,
        services: list[FakeService] | None = None,
        # Mirrors SimpleBLE: ``mtu()`` returns the ATT payload size, not the MTU.
        mtu: int = 20,
    ):
        self._identifier = identifier
        self._address = address
        self._rssi = rssi
        self._connectable = connectable
        self._services = list(services) if services is not None else make_nus_services()
        self._mtu = mtu
        self.connected = False

        self.connect_calls = 0
        self.disconnect_calls = 0
        self.notify_calls: list[tuple[str, str]] = []
        self.unsubscribe_calls: list[tuple[str, str]] = []
        self.write_calls: list[tuple[str, bytes]] = []

        self.fail_connect: Exception | None = None
        self.fail_disconnect: Exception | None = None
        self.fail_notify: Exception | None = None
        self.fail_unsubscribe: Exception | None = None
        self.fail_services: Exception | None = None
        self.fail_mtu: Exception | None = None
        self.fail_write: Exception | None = None
        self.fail_is_connected: Exception | None = None
        self.fail_after_writes: int | None = None
        self.disconnect_after_writes: int | None = None

        self._callbacks: dict[tuple[str, str], Callable[[bytes], None]] = {}

    # -- scan results -------------------------------------------------------
    def identifier(self) -> str:
        return self._identifier

    def address(self) -> str:
        return self._address

    def rssi(self) -> int:
        return self._rssi

    def is_connectable(self) -> bool:
        return self._connectable

    def services(self) -> list[FakeService]:
        if self.fail_services is not None:
            raise self.fail_services
        return list(self._services)

    def mtu(self) -> int:
        if self.fail_mtu is not None:
            raise self.fail_mtu
        return self._mtu

    # -- lifecycle ----------------------------------------------------------
    def connect(self) -> None:
        self.connect_calls += 1
        if self.fail_connect is not None:
            raise self.fail_connect
        self.connected = True

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False
        if self.fail_disconnect is not None:
            raise self.fail_disconnect

    def is_connected(self) -> bool:
        if self.fail_is_connected is not None:
            raise self.fail_is_connected
        return self.connected

    # -- GATT ---------------------------------------------------------------
    def notify(
        self,
        service_uuid: str,
        characteristic_uuid: str,
        callback: Callable[[bytes], None],
    ) -> None:
        self.notify_calls.append((service_uuid, characteristic_uuid))
        if self.fail_notify is not None:
            raise self.fail_notify
        if not self.connected:
            raise FakeBleError("not connected")
        self._callbacks[(service_uuid.lower(), characteristic_uuid.lower())] = callback

    def unsubscribe(self, service_uuid: str, characteristic_uuid: str) -> None:
        self.unsubscribe_calls.append((service_uuid, characteristic_uuid))
        if self.fail_unsubscribe is not None:
            raise self.fail_unsubscribe
        self._callbacks.pop((service_uuid.lower(), characteristic_uuid.lower()), None)

    def emit(
        self,
        data: bytes | bytearray | memoryview,
        service_uuid: str = NUS_SVC_UUID,
        characteristic_uuid: str = NUS_TX_UUID,
    ) -> bool:
        callback = self._callbacks.get((service_uuid.lower(), characteristic_uuid.lower()))
        if callback is None:
            return False
        callback(bytes(data))
        return True

    def _record_write(self, kind: str, data: bytes) -> None:
        if not self.connected:
            raise FakeBleError("not connected")
        if self.fail_write is not None:
            raise self.fail_write
        count = len(self.write_calls) + 1
        if self.fail_after_writes is not None and count > self.fail_after_writes:
            raise FakeBleError("write failed")
        self.write_calls.append((kind, bytes(data)))
        if (
            self.disconnect_after_writes is not None
            and len(self.write_calls) >= self.disconnect_after_writes
        ):
            self.connected = False

    def write_command(self, service_uuid: str, characteristic_uuid: str, data: bytes) -> None:
        self._record_write("command", data)

    def write_request(self, service_uuid: str, characteristic_uuid: str, data: bytes) -> None:
        self._record_write("request", data)


class FakeAdapter:
    def __init__(
        self,
        results: list[FakePeripheral] | None = None,
        *,
        sequence: list[list[FakePeripheral]] | None = None,
        powered: bool = True,
    ):
        self.results = list(results or [])
        self.sequence = [list(item) for item in sequence] if sequence is not None else None
        self.scan_calls: list[int] = []
        self._current = list(self.results)
        self._index = 0
        self._powered = powered

    def is_powered(self) -> bool:
        return self._powered

    def scan_for(self, duration_ms: int) -> None:
        self.scan_calls.append(int(duration_ms))
        if self.sequence is not None:
            if self._index < len(self.sequence):
                self._current = list(self.sequence[self._index])
                self._index += 1
            else:
                self._current = []
            return
        self._current = list(self.results)

    def scan_get_results(self) -> list[FakePeripheral]:
        return list(self._current)
