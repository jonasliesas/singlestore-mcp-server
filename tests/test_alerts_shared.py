"""Alerts offline: processes sharing one alerts file check the cluster once per interval, not once each."""

from __future__ import annotations

import time

import pytest

from singlestore_mcp import alerts, history_store


@pytest.fixture(autouse=True)
def _home(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(alerts, "_state", {})
    monkeypatch.setattr(alerts, "_mtime", None)
    monkeypatch.setattr(history_store, "source_id", lambda: "zeus:3306")


def _stamp(seconds_ago: float) -> None:
    with alerts._lock:
        alerts._load()
        alerts._state.setdefault("checked_at", {})["zeus:3306"] = time.time() - seconds_ago
        alerts._save()
    alerts._mtime = None  # as another process: it reads the file again


def test_a_check_by_another_process_this_interval_is_enough() -> None:
    assert not alerts._checked_lately(60)  # never checked
    _stamp(10)
    assert alerts._checked_lately(60)
    assert alerts._status["last_check"] is not None
    _stamp(55)  # most of an interval ago: this process' turn
    assert not alerts._checked_lately(60)


def test_the_stamp_survives_a_reload_of_the_file() -> None:
    _stamp(5)
    alerts._state = {}
    alerts._mtime = None
    with alerts._lock:
        alerts._load()
        assert "zeus:3306" in alerts._state["checked_at"]
