"""Offline tests for the Workspace's Home / command palette tools and Schema Explorer's "Who uses it" tab.

No cluster: db and history_store reads are replaced by fakes."""

from __future__ import annotations

from typing import Any

import pytest

from singlestore_mcp import history_store
from singlestore_mcp.apps import home
from singlestore_mcp.apps import schema_explorer as se


def _run(user: str, origin: str | None, tables: list[str], finished: str, ms: int = 10, ok: bool = True,
         stmt: str = "s1", database: str | None = "SASDP") -> dict[str, Any]:
    return {"user": user, "origin": origin, "tables": tables, "finished": finished, "ms": ms, "ok": ok,
            "stmt": stmt, "sample": f"SELECT * FROM {tables[0] if tables else 'x'}", "database": database}


def test_source_labels() -> None:
    assert se._source_of("SAS CAS") == "SAS CAS"
    assert se._source_of("SAS EP") == se._source_of("SAS in-database") == "SAS in-database"
    assert se._source_of("Workload: w1") == "Studio"
    assert se._source_of(None) == se._source_of("Tableau") == "Other"


def test_table_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [
        _run("ann", "SAS CAS", ["CARS"], "2026-12-01 10:00:00", stmt="a"),
        _run("ann", "SAS CAS", ["SASDP.CARS"], "2026-12-02 10:00:00", stmt="a", ok=False),
        _run("bob", "Workload: w", ["CARS"], "2026-12-03 10:00:00", stmt="b"),
        _run("eve", None, ["OTHER"], "2026-12-04 10:00:00", stmt="c"),  # another table: left out
        _run("dan", None, ["cars"], "2026-12-04 10:00:00", stmt="d"),  # table names are case-sensitive
        _run("joe", None, ["X.CARS"], "2026-12-04 10:00:00", stmt="e"),  # same name, other database
    ]
    seen: dict[str, Any] = {}

    def kept_runs(before: Any, since: str | None = None, min_ms: int = 0, limit: int = 0, **_: Any) -> list[dict[str, Any]]:
        seen.update(since=since, min_ms=min_ms)
        return runs

    monkeypatch.setattr(history_store, "kept_runs", kept_runs)
    monkeypatch.setattr(history_store, "safe_sync", lambda: {"error": None})
    monkeypatch.setattr(se, "_plans_naming", lambda database, table: [
        {"text": "SELECT COUNT(*) FROM CARS", "database": "SASDP", "runs": 7, "failed": 0, "exec_ms": 70.0, "avg_ms": 10.0,
         "last": "2026-12-05 09:00:00", "first": "2026-12-01 00:00:00", "origin": "SAS in-database", "stmt": "p"}])
    monkeypatch.setattr(se.db, "parallel", lambda *fns: [f() for f in fns])

    d = se.table_usage("SASDP", "CARS", days=30)
    assert seen["min_ms"] == 0 and seen["since"]
    assert d["traced_runs"] == 3 and d["plan_execs"] == 7 and d["last"] == "2026-12-05 09:00:00"
    assert [(u["user"], u["runs"], u["failed"]) for u in d["users"]] == [("ann", 2, 1), ("bob", 1, 0)]
    assert {s["source"]: (s["runs"], s["execs"]) for s in d["sources"]} == {
        "SAS CAS": (2, 0), "Studio": (1, 0), "SAS in-database": (0, 7)}
    assert d["statements"][0]["execs"] == 7 and d["statement_count"] == 3
    summary = se.schema_explorer_table_usage("SASDP", "CARS").structured_content["summary"]
    assert "ann" in summary


def test_home_and_palette(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(home.editor_state, "list_tabs", lambda: {"tabs": [{"id": "t1", "title": "Query 1"}], "active": "t1"})
    monkeypatch.setattr(home.editor_state, "recent_files", lambda: ["a.sql", "b.sql"])
    monkeypatch.setattr(home.editor_state, "history_count", lambda: 4)
    monkeypatch.setattr(home.wl, "list_workloads", lambda: [{"name": "w", "statements": [1, 2], "runs": 3}])
    monkeypatch.setattr(home.wl, "running", lambda: None)
    monkeypatch.setattr(home.saved_sql, "items", lambda: [1, 2, 3])
    monkeypatch.setattr(home, "_notebooks", lambda limit=8: [])
    monkeypatch.setattr(home.conn_mod, "active", lambda: None)
    monkeypatch.setattr(home.conn_mod, "profiles", lambda: [])
    monkeypatch.setattr(home.db, "parallel", lambda *fns: [f() for f in fns])
    queries: list[str] = []

    def execute(sql: str, params: Any = None) -> tuple[Any, list[dict[str, Any]]]:
        queries.append(sql)
        if "MV_NODES" in sql:
            return None, [{"TYPE": "LEAF", "STATE": "online", "n": 2}, {"TYPE": "MA", "STATE": "online", "n": 1}]
        if "PIPELINES" in sql:
            return None, [{"STATE": "Running", "n": 2}, {"STATE": "Error", "n": 1}]
        return None, [{"TABLE_SCHEMA": "SASDP", "TABLE_NAME": "CARS", "TABLE_TYPE": "BASE TABLE"},
                      {"TABLE_SCHEMA": "SASDP", "TABLE_NAME": "V", "TABLE_TYPE": "VIEW"}]

    monkeypatch.setattr(home.db, "execute", execute)
    d = home.workspace_home().structured_content
    assert d["sql_tabs"][0]["id"] == "t1" and d["saved_statements"] == 3 and d["workloads"][0]["statements"] == 2
    assert d["cluster"]["nodes_online"] == 3 and d["cluster"]["pipelines"] == {"Running": 2, "Error": 1}
    assert all(q.startswith(home._MARKER) for q in queries)

    local = home.workspace_home_data(cluster=False).structured_content
    assert "cluster" not in local

    home._palette_cache.clear()
    p = home.workspace_palette().structured_content
    assert p["tables"] == [{"database": "SASDP", "table": "CARS", "view": False}, {"database": "SASDP", "table": "V", "view": True}]
    n = len(queries)
    home.workspace_palette()  # cached for a minute: no second read
    assert len(queries) == n
