from __future__ import annotations

import pytest

import nus_client.client as client


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove the arbitrary inter-chunk and close delays from tests."""
    monkeypatch.setattr(client, "WRITE_CMD_DELAY_S", 0.0)
    monkeypatch.setattr(client, "WRITE_REQ_DELAY_S", 0.0)
    monkeypatch.setattr(client, "CLOSE_DELAY_S", 0.0)
