"""Cluster Monitor "Kill selected": the safety check before each KILL QUERY (offline, the cluster faked)."""

from __future__ import annotations

from typing import Any

import pytest

from singlestore_mcp.apps import cluster_monitor


class FakeCluster:
    def __init__(self, running: dict[tuple[int, int], dict[str, Any]], kill_error: str | None = None) -> None:
        self.running = running
        self.kill_error = kill_error
        self.sent: list[str] = []

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        assert "MV_PROCESSLIST" in sql and "NODE_ID = %s AND ID = %s" in sql, sql
        row = self.running.get((params[0], params[1]))
        return [row] if row else []

    def execute(self, sql: str) -> None:
        if self.kill_error:
            raise RuntimeError(self.kill_error)
        self.sent.append(sql)


@pytest.fixture
def fake(monkeypatch):
    def make(running, kill_error=None) -> FakeCluster:
        f = FakeCluster(running, kill_error)
        monkeypatch.setattr(cluster_monitor, "_query", f.query)
        monkeypatch.setattr(cluster_monitor, "_execute", f.execute)
        monkeypatch.setattr(cluster_monitor.db, "parallel", lambda *calls: [c() for c in calls])
        return f
    return make


SQL = "SELECT COUNT(*) FROM orders WHERE region = 'north'"


def test_same_statement_is_killed_on_its_node(fake) -> None:
    f = fake({(2, 77): {"USER": "sas", "COMMAND": "Query", "INFO": SQL}})
    assert cluster_monitor.kill_one(2, 77, SQL)["status"] == "killed"
    assert f.sent == ["KILL QUERY 77 2"]


def test_reused_id_running_another_statement_is_not_killed(fake) -> None:
    f = fake({(2, 77): {"USER": "sas", "COMMAND": "Query", "INFO": "SELECT 'someone else'"}})
    r = cluster_monitor.kill_one(2, 77, SQL)
    assert r["status"] == "changed" and f.sent == []


def test_gone_or_idle_connection_is_already_finished(fake) -> None:
    f = fake({(2, 78): {"USER": "sas", "COMMAND": "Sleep", "INFO": None}})
    assert cluster_monitor.kill_one(2, 77, SQL)["status"] == "finished"
    assert cluster_monitor.kill_one(2, 78, SQL)["status"] == "finished"
    assert f.sent == []


def test_same_id_on_another_node_is_not_this_query(fake) -> None:
    f = fake({(1, 77): {"USER": "sas", "COMMAND": "Query", "INFO": SQL}})
    assert cluster_monitor.kill_one(2, 77, SQL)["status"] == "finished"
    assert f.sent == []


def test_studio_own_and_internal_work_is_refused(fake) -> None:
    own = "/* s2-cluster-monitor */ SELECT NODE_ID FROM information_schema.MV_NODES"
    f = fake({(1, 5): {"USER": "sas", "COMMAND": "Query", "INFO": own},
              (1, 6): {"USER": "distributed", "COMMAND": "Query", "INFO": SQL}})
    assert cluster_monitor.kill_one(1, 5, own)["status"] == "refused"
    assert cluster_monitor.kill_one(1, 6, SQL)["status"] == "refused"
    assert cluster_monitor.kill_one(1, 7, None)["status"] == "refused"
    assert f.sent == []


def test_kill_errors_are_reported_per_query(fake) -> None:
    fake({(1, 9): {"USER": "sas", "COMMAND": "Query", "INFO": SQL}}, kill_error="(1094, 'Unknown thread id: 9')")
    assert cluster_monitor.kill_one(1, 9, SQL)["status"] == "finished"
    fake({(1, 9): {"USER": "sas", "COMMAND": "Query", "INFO": SQL}}, kill_error="(1227, 'Access denied; you need PROCESS')")
    r = cluster_monitor.kill_one(1, 9, SQL)
    assert r["status"] == "error" and "PROCESS" in r["message"]


def test_kill_queries_mixes_results_and_caps_the_batch(fake) -> None:
    f = fake({(1, 1): {"USER": "sas", "COMMAND": "Query", "INFO": SQL},
              (1, 2): {"USER": "sas", "COMMAND": "Query", "INFO": "SELECT 2"}})
    out = cluster_monitor.kill_queries([{"node_id": 1, "id": 1, "sql": SQL}, {"node_id": 1, "id": 2, "sql": SQL},
                                        {"node_id": 1, "id": 3, "sql": SQL}])
    assert [r["status"] for r in out] == ["killed", "changed", "finished"]
    assert f.sent == ["KILL QUERY 1 1"]
    with pytest.raises(ValueError):
        cluster_monitor.kill_queries([{"node_id": 1, "id": i, "sql": SQL} for i in range(cluster_monitor._KILL_MAX + 1)])
