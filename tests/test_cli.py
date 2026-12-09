"""Tests for CLI argument parsing and helpers (no BLE hardware needed)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

import nus_client.cli as cli
import nus_client.interactive as interactive
import nus_client.pty_bridge as pty_bridge
from nus_client import __version__
from nus_client.client import NUS_MTU_FALLBACK, NUS_RX_UUID, NUS_SVC_UUID, NUS_TX_UUID
from tests.fakes import FakeAdapter, FakePeripheral


def test_version_string():
    assert __version__


def test_uuid_format():
    for uuid in (NUS_SVC_UUID, NUS_RX_UUID, NUS_TX_UUID):
        parts = uuid.split("-")
        assert len(parts) == 5


def test_mtu_is_positive():
    assert NUS_MTU_FALLBACK > 0


def test_cli_scan_no_adapter():
    with patch("nus_client.cli.get_adapter", side_effect=RuntimeError("no BLE adapter available")):
        from nus_client.cli import main

        rc = main(["--scan"])
        assert rc == 1


def test_cli_version(capsys):
    from nus_client.cli import main

    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert __version__ in captured.out


class TestNUSConnection:
    def test_drain_tx_empty(self):
        from nus_client.client import NUSConnection

        peripheral = MagicMock()
        conn = NUSConnection(peripheral)
        assert conn.drain_tx() == b""

    def test_drain_tx_with_data(self):
        from nus_client.client import NUSConnection

        peripheral = MagicMock()
        conn = NUSConnection(peripheral)
        conn.tx_queue.put(b"hello")
        conn.tx_queue.put(b" world")
        assert conn.drain_tx() == b"hello world"

    def test_write_chunks_at_mtu(self):
        from nus_client.client import NUSConnection

        peripheral = MagicMock()
        conn = NUSConnection(peripheral)
        conn.use_write_command = True

        data = b"A" * 50
        conn.write(data)

        calls = peripheral.write_command.call_args_list
        assert len(calls) == 3  # 20 + 20 + 10
        assert calls[0].args == (NUS_SVC_UUID, NUS_RX_UUID, data[:20])
        assert calls[1].args == (NUS_SVC_UUID, NUS_RX_UUID, data[20:40])
        assert calls[2].args == (NUS_SVC_UUID, NUS_RX_UUID, data[40:])

    def test_write_uses_request_when_not_command(self):
        from nus_client.client import NUSConnection

        peripheral = MagicMock()
        conn = NUSConnection(peripheral)
        conn.use_write_command = False

        conn.write(b"hi")
        peripheral.write_request.assert_called_once()
        peripheral.write_command.assert_not_called()

    def test_is_connected_delegates(self):
        from nus_client.client import NUSConnection

        peripheral = MagicMock()
        peripheral.is_connected.return_value = True
        conn = NUSConnection(peripheral)
        assert conn.is_connected() is True

    def test_close_tolerates_errors(self, no_sleep):
        from nus_client.client import NUSConnection

        peripheral = MagicMock()
        peripheral.unsubscribe.side_effect = Exception("already unsubscribed")
        peripheral.disconnect.side_effect = Exception("already disconnected")
        conn = NUSConnection(peripheral)
        conn.close()


# ---------------------------------------------------------------------------
# CLI compatibility and end-to-end command flow (mocked BLE)
# ---------------------------------------------------------------------------


def _patch_adapter(monkeypatch: pytest.MonkeyPatch, adapter: FakeAdapter) -> None:
    monkeypatch.setattr(cli, "get_adapter", lambda: adapter)


def _patch_interactive(monkeypatch: pytest.MonkeyPatch, action=None) -> list:
    calls = []

    def fake(conn):
        calls.append(conn)
        if action is not None:
            action(conn)

    monkeypatch.setattr(interactive, "run_interactive", fake)
    return calls


def test_cli_scan_lists_devices(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001", rssi=-42)
    other = FakePeripheral(identifier="not-nus", address="AA:BB:CC:DD:EE:02", services=(), rssi=-70)
    _patch_adapter(monkeypatch, FakeAdapter([target, other]))
    assert cli.main(["--scan"]) == 0
    out = capsys.readouterr().out
    assert "AEGIS-Pico-001" in out
    assert "not-nus" in out
    assert "*" in out


def test_cli_scan_empty_returns_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_adapter(monkeypatch, FakeAdapter())
    assert cli.main(["--scan"]) == 1
    assert "none seen" in capsys.readouterr().err


def test_cli_scan_adapter_error_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    adapter = FakeAdapter()
    adapter.scan_for = lambda duration: (_ for _ in ()).throw(RuntimeError("radio off"))
    _patch_adapter(monkeypatch, adapter)
    assert cli.main(["--scan"]) == 1
    assert "scan failed" in capsys.readouterr().err


def test_cli_requires_a_selector(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []

    def fail_if_called():
        calls.append(True)
        raise AssertionError("get_adapter must not be needed to validate arguments")

    monkeypatch.setattr(cli, "get_adapter", fail_if_called)
    assert cli.main([]) == 1
    err = capsys.readouterr().err
    assert "specify --name" in err
    assert calls == []


@pytest.mark.parametrize("selector", ["name", "addr", "prefix"])
def test_cli_connects_by_selector_and_closes(
    no_sleep: None,
    monkeypatch: pytest.MonkeyPatch,
    selector: str,
) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001", address="AA:BB:CC:DD:EE:01")
    adapter = FakeAdapter([FakePeripheral(identifier="other"), target])
    _patch_adapter(monkeypatch, adapter)
    states = []
    calls = _patch_interactive(monkeypatch, lambda conn: states.append(conn.is_connected()))
    value = {
        "name": target.identifier(),
        "addr": target.address().lower(),
        "prefix": "AEGIS",
    }[selector]
    assert cli.main([f"--{selector}", value]) == 0
    assert len(calls) == 1
    assert states == [True]
    assert target.connected is False
    assert target.disconnect_calls == 1


def test_cli_name_is_case_insensitive(no_sleep: None, monkeypatch: pytest.MonkeyPatch) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    _patch_adapter(monkeypatch, FakeAdapter([target]))
    calls = _patch_interactive(monkeypatch)
    assert cli.main(["--name", "aegis-pico-001"]) == 0
    assert len(calls) == 1


def test_cli_timeout_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_adapter(monkeypatch, FakeAdapter())
    assert cli.main(["--name", "missing", "--timeout", "0.01"]) == 1
    assert "no matching peripheral" in capsys.readouterr().err


def test_cli_negative_timeout_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_adapter(monkeypatch, FakeAdapter())
    assert cli.main(["--name", "missing", "--timeout", "-1"]) == 1
    assert "timeout must be >= 0" in capsys.readouterr().err


def test_cli_keyboard_interrupt_exits_130_and_closes(
    no_sleep: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    _patch_adapter(monkeypatch, FakeAdapter([target]))

    def interrupt(conn):
        raise KeyboardInterrupt

    _patch_interactive(monkeypatch, interrupt)
    assert cli.main(["--name", target.identifier()]) == 130
    assert target.connected is False
    assert target.disconnect_calls == 1


def test_cli_open_failure_is_reported(
    no_sleep: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001", services=[])
    _patch_adapter(monkeypatch, FakeAdapter([target]))
    calls = _patch_interactive(monkeypatch)
    assert cli.main(["--name", target.identifier()]) == 1
    assert "failed to connect" in capsys.readouterr().err
    assert calls == []
    assert target.connected is False
    assert target.disconnect_calls == 1


def test_cli_keyboard_interrupt_during_open_exits_130(
    no_sleep: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    target.fail_connect = KeyboardInterrupt()
    _patch_adapter(monkeypatch, FakeAdapter([target]))
    calls = _patch_interactive(monkeypatch)
    assert cli.main(["--name", target.identifier()]) == 130
    assert "interrupted" in capsys.readouterr().err
    assert calls == []
    assert target.disconnect_calls == 1


def test_cli_pty_is_rejected_on_unsupported_platform(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_pty_supported", lambda: False)

    def fail_get_adapter():
        raise AssertionError("adapter must not be touched")

    monkeypatch.setattr(cli, "get_adapter", fail_get_adapter)
    assert cli.main(["--pty", "--name", "AEGIS-Pico-001"]) == 1
    assert "--pty is not supported" in capsys.readouterr().err


def test_cli_pty_uses_bridge_and_closes(no_sleep: None, monkeypatch: pytest.MonkeyPatch) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    _patch_adapter(monkeypatch, FakeAdapter([target]))
    monkeypatch.setattr(cli, "_pty_supported", lambda: True)
    calls = []

    def fake_run_pty(conn):
        calls.append(conn)
        assert conn.is_connected() is True

    monkeypatch.setattr(pty_bridge, "run_pty", fake_run_pty)
    assert cli.main(["--pty", "--name", target.identifier()]) == 0
    assert len(calls) == 1
    assert target.connected is False
    assert target.disconnect_calls == 1


def test_cli_pty_error_is_reported(
    no_sleep: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    _patch_adapter(monkeypatch, FakeAdapter([target]))
    monkeypatch.setattr(cli, "_pty_supported", lambda: True)
    monkeypatch.setattr(
        pty_bridge, "run_pty", lambda conn: (_ for _ in ()).throw(RuntimeError("no pty"))
    )
    assert cli.main(["--pty", "--name", target.identifier()]) == 1
    assert "session ended" in capsys.readouterr().err
    assert target.connected is False


def test_cli_connection_loss_is_reported(
    no_sleep: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = FakePeripheral(identifier="AEGIS-Pico-001")
    _patch_adapter(monkeypatch, FakeAdapter([target]))

    def lose_connection(conn):
        raise ConnectionError("link lost")

    _patch_interactive(monkeypatch, lose_connection)
    assert cli.main(["--name", target.identifier()]) == 1
    assert "session ended: link lost" in capsys.readouterr().err
    assert target.connected is False
    assert target.disconnect_calls == 1
