"""The Overview CPU chart is filled with the stored minute samples before the first live reading.

A new Studio process (sign-in on the server, restart_server on the desktop) has no live CPU readings yet, while the
metrics sampler / collector has kept one sample a minute all along: those fill the start of the 15-minute window.
"""

from __future__ import annotations

import time

import pytest

from singlestore_mcp import history_store, metrics_store
from singlestore_mcp.apps import cluster_monitor as cm


@pytest.fixture
def stored(monkeypatch):
    calls = {"n": 0, "points": []}

    def fake_history(range_key="1h"):
        calls["n"] += 1
        return {"bucket_s": 60, "points": calls["points"]}

    monkeypatch.setattr(metrics_store, "history", fake_history)
    monkeypatch.setattr(history_store, "source_id", lambda: "s2:3306")
    monkeypatch.setitem(cm._backfill_cache, "at", 0.0)
    monkeypatch.setitem(cm._backfill_cache, "source", None)
    return calls


def _minute_points(now: float, minutes: int) -> list[dict]:
    start = int(now // 60 * 60) - minutes * 60
    return [{"t": start + i * 60, "cpu": {"1": 10.0 + i}, "mem": {}} for i in range(minutes)]


def test_fills_the_window_before_the_first_live_reading(stored):
    now = time.time()
    stored["points"] = _minute_points(now, 30)
    live = [{"t": now - 20, "cpu": {"1": 50.0}}, {"t": now, "cpu": {"1": 55.0}}]
    got = cm.history_backfill(live)
    assert got, "stored minutes should fill the empty part of the window"
    assert all(now - cm._HISTORY_SECONDS <= p["t"] < live[0]["t"] for p in got)
    assert [p["t"] for p in got] == sorted(p["t"] for p in got)
    assert set(got[0]) == {"t", "cpu"}            # CPU only; the IO charts keep their live readings
    assert 12 <= len(got) <= 15                    # ~one point a minute over 15 minutes


def test_no_live_readings_yet_uses_the_whole_window(stored):
    now = time.time()
    stored["points"] = _minute_points(now, 20)
    got = cm.history_backfill([])
    assert got and got[0]["t"] >= now - cm._HISTORY_SECONDS


def test_nothing_when_live_readings_cover_the_window(stored):
    now = time.time()
    stored["points"] = _minute_points(now, 30)
    live = [{"t": now - cm._HISTORY_SECONDS + 30, "cpu": {"1": 1.0}}, {"t": now, "cpu": {"1": 2.0}}]
    assert cm.history_backfill(live) == []
    assert stored["n"] == 0                        # no store read while the live history is full


def test_cached_per_cluster(stored, monkeypatch):
    now = time.time()
    stored["points"] = _minute_points(now, 20)
    cm.history_backfill([])
    cm.history_backfill([])
    assert stored["n"] == 1
    monkeypatch.setattr(history_store, "source_id", lambda: "other:3306")
    cm.history_backfill([])
    assert stored["n"] == 2                        # another cluster: read again


def test_store_errors_leave_the_chart_live_only(monkeypatch):
    def boom(range_key="1h"):
        raise RuntimeError("collector away")

    monkeypatch.setattr(metrics_store, "history", boom)
    monkeypatch.setattr(history_store, "source_id", lambda: "s2:3306")
    monkeypatch.setitem(cm._backfill_cache, "at", 0.0)
    monkeypatch.setitem(cm._backfill_cache, "source", None)
    assert cm.history_backfill([]) == []
