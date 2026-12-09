"""PTY bridge — expose BLE NUS as a pseudo-terminal device.

Third-party tools (minicom, screen, picocom, or any serial library) can
open the printed PTY path and communicate with the BLE peripheral as if
it were a local serial port.
"""

from __future__ import annotations

import contextlib
import errno
import os
import select
import signal
import sys
import threading
import time

from nus_client.client import NUSConnection

_SIGNAL_ERRORS = (ValueError, OSError)


def _pty_platform_supported() -> bool:
    """PTY mode relies on POSIX pseudo-terminals."""
    return os.name == "posix"


def _install_stop_handlers(stop: threading.Event) -> list[tuple[int, object]]:
    """Install SIGINT/SIGTERM handlers that set *stop*.

    Returns the previous handlers so they can be restored.  Signal handlers
    can only be installed from the main thread; if that is not possible the
    PTY still works, it just cannot be stopped with Ctrl-C.
    """

    def on_signal(signum: int, frame: object) -> None:
        stop.set()

    saved: list[tuple[int, object]] = []
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous = signal.signal(signum, on_signal)
        except _SIGNAL_ERRORS:
            continue
        saved.append((signum, previous))
    return saved


def _restore_handlers(saved: list[tuple[int, object]]) -> None:
    for signum, previous in saved:
        with contextlib.suppress(Exception):
            signal.signal(signum, previous)  # type: ignore[arg-type]


def _set_slave_raw(fd: int) -> None:
    """Disable canonical mode, echo, and newline translation on the PTY slave."""
    import tty  # type: ignore[import-not-found]

    tty.setraw(fd)  # type: ignore[attr-defined]


def _write_all(fd: int, data: bytes) -> None:
    """Write all of *data* to *fd*, handling partial terminal writes."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("PTY write made no progress")
        view = view[written:]


def run_pty(conn: NUSConnection) -> None:
    """Expose *conn* on a pseudo-terminal until disconnect or SIGINT/SIGTERM."""
    if not _pty_platform_supported():
        raise RuntimeError("PTY mode requires a POSIX platform")

    stop = threading.Event()
    saved_handlers = _install_stop_handlers(stop)
    master_fd: int | None = None
    slave_fd: int | None = None

    try:
        master_fd, slave_fd = os.openpty()  # type: ignore[attr-defined]
        _set_slave_raw(slave_fd)
        slave_path = os.ttyname(slave_fd)  # type: ignore[attr-defined]

        sys.stderr.write(f"PTY ready: {slave_path}\n")
        sys.stderr.write("Ctrl-C to exit.\n")
        print(slave_path)
        sys.stdout.flush()

        while conn.is_connected() and not stop.is_set():
            tx_data = conn.drain_tx()
            if tx_data:
                try:
                    _write_all(master_fd, tx_data)
                except OSError:
                    break

            readable, _, _ = select.select([master_fd], [], [], 0.05)
            if not readable:
                continue

            try:
                chunk = os.read(master_fd, 4096)
            except OSError as exc:
                # EIO means the external application closed its slave fd.
                if exc.errno == errno.EIO:
                    break
                time.sleep(0.1)
                continue

            if not chunk:
                break

            conn.write(chunk)
    finally:
        if master_fd is not None:
            with contextlib.suppress(OSError):
                os.close(master_fd)
        if slave_fd is not None:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
        _restore_handlers(saved_handlers)
