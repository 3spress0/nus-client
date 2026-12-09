"""Interactive raw-terminal mode — stdin keystrokes over BLE, TX to stdout."""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import time

from nus_client.client import NUSConnection

EXIT_KEY = 0x1D  # Ctrl-]

_IS_WINDOWS = sys.platform == "win32"


def _enable_raw_stdin() -> list | None:
    if _IS_WINDOWS or not sys.stdin.isatty():
        return None
    import termios  # type: ignore[import-not-found]
    import tty  # type: ignore[import-not-found]

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)  # type: ignore[attr-defined]
    tty.setraw(fd)  # type: ignore[attr-defined]
    return list(saved)


def _restore_stdin(saved: list | None) -> None:
    if saved is None:
        return
    import termios  # type: ignore[import-not-found]

    set_attributes = termios.tcsetattr  # type: ignore[attr-defined]
    drain_output = termios.TCSADRAIN  # type: ignore[attr-defined]
    with contextlib.suppress(Exception):
        set_attributes(sys.stdin.fileno(), drain_output, saved)


def _ignore_sigint() -> object | None:
    """Ignore SIGINT for the duration of interactive mode.

    Returns the previous handler so it can be restored, or ``None`` when the
    process is not running in the main thread (where signal handlers may not
    be installed).
    """
    try:
        return signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:
        return None


def _restore_sigint(previous: object | None) -> None:
    if previous is None:
        return
    with contextlib.suppress(Exception):
        signal.signal(signal.SIGINT, previous)  # type: ignore[arg-type]


def _run_posix(conn: NUSConnection) -> None:
    import select

    saved_termios = _enable_raw_stdin()
    previous_sigint = _ignore_sigint()

    try:
        while conn.is_connected():
            data = conn.drain_tx()
            if data:
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()

            readable, _, _ = select.select([sys.stdin], [], [], 0.05)
            if not readable:
                continue

            chunk = os.read(sys.stdin.fileno(), 4096)
            if not chunk:
                break

            if EXIT_KEY in chunk:
                index = chunk.index(bytes([EXIT_KEY]))
                if index > 0:
                    conn.write(chunk[:index])
                break

            conn.write(chunk)
    finally:
        _restore_stdin(saved_termios)
        _restore_sigint(previous_sigint)


def _run_windows(conn: NUSConnection) -> None:
    import msvcrt  # type: ignore[import-not-found]

    kbhit = msvcrt.kbhit  # type: ignore[attr-defined]
    getch = msvcrt.getch  # type: ignore[attr-defined]

    while conn.is_connected():
        data = conn.drain_tx()
        if data:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

        if not kbhit():
            time.sleep(0.05)
            continue

        char: bytes = getch()
        if char == b"\xe0" or char == b"\x00":
            extended: bytes = getch()
            conn.write(char + extended)
            continue

        if char[0] == EXIT_KEY:
            break

        conn.write(char)


def run_interactive(conn: NUSConnection) -> None:
    """Run the raw-terminal loop until Ctrl-] or disconnect."""
    sys.stderr.write("Ctrl-] to exit.\n")
    if _IS_WINDOWS:
        _run_windows(conn)
    else:
        _run_posix(conn)
