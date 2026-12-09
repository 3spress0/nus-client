"""Tests for the PTY bridge logic (fds are mocked, so this runs anywhere)."""

from __future__ import annotations

import errno
import signal
import sys
import types

import pytest

import nus_client.pty_bridge as pty_bridge


class FakeConn:
    def __init__(self, *, connected: bool = True, tx: list[bytes] | None = None):
        self.connected = connected
        self.tx = list(tx or [])
        self.writes: list[bytes] = []
        self.drain_calls = 0

    def is_connected(self) -> bool:
        return self.connected

    def drain_tx(self) -> bytes:
        self.drain_calls += 1
        return self.tx.pop(0) if self.tx else b""

    def write(self, data: bytes) -> None:
        self.writes.append(data)


def test_run_pty_rejects_non_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pty_bridge, "_pty_platform_supported", lambda: False)
    with pytest.raises(RuntimeError, match="POSIX"):
        pty_bridge.run_pty(FakeConn())  # type: ignore[arg-type]


def test_set_slave_raw_uses_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    fake_tty = types.ModuleType("tty")
    fake_tty.setraw = lambda fd: calls.append(fd)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tty", fake_tty)
    pty_bridge._set_slave_raw(7)
    assert calls == [7]


def test_write_all_handles_partial_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[bytes] = []

    def fake_write(fd: int, data: memoryview) -> int:
        count = min(2, len(data))
        written.append(bytes(data[:count]))
        return count

    monkeypatch.setattr(pty_bridge.os, "write", fake_write)
    pty_bridge._write_all(5, b"abcd")
    assert written == [b"ab", b"cd"]


def test_write_all_rejects_zero_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pty_bridge.os, "write", lambda fd, data: 0)
    with pytest.raises(OSError, match="no progress"):
        pty_bridge._write_all(5, b"data")


def test_run_pty_forwards_both_directions_and_closes_fds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = FakeConn(tx=[b"from-ble"])
    closed: list[int] = []
    written: list[tuple[int, bytes]] = []
    raw_calls: list[int] = []

    monkeypatch.setattr(pty_bridge, "_pty_platform_supported", lambda: True)
    monkeypatch.setattr(pty_bridge, "_set_slave_raw", raw_calls.append)
    monkeypatch.setattr(pty_bridge.os, "openpty", lambda: (10, 11), raising=False)
    monkeypatch.setattr(pty_bridge.os, "ttyname", lambda fd: "/dev/fakepty", raising=False)
    monkeypatch.setattr(pty_bridge.os, "close", closed.append)
    monkeypatch.setattr(
        pty_bridge.os, "write", lambda fd, data: written.append((fd, bytes(data))) or len(data)
    )
    reads = [b"from-tool", OSError(errno.EIO, "closed")]

    def fake_read(fd, size):
        item = reads.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(pty_bridge.os, "read", fake_read)
    monkeypatch.setattr(
        pty_bridge.select,
        "select",
        lambda r, w, x, timeout: ([10], [], []),
    )
    before_int = signal.getsignal(signal.SIGINT)
    before_term = signal.getsignal(signal.SIGTERM)

    pty_bridge.run_pty(conn)  # type: ignore[arg-type]

    assert written == [(10, b"from-ble")]
    assert conn.writes == [b"from-tool"]
    assert closed == [10, 11]
    assert raw_calls == [11]
    assert "/dev/fakepty" in capsys.readouterr().out
    assert signal.getsignal(signal.SIGINT) == before_int
    assert signal.getsignal(signal.SIGTERM) == before_term


def test_run_pty_cleans_up_when_read_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn()
    closed: list[int] = []
    monkeypatch.setattr(pty_bridge, "_pty_platform_supported", lambda: True)
    monkeypatch.setattr(pty_bridge, "_set_slave_raw", lambda fd: None)
    monkeypatch.setattr(pty_bridge.os, "openpty", lambda: (12, 13), raising=False)
    monkeypatch.setattr(pty_bridge.os, "ttyname", lambda fd: "/dev/fakepty", raising=False)
    monkeypatch.setattr(pty_bridge.os, "close", closed.append)
    monkeypatch.setattr(pty_bridge.os, "write", lambda fd, data: len(data))
    monkeypatch.setattr(
        pty_bridge.os,
        "read",
        lambda fd, size: (_ for _ in ()).throw(ValueError("bad read")),
    )
    monkeypatch.setattr(
        pty_bridge.select,
        "select",
        lambda r, w, x, timeout: ([12], [], []),
    )
    with pytest.raises(ValueError, match="bad read"):
        pty_bridge.run_pty(conn)  # type: ignore[arg-type]
    assert closed == [12, 13]


def test_run_pty_stop_event_is_local_to_each_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Ctrl-C in one invocation must not make the next invocation exit."""
    conn = FakeConn()
    handlers: dict[int, object] = {}
    closed: list[int] = []

    def fake_signal(signum, handler):
        handlers[signum] = handler
        return signal.SIG_DFL

    def fake_select(r, w, x, timeout):
        handlers[signal.SIGINT](signal.SIGINT, None)  # type: ignore[operator]
        return ([], [], [])

    monkeypatch.setattr(pty_bridge, "_pty_platform_supported", lambda: True)
    monkeypatch.setattr(pty_bridge, "_set_slave_raw", lambda fd: None)
    monkeypatch.setattr(pty_bridge.os, "openpty", lambda: (20, 21), raising=False)
    monkeypatch.setattr(pty_bridge.os, "ttyname", lambda fd: "/dev/fakepty", raising=False)
    monkeypatch.setattr(pty_bridge.os, "close", closed.append)
    monkeypatch.setattr(pty_bridge.signal, "signal", fake_signal)
    monkeypatch.setattr(pty_bridge.select, "select", fake_select)

    pty_bridge.run_pty(conn)  # type: ignore[arg-type]
    pty_bridge.run_pty(conn)  # type: ignore[arg-type]

    assert conn.drain_calls == 2
    assert closed == [20, 21, 20, 21]
