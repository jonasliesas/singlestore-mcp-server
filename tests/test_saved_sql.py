"""Saved statements and test captures (saved_sql.py), offline: the cluster's views are stand-ins."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from singlestore_mcp import history_store, saved_sql


@pytest.fixture(autouse=True)
def _home(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(saved_sql, "SAMPLE_EVERY_S", 0.05)
    monkeypatch.setattr(saved_sql, "_current", None)


def test_a_saved_statement_is_starred_on_every_run_and_in_the_plan_cache() -> None:
    item = saved_sql.add("SELECT * FROM orders WHERE id = 42 AND name = 'x'", "SASDP", "Query History")
    # Another run (other values) and the plan cache's text of it share the key the history groups by.
    other = history_store.statement_key("select *  from orders where id = 7 and name = 'y'", "SASDP")
    plan = saved_sql.key_of("SELECT * FROM orders WHERE id = @ AND name = ^", "SASDP")
    assert item["stmt"] == other == plan
    assert saved_sql.keys() == [item["stmt"]]
    assert history_store.statement_key("SELECT * FROM orders WHERE id = 42 AND name = 'x'", "OTHERDB") not in saved_sql.keys()
    # Saving it again updates it (no duplicate); removing by key or id.
    saved_sql.add("SELECT * FROM orders WHERE id = 1 AND name = 'z'", "SASDP", "Cluster Monitor", stats={"runs": 3, "x": 1})
    (only,) = saved_sql.items()
    assert only["sql"].endswith("'z'") and only["stats"] == {"runs": 3}
    assert saved_sql.remove(stmt=item["stmt"]) and saved_sql.keys() == []
    with pytest.raises(ValueError):
        saved_sql.add("   ")


def test_the_trace_is_created_again_only_from_known_options_and_plain_values() -> None:
    cfg = {"Query_text": "on", "Duration_threshold_ms": 1000, "Trace_all_failed_executions": True,
           "Enhanced_stats_collection": "LITE", "Something_else": 1}
    assert saved_sql.create_sql(cfg) == ("CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 1000,"
                                         " Trace_all_failed_executions = on, Enhanced_stats_collection = lite)")
    assert saved_sql.create_sql({"Query_text": "on); DROP DATABASE x; --"}) == "CREATE EVENT TRACE Query_completion"


class FakeCluster:
    """MV_PLANCACHE before / after, the process list, the trace's events and the DDL sent."""

    def __init__(self, trace: dict[str, Any] | None = None, fail_create: bool = False) -> None:
        self.plans = [
            {"NODE_ID": 1, "PLAN_ID": 10, "DATABASE_NAME": "SASDP", "QUERY_TEXT": "SELECT a FROM t WHERE id = @", "RUNS": 5,
             "ROLLBACKS": 0, "EXECUTION_TIME": 50.0, "ROWCOUNT": 5},
            {"NODE_ID": 1, "PLAN_ID": 11, "DATABASE_NAME": "SASDP", "QUERY_TEXT": "SELECT b FROM idle", "RUNS": 9,
             "ROLLBACKS": 0, "EXECUTION_TIME": 90.0, "ROWCOUNT": 9},
        ]
        self.trace = trace
        self.fail_create = fail_create
        self.ddl: list[str] = []
        self.reads = 0

    def q(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "MV_PLANCACHE" in sql:
            self.reads += 1
            rows = [dict(r) for r in self.plans]
            if self.reads > 1:  # after: plan 10 ran 3 more times (fast), a new plan ran twice, plan 11 didn't run
                rows[0].update(RUNS=8, EXECUTION_TIME=56.0)
                rows.append({"NODE_ID": 1, "PLAN_ID": 12, "DATABASE_NAME": "", "QUERY_TEXT": "UPDATE SASDP.u SET v = @", "RUNS": 2,
                             "ROLLBACKS": 1, "EXECUTION_TIME": 4.0, "ROWCOUNT": 2})
            return rows
        if "MV_PROCESSLIST" in sql:
            return [{"ID": 7, "USER": "sas", "DB": "SASDP", "INFO": "SELECT a FROM t WHERE id = 99"}]
        if "MV_TRACE_EVENTS" in sql:
            return [{"TIME": "2026-12-05 10:00:01", "ms": 1500, "user": "sas", "db": "SASDP", "ok": 1, "error_code": None,
                     "sql": "SELECT slow FROM big WHERE k = 'abc'"}]
        if "NOW(6)" in sql:
            return [{"now": "2026-12-05 10:00:00.000000"}]
        if sql.startswith(("DROP EVENT TRACE", "CREATE EVENT TRACE")):  # (saved_sql._q adds its marker; replaced here)
            self.ddl.append(sql)
            if self.fail_create and "Duration_threshold_ms = 0" in sql:
                raise RuntimeError("Access denied; you need ALTER EVENT TRACE")
            return []
        raise AssertionError(sql)


def _run(monkeypatch: pytest.MonkeyPatch, cluster: FakeCluster, full: bool) -> dict[str, Any]:
    monkeypatch.setattr(saved_sql, "_q", cluster.q)
    monkeypatch.setattr(saved_sql, "_trace_config", lambda: (cluster.trace is not None, cluster.trace or {}))
    st = saved_sql.start("SAS job", 5, full_text=full)
    assert st["state"] in ("starting", "capturing")
    time.sleep(0.3)
    saved_sql.stop()
    deadline = time.monotonic() + 10
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
    return saved_sql.status()


def test_a_test_lists_every_statement_that_ran_also_the_fast_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = FakeCluster()
    assert _run(monkeypatch, cluster, full=False)["state"] == "done"
    assert cluster.ddl == []  # without full text the trace isn't touched
    (summary,) = saved_sql.tests()
    assert summary["name"] == "SAS job" and not summary["full_text"]
    t = saved_sql.test(summary["id"])
    by_sql = {s["sql"]: s for s in t["statements"]}
    fast = by_sql["SELECT a FROM t WHERE id = @"]
    assert fast["runs"] == 3 and fast["avg_ms"] == 2.0 and fast["example"] == "SELECT a FROM t WHERE id = 99"
    new = by_sql["UPDATE SASDP.u SET v = @"]
    assert new["runs"] == 2 and new["failed"] == 1 and new["database"] is None  # no database selected: listed too
    assert "SELECT b FROM idle" not in by_sql  # didn't run during the test
    slow = by_sql["SELECT slow FROM big WHERE k = 'abc'"]
    assert slow["not_in_plancache"] and slow["runs"] == 1 and slow["total_ms"] == 1500
    assert [r["sql"] for r in t["runs"]] == ["SELECT slow FROM big WHERE k = 'abc'"]


def test_full_text_sets_the_trace_to_0_ms_and_back(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = FakeCluster(trace={"Query_text": "on", "Duration_threshold_ms": 1000})
    assert _run(monkeypatch, cluster, full=True)["state"] == "done"
    assert cluster.ddl == [
        "DROP EVENT TRACE Query_completion",
        "CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 0, Trace_all_failed_executions = on)",
        "DROP EVENT TRACE Query_completion",
        "CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 1000)",
    ]
    assert saved_sql.pending_restore() is None
    assert saved_sql.tests()[0]["full_text"]


def test_without_the_privilege_the_trace_is_put_back_and_the_test_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = FakeCluster(trace={"Query_text": "on", "Duration_threshold_ms": 1000}, fail_create=True)
    st = _run(monkeypatch, cluster, full=True)
    assert st["state"] == "failed" and "ALTER EVENT TRACE" in st["error"]
    assert cluster.ddl[-1] == "CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 1000)"
    assert saved_sql.pending_restore() is None and saved_sql.tests() == []


def test_a_test_cut_off_mid_way_sets_the_trace_back_at_the_next_start(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    cluster = FakeCluster()
    monkeypatch.setattr(saved_sql, "_q", cluster.q)
    # What a full-text test notes before it changes the trace; the Studio then stopped.
    (tmp_path / "capture_trace_restore.json").write_text(json.dumps(
        {"active": True, "config": {"Query_text": "on", "Duration_threshold_ms": 250}}), encoding="utf-8")
    assert saved_sql.pending_restore()["sql"].endswith("Duration_threshold_ms = 250)")
    assert saved_sql.recover() is None
    assert cluster.ddl == ["DROP EVENT TRACE Query_completion",
                           "CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 250)"]
    assert saved_sql.pending_restore() is None


def test_one_test_at_a_time_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = FakeCluster()
    monkeypatch.setattr(saved_sql, "_q", cluster.q)
    st = saved_sql.start("", 99999, full_text=False)
    assert st["seconds"] == saved_sql.PLAIN_MAX_S and st["name"].startswith("Test ")
    with pytest.raises(RuntimeError, match="already running"):
        saved_sql.start("again", 10)
    saved_sql.stop()
    deadline = time.monotonic() + 10
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
    monkeypatch.setattr(saved_sql, "_trace_config", lambda: (False, {}))
    st = saved_sql.start("full", 99999, full_text=True)
    assert st["seconds"] == saved_sql.FULL_MAX_S
    saved_sql.stop()
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
    # No trace before: only dropped again afterwards.
    assert cluster.ddl[-1] == "DROP EVENT TRACE Query_completion"
