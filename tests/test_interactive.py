"""Tests for interactive terminal mode without a real BLE link or TTY."""

from __future__ import annotations

import signal
import sys
import types

import pytest

import nus_client.interactive as interactive


class FakeStdin:
    def __init__(self, *, tty: bool = False):
        self._tty = tty

    def fileno(self) -> int:
        return 0

    def isatty(self) -> bool:
        return self._tty


class FakeStdoutBuffer:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    def flush(self) -> None:
        pass


class FakeStdout:
    def __init__(self) -> None:
        self.buffer = FakeStdoutBuffer()


class FakeConn:
    def __init__(self, *, connected: bool = True, tx: list[bytes] | None = None):
        self.connected = connected
        self.tx = list(tx or [])
        self.writes: list[bytes] = []

    def is_connected(self) -> bool:
        return self.connected

    def drain_tx(self) -> bytes:
        return self.tx.pop(0) if self.tx else b""

    def write(self, data: bytes) -> None:
        self.writes.append(data)


def test_run_interactive_dispatches_to_posix(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []
    monkeypatch.setattr(interactive, "_IS_WINDOWS", False)
    monkeypatch.setattr(interactive, "_run_posix", lambda conn: calls.append(conn))
    conn = FakeConn()
    interactive.run_interactive(conn)  # type: ignore[arg-type]
    assert calls == [conn]
    assert "Ctrl-]" in capsys.readouterr().err


def test_run_interactive_dispatches_to_windows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []
    monkeypatch.setattr(interactive, "_IS_WINDOWS", True)
    monkeypatch.setattr(interactive, "_run_windows", lambda conn: calls.append(conn))
    conn = FakeConn()
    interactive.run_interactive(conn)  # type: ignore[arg-type]
    assert calls == [conn]
    assert "Ctrl-]" in capsys.readouterr().err


def test_run_posix_forwards_tx_and_handles_exit_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn(tx=[b"tx-data"])
    stdin = FakeStdin()
    stdout = FakeStdout()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(interactive.os, "read", lambda fd, size: b"hi\x1d")
    monkeypatch.setattr(__import__("select"), "select", lambda r, w, x, timeout: (r, [], []))
    before = signal.getsignal(signal.SIGINT)
    interactive._run_posix(conn)  # type: ignore[arg-type]

    assert bytes(stdout.buffer.data) == b"tx-data"
    assert conn.writes == [b"hi"]
    assert signal.getsignal(signal.SIGINT) == before


def test_run_posix_exits_on_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConn()
    monkeypatch.setattr(sys, "stdin", FakeStdin())
    monkeypatch.setattr(sys, "stdout", FakeStdout())
    monkeypatch.setattr(interactive.os, "read", lambda fd, size: b"")
    monkeypatch.setattr(__import__("select"), "select", lambda r, w, x, timeout: (r, [], []))
    interactive._run_posix(conn)  # type: ignore[arg-type]
    assert conn.writes == []


def test_run_posix_exit_key_at_start_is_not_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn()
    monkeypatch.setattr(sys, "stdin", FakeStdin())
    monkeypatch.setattr(sys, "stdout", FakeStdout())
    monkeypatch.setattr(interactive.os, "read", lambda fd, size: b"\x1d")
    monkeypatch.setattr(__import__("select"), "select", lambda r, w, x, timeout: (r, [], []))
    interactive._run_posix(conn)  # type: ignore[arg-type]
    assert conn.writes == []


def test_run_posix_restores_sigint_after_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn()
    monkeypatch.setattr(sys, "stdin", FakeStdin())
    monkeypatch.setattr(sys, "stdout", FakeStdout())

    def boom(fd, size):
        raise RuntimeError("read failed")

    monkeypatch.setattr(interactive.os, "read", boom)
    monkeypatch.setattr(__import__("select"), "select", lambda r, w, x, timeout: (r, [], []))
    before = signal.getsignal(signal.SIGINT)
    with pytest.raises(RuntimeError, match="read failed"):
        interactive._run_posix(conn)  # type: ignore[arg-type]
    assert signal.getsignal(signal.SIGINT) == before


def test_run_windows_forwards_normal_and_extended_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn()
    keys = [b"a", b"\xe0", b"H", b"\x1d"]

    fake_msvcrt = types.ModuleType("msvcrt")
    fake_msvcrt.kbhit = lambda: True  # type: ignore[attr-defined]
    fake_msvcrt.getch = lambda: keys.pop(0)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(sys, "stdout", FakeStdout())

    interactive._run_windows(conn)  # type: ignore[arg-type]
    assert conn.writes == [b"a", b"\xe0H"]


def test_run_windows_stops_when_disconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn(connected=False)
    fake_msvcrt = types.ModuleType("msvcrt")
    fake_msvcrt.kbhit = lambda: True  # type: ignore[attr-defined]
    fake_msvcrt.getch = lambda: pytest.fail("getch must not be called")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    interactive._run_windows(conn)  # type: ignore[arg-type]
    assert conn.writes == []


def test_enable_raw_stdin_is_noop_for_non_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interactive, "_IS_WINDOWS", False)
    monkeypatch.setattr(sys, "stdin", FakeStdin(tty=False))
    assert interactive._enable_raw_stdin() is None


def test_restore_stdin_accepts_none() -> None:
    interactive._restore_stdin(None)
