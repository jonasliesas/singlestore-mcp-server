"""Query History reuses the plan cache and trace state for a while (every MV_ read asks all nodes); "Full refresh"
(``fresh``) reads them again, and failed reads are never kept."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from singlestore_mcp.apps import query_history as qh


@pytest.fixture()
def cache(monkeypatch: pytest.MonkeyPatch) -> dict:
    who = {"source": "s2.example:3306", "user": "alice"}
    monkeypatch.setattr(qh.history_store, "source_id", lambda: who["source"])
    from singlestore_mcp import connections

    monkeypatch.setattr(connections, "active", lambda: SimpleNamespace(user=who["user"]))
    clock = {"t": 1000.0}
    monkeypatch.setattr(qh.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(qh, "_cache", {})
    return {"who": who, "clock": clock}


def _reader(values: list) -> tuple[list, object]:
    calls: list = []

    def read():
        calls.append(1)
        return values[len(calls) - 1]
    return calls, read


def test_reused_until_stale_or_fresh(cache: dict) -> None:
    calls, read = _reader([["p1"], ["p2"], ["p3"]])
    assert qh._cached("plans", 60, False, read) == (["p1"], 0.0)
    cache["clock"]["t"] += 30
    assert qh._cached("plans", 60, False, read) == (["p1"], 30.0), "reused within the minute, with its age"
    assert qh._cached("plans", 60, True, read) == (["p2"], 0.0), "Full refresh reads again"
    cache["clock"]["t"] += 61
    assert qh._cached("plans", 60, False, read) == (["p3"], 0.0), "stale: read again"
    assert len(calls) == 3


def test_failed_reads_are_not_kept(cache: dict) -> None:
    calls, read = _reader([None, ["ok"]])
    assert qh._cached("plans", 60, False, read) == (None, 0.0)
    assert qh._cached("plans", 60, False, read) == (["ok"], 0.0)
    calls, read = _reader([{"error": "no access", "nodes": []}, {"nodes": [1]}])
    ok = lambda v: not v.get("error")  # noqa: E731 - as collect() passes it
    assert qh._cached("trace", 60, False, read, ok=ok)[0]["error"]
    assert qh._cached("trace", 60, False, read, ok=ok)[0] == {"nodes": [1]}


def test_kept_per_cluster_and_user(cache: dict) -> None:
    calls, read = _reader([["alice"], ["bob"], ["other cluster"]])
    qh._cached("plans", 60, False, read)
    cache["who"]["user"] = "bob"
    assert qh._cached("plans", 60, False, read)[0] == ["bob"]
    cache["who"]["source"] = "other:3306"
    assert qh._cached("plans", 60, False, read)[0] == ["other cluster"]
