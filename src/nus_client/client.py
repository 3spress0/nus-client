"""Core BLE NUS transport — scan, connect, read/write.

The module also provides the reusable synchronous client API used by
applications that do not want the interactive terminal or PTY bridge.  See
``NUSConnection`` and :func:`connect`.
"""

from __future__ import annotations

import contextlib
import queue
import sys
import threading
import time
from types import TracebackType

import simplepyble

NUS_SVC_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # host -> peripheral
NUS_TX_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # peripheral -> host

#: Alias kept for symmetry with :mod:`nus_server`.
NUS_SERVICE_UUID = NUS_SVC_UUID

SCAN_DURATION_MS = 4000
NUS_MTU_FALLBACK = 20
#: Largest ATT attribute value (SimpleBLE's ``mtu()`` already excludes the
#: 3-byte ATT header).
MAX_ATT_PAYLOAD = 512
#: Reports above this are platform arithmetic errors (e.g. unsigned
#: underflow to 65533 on Linux), not a usable payload size.
MAX_PLAUSIBLE_PAYLOAD = 1024
WRITE_CMD_DELAY_S = 0.01
WRITE_REQ_DELAY_S = 0.003
CLOSE_DELAY_S = 0.3
READ_POLL_S = 0.05


def get_adapter() -> simplepyble.Adapter:
    """Return a usable BLE adapter reported by SimplePyBLE.

    Some platforms expose phantom adapters (for example an unpowered "test"
    entry next to ``hci0`` on Linux), so a powered adapter is preferred when
    the backend reports power state.  If no adapter reports itself as powered,
    the first one is returned and any platform error surfaces from the scan.
    """
    adapters = simplepyble.Adapter.get_adapters()
    if not adapters:
        raise RuntimeError("no BLE adapter available")
    fallback = adapters[0]
    for adapter in adapters:
        is_powered = getattr(adapter, "is_powered", None)
        if not callable(is_powered):
            continue
        try:
            if is_powered():
                return adapter
        except Exception:  # noqa: BLE001 - try the next adapter
            continue
    return fallback


def scan(
    adapter: simplepyble.Adapter, duration_ms: int = SCAN_DURATION_MS
) -> list[simplepyble.Peripheral]:
    """Scan for *duration_ms* and return the peripherals seen."""
    duration_ms = int(duration_ms)
    if duration_ms < 0:
        raise ValueError("duration_ms must be >= 0")
    adapter.scan_for(duration_ms)
    return list(adapter.scan_get_results())


def _peripheral_identifier(peripheral: simplepyble.Peripheral) -> str:
    try:
        return peripheral.identifier() or ""
    except Exception:  # noqa: BLE001 - a scan result must not crash the caller
        return ""


def _peripheral_address(peripheral: simplepyble.Peripheral) -> str:
    try:
        return (peripheral.address() or "").upper()
    except Exception:  # noqa: BLE001 - a scan result must not crash the caller
        return ""


def pick_peripheral(
    adapter: simplepyble.Adapter,
    *,
    name: str | None = None,
    addr: str | None = None,
    prefix: str | None = None,
    timeout: float = 12.0,
) -> simplepyble.Peripheral:
    """Find a peripheral by exact name, address, or name prefix.

    Name comparison is case-insensitive but requires the complete advertised
    name.  Prefix comparison is case-insensitive as well.  Scanning is repeated
    in short slices until *timeout* expires.
    """
    if not name and not addr and not prefix:
        raise ValueError("specify name, addr, or prefix")
    if timeout < 0:
        raise ValueError("timeout must be >= 0")

    addr_u = addr.upper() if addr else None
    name_l = name.lower() if name else None
    prefix_l = prefix.lower() if prefix else None
    deadline = time.monotonic() + timeout
    last_count = -1

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        duration_ms = int(min(1500, max(1.0, remaining * 1000.0)))
        results = scan(adapter, duration_ms)
        for peripheral in results:
            identifier = _peripheral_identifier(peripheral)
            if addr_u and _peripheral_address(peripheral) == addr_u:
                return peripheral
            if name_l and identifier.lower() == name_l:
                return peripheral
            if not addr_u and not name_l and prefix_l and identifier.lower().startswith(prefix_l):
                return peripheral
        if len(results) != last_count:
            last_count = len(results)
            sys.stderr.write(f"[scan] {len(results)} devices visible...\n")

    raise TimeoutError("no matching peripheral found within scan timeout")


