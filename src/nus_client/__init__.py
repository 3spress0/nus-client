"""BLE NUS client: synchronous Python API, interactive terminal, and PTY bridge.

The package exposes a reusable API for applications that need to drive a NUS
peripheral directly::

    from nus_client import connect

    with connect(name="My Device") as conn:
        conn.write(b"hello")
        reply = conn.read(timeout=5.0)

See :class:`nus_client.client.NUSConnection` for details.
"""

from .client import (
    NUS_RX_UUID,
    NUS_SERVICE_UUID,
    NUS_SVC_UUID,
    NUS_TX_UUID,
    NUSConnection,
    connect,
    detect_write_command,
    get_adapter,
    has_nus,
    list_peripherals,
    pick_peripheral,
    scan,
    send_rx,
)

__version__ = "0.1.1"

__all__ = [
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
]