def list_peripherals(adapter: simplepyble.Adapter, prefix: str | None = None) -> int:
    """List visible peripherals on stdout.  Return 0 if any were seen."""
    label = f"prefix={prefix!r}" if prefix else "all devices"
    sys.stderr.write(f"scanning for {SCAN_DURATION_MS} ms ({label})...\n")
    results = scan(adapter, SCAN_DURATION_MS)
    if not results:
        sys.stderr.write("none seen\n")
        return 1

    prefix_l = prefix.lower() if prefix else None
    for peripheral in results:
        raw_identifier = _peripheral_identifier(peripheral)
        identifier = raw_identifier or "(no name)"
        try:
            connectable = peripheral.is_connectable()
        except Exception:  # noqa: BLE001 - listing must tolerate a bad result
            connectable = False
        try:
            rssi = peripheral.rssi()
        except Exception:  # noqa: BLE001
            rssi = None
        nus = _advertised_has_nus(peripheral)
        prefix_match = prefix_l is not None and raw_identifier.lower().startswith(prefix_l)
        if nus:
            marker = "*"
        elif prefix_match:
            marker = ">"
        else:
            marker = "+" if connectable else " "
        address = _peripheral_address(peripheral) or "(no address)"
        rssi_text = f"{rssi:4d}" if isinstance(rssi, int) else "   ?"
        print(f" {marker} {address}  {rssi_text} dBm  {identifier}")
    return 0


def _advertised_has_nus(peripheral: simplepyble.Peripheral) -> bool:
    try:
        return has_nus(peripheral)
    except Exception:  # noqa: BLE001 - advertised data is best effort
        return False


def _find_nus_service(peripheral: simplepyble.Peripheral) -> simplepyble.Service | None:
    """Return the first NUS service exposed by *peripheral*, if any."""
    for service in peripheral.services():
        if (service.uuid() or "").lower() == NUS_SVC_UUID.lower():
            return service
    return None


def _find_nus_characteristics(
    service: simplepyble.Service,
) -> tuple[simplepyble.Characteristic | None, simplepyble.Characteristic | None]:
    """Return the (RX, TX) characteristics of *service*.

    Missing characteristics are returned as ``None`` so callers can report a
    precise error instead of failing later with a generic platform exception.
    """
    rx: simplepyble.Characteristic | None = None
    tx: simplepyble.Characteristic | None = None
    for characteristic in service.characteristics():
        uuid = (characteristic.uuid() or "").lower()
        if uuid == NUS_RX_UUID.lower():
            rx = characteristic
        elif uuid == NUS_TX_UUID.lower():
            tx = characteristic
    return rx, tx


def _can_write_command(characteristic: simplepyble.Characteristic) -> bool:
    """Check whether *characteristic* supports write-without-response."""
    can_write_command = getattr(characteristic, "can_write_command", None)
    if callable(can_write_command):
        try:
            return bool(can_write_command())
        except Exception:  # noqa: BLE001 - fall back to capability strings
            pass
    capabilities = {str(capability).lower() for capability in (characteristic.capabilities() or ())}
    return "write_without_response" in capabilities or "write_command" in capabilities


def has_nus(peripheral: simplepyble.Peripheral) -> bool:
    """Check whether the peripheral exposes the NUS service.

    Before a connection, SimplePyBLE reports the advertised service UUIDs;
    after a connection it reports the discovered GATT table.
    """
    return _find_nus_service(peripheral) is not None


def detect_write_command(peripheral: simplepyble.Peripheral) -> bool:
    """Check if RX supports write-without-response (must be connected)."""
    service = _find_nus_service(peripheral)
    if service is None:
        return False
    rx, _ = _find_nus_characteristics(service)
    return rx is not None and _can_write_command(rx)


def send_rx(peripheral: simplepyble.Peripheral, data: bytes, use_write_command: bool) -> None:
    """Write one already-sized chunk to the NUS RX characteristic."""
    if use_write_command:
        peripheral.write_command(NUS_SVC_UUID, NUS_RX_UUID, data)
    else:
        peripheral.write_request(NUS_SVC_UUID, NUS_RX_UUID, data)


def _normalize_payload(data: bytes | bytearray | memoryview | str) -> bytes:
    if isinstance(data, bytes):
        return data
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    if isinstance(data, int):
        raise TypeError(
            f"data must be bytes, bytearray, memoryview, or str, got {type(data).__name__}"
        )
    try:
        return bytes(data)
    except (TypeError, ValueError):
        raise TypeError(
            f"data must be bytes, bytearray, memoryview, or str, got {type(data).__name__}"
        ) from None


def _normalize_payload_size(reported: int) -> int:
    """Sanitise the value returned by ``Peripheral.mtu()``.

    SimpleBLE reports the usable ATT payload, not the ATT MTU, despite the
    method name.  The BLE minimum is 20 bytes and a single attribute value is
    limited to 512 bytes.  Some backends occasionally return an underflowed
    value (for example 65533 on Linux when BlueZ has no MTU yet), so implausible
    reports fall back to the conservative default.
    """
    if reported < NUS_MTU_FALLBACK:
        return NUS_MTU_FALLBACK
    if reported <= MAX_ATT_PAYLOAD:
        return reported
    if reported <= MAX_PLAUSIBLE_PAYLOAD:
        # Already too large for one attribute value, but plausible enough to
        # be a backend quirk (e.g. Windows reporting 524); use the ATT limit.
        return MAX_ATT_PAYLOAD
    return NUS_MTU_FALLBACK


class NUSConnection:
    """A synchronous connection to a BLE peripheral exposing NUS.

    Typical use::

        from nus_client import connect

        with connect(name="My Device") as conn:
            conn.write(b"hello")
            reply = conn.read(timeout=5.0)

    ``write`` and ``read`` are blocking calls in the calling thread; the BLE
    stack's notification callback runs on a different thread and only appends
    to a thread-safe queue.  Separate :class:`NUSConnection` objects are
    independent and may be used from separate threads.
    """

    def __init__(self, peripheral: simplepyble.Peripheral):
        self.peripheral = peripheral
        self.tx_queue: queue.SimpleQueue[bytes] = queue.SimpleQueue()
        self.use_write_command = False
        self.chunk_size = NUS_MTU_FALLBACK
        self._opened = False
        self._write_lock = threading.Lock()

    def __enter__(self) -> NUSConnection:
        self.open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def open(self) -> None:
        """Connect, verify NUS, subscribe to TX, and prepare chunking.

        Calling :meth:`open` on an already open connection is a no-op.  If the
        link was lost, the connection is re-established and the subscription is
        renewed.  Any error during setup, including a failed connect, disconnects
        the peripheral before it is propagated, so a failed open does not leave
        a half-open link.  Buffered RX data is deliberately preserved; call
        :meth:`drain_tx` first if it should be discarded before reconnecting.
        """
        if self._opened and self._safe_is_connected():
            return

        was_opened = self._opened
        self._opened = False
        self.use_write_command = False
        self.chunk_size = NUS_MTU_FALLBACK

        try:
            self.peripheral.connect()
            service = _find_nus_service(self.peripheral)
            if service is None:
                raise RuntimeError("peripheral does not expose NUS")
            rx, tx = _find_nus_characteristics(service)
            if rx is None:
                raise RuntimeError("NUS service is missing the RX characteristic")
            if tx is None:
                raise RuntimeError("NUS service is missing the TX characteristic")

            self.chunk_size = _normalize_payload_size(self._read_mtu())

            if was_opened:
                self._unsubscribe_tx()
            try:
                self._subscribe_tx()
            except Exception as exc:  # noqa: BLE001 - add context and clean up
                raise RuntimeError(f"failed to subscribe to NUS TX notifications: {exc}") from exc

            try:
                self.use_write_command = _can_write_command(rx)
            except Exception:  # noqa: BLE001 - fall back to write-with-response
                self.use_write_command = False
        except BaseException:
            self._unsubscribe_tx()
            with contextlib.suppress(Exception):
                self.peripheral.disconnect()
            raise

        self._opened = True
        mode = "write-no-response" if self.use_write_command else "write-with-response"
        sys.stderr.write(f"connected; ATT payload {self.chunk_size}, RX {mode}.\n")

    def _read_mtu(self) -> int:
        """Return SimpleBLE's reported ATT payload, or 0 if unavailable."""
        try:
            return int(self.peripheral.mtu())
        except Exception:  # noqa: BLE001 - MTU is an optimisation, not required
            return 0

    def _subscribe_tx(self) -> None:
        def on_tx(data: bytes) -> None:
            try:
                payload = bytes(data)
            except Exception:  # noqa: BLE001 - never raise into the BLE stack
                return
            with contextlib.suppress(Exception):
                # A queue failure must never propagate into the BLE stack.
                self.tx_queue.put_nowait(payload)

        self.peripheral.notify(NUS_SVC_UUID, NUS_TX_UUID, on_tx)

    def _unsubscribe_tx(self) -> None:
        unsubscribe = getattr(self.peripheral, "unsubscribe", None)
        if not callable(unsubscribe):
            return
        with contextlib.suppress(Exception):
            unsubscribe(NUS_SVC_UUID, NUS_TX_UUID)

    def _safe_is_connected(self) -> bool:
        try:
            return bool(self.peripheral.is_connected())
        except Exception:  # noqa: BLE001 - a status query must not raise here
            return False

    def write(self, data: bytes | bytearray | memoryview | str) -> None:
        """Send *data* to the peripheral's NUS RX characteristic.

        The payload is split at the negotiated ATT payload size; every byte is
        sent exactly once and in order.  ``str`` is encoded as UTF-8.  Raises
        :class:`ConnectionError` when no connection is available, including
        when the link drops during the write.  Concurrent calls on one
        connection are serialized, so each call's chunks stay contiguous; the
        order between threads is not defined.
        """
        payload = _normalize_payload(data)
        if not payload:
            return
        with self._write_lock:
            self._write_payload(payload)

    def _write_payload(self, payload: bytes) -> None:
        if not self._safe_is_connected():
            raise ConnectionError("not connected")

        chunk_size = self.chunk_size
        if chunk_size < 1:
            chunk_size = NUS_MTU_FALLBACK
        delay = WRITE_CMD_DELAY_S if self.use_write_command else WRITE_REQ_DELAY_S
        offsets = range(0, len(payload), chunk_size)
        last = len(offsets) - 1

        for index, offset in enumerate(offsets):
            if not self._safe_is_connected():
                raise ConnectionError("connection lost during write")
            chunk = payload[offset : offset + chunk_size]
            try:
                send_rx(self.peripheral, chunk, self.use_write_command)
            except Exception as exc:
                if not self._safe_is_connected():
                    raise ConnectionError("connection lost during write") from exc
                raise
            if index < last:
                time.sleep(delay)

    def read(self, timeout: float | None = None) -> bytes:
        """Return all currently buffered received bytes, waiting if necessary.

        With ``timeout=None`` (the default) the call waits until data arrives
        or the connection is lost.  With a timeout in seconds it returns
        ``b""`` when the timeout expires first.  Notifications are coalesced
        into a byte stream; notification boundaries are not preserved.  Empty
        notifications do not terminate the wait.
        """
        if timeout is not None:
            timeout = float(timeout)
            if timeout < 0:
                raise ValueError("timeout must be >= 0")

        data = self.drain_tx()
        if data or timeout == 0:
            return data

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return self.drain_tx()
            wait = READ_POLL_S if remaining is None else min(READ_POLL_S, max(remaining, 0.001))
            try:
                item = self.tx_queue.get(timeout=wait)
            except queue.Empty:
                if not self._safe_is_connected():
                    return self.drain_tx()
                continue

            chunks = [item] if item else []
            while True:
                try:
                    extra = self.tx_queue.get_nowait()
                except queue.Empty:
                    break
                if extra:
                    chunks.append(extra)
            if chunks:
                return b"".join(chunks)
            # Only empty notifications arrived; keep waiting for real data.
            if not self._safe_is_connected():
                return self.drain_tx()

    def drain_tx(self) -> bytes:
        """Return all buffered received bytes without blocking."""
        chunks = []
        while True:
            try:
                chunk = self.tx_queue.get_nowait()
            except queue.Empty:
                break
            if chunk:
                chunks.append(chunk)
        return b"".join(chunks)

    def is_connected(self) -> bool:
        """Return whether the underlying BLE link is currently up."""
        return self._safe_is_connected()

    def close(self) -> None:
        """Unsubscribe, disconnect, and release this connection's resources.

        Safe to call more than once and safe to call before :meth:`open`.
        Already received notifications stay available through
        :meth:`drain_tx`/:meth:`read`; closing never discards them.
        """
        was_opened = self._opened
        self._opened = False
        if not was_opened and not self._safe_is_connected():
            return
        self._unsubscribe_tx()
        was_connected = self._safe_is_connected()
        with contextlib.suppress(Exception):
            self.peripheral.disconnect()
        if was_opened and was_connected and CLOSE_DELAY_S > 0:
            time.sleep(CLOSE_DELAY_S)

    def __repr__(self) -> str:
        return f"<NUSConnection connected={self._safe_is_connected()} chunk_size={self.chunk_size}>"


def connect(
    *,
    name: str | None = None,
    addr: str | None = None,
    prefix: str | None = None,
    timeout: float = 12.0,
    adapter: simplepyble.Adapter | None = None,
) -> NUSConnection:
    """Scan for a peripheral, connect, and return an open :class:`NUSConnection`.

    Exactly one of *name*, *addr*, or *prefix* must be provided.  If *adapter*
    is omitted a usable BLE adapter is selected automatically.  On any failure
    no connection is left open.
    """
    if sum(bool(value) for value in (name, addr, prefix)) != 1:
        raise ValueError("specify exactly one of name, addr, or prefix")
    if adapter is None:
        adapter = get_adapter()
    peripheral = pick_peripheral(adapter, name=name, addr=addr, prefix=prefix, timeout=timeout)
    connection = NUSConnection(peripheral)
    connection.open()
    return connection
