"""Saved statements and test captures (saved_sql.py), offline: the cluster's views are stand-ins."""

from __future__ import annotations

import json
import re
import time
from typing import Any

import pytest

from singlestore_mcp import history_store, saved_sql, trace_guard


@pytest.fixture(autouse=True)
def _home(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(trace_guard, "_mine", set())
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
        if "MV_PLANCACHE" in sql and "LAST_EXECUTED" in sql:  # the text of the plans run in the period (not plan 11)
            rows = [{k: r[k] for k in ("NODE_ID", "PLAN_ID", "DATABASE_NAME", "QUERY_TEXT")} for r in self.plans if r["PLAN_ID"] != 11]
            return rows + [{"NODE_ID": 1, "PLAN_ID": 12, "DATABASE_NAME": "", "QUERY_TEXT": "UPDATE SASDP.u SET v = @"},
                           {"NODE_ID": 1, "PLAN_ID": 13, "DATABASE_NAME": "",
                            "QUERY_TEXT": "SELECT WITH(binary_serialization=1) `_MV_PLANCACHE_1`.`NODE_ID` FROM x"}]
        if "MV_PLANCACHE" in sql:
            self.reads += 1
            rows = [dict(r) for r in self.plans]
            if self.reads > 1:  # after: plan 10 ran 3 more times (fast), a new plan ran twice, plan 11 didn't run
                rows[0].update(RUNS=8, EXECUTION_TIME=56.0)
                rows.append({"NODE_ID": 1, "PLAN_ID": 12, "DATABASE_NAME": "", "QUERY_TEXT": "UPDATE SASDP.u SET v = @", "RUNS": 2,
                             "ROLLBACKS": 1, "EXECUTION_TIME": 4.0, "ROWCOUNT": 2})
                # SingleStore's own distributed part of the plan cache read: never listed.
                rows.append({"NODE_ID": 1, "PLAN_ID": 13, "RUNS": 1, "ROLLBACKS": 0, "EXECUTION_TIME": 30.0})
            # Counters only, as the real read (the text comes from the read of the plans run in the period).
            return [{k: v for k, v in r.items() if k not in ("QUERY_TEXT", "DATABASE_NAME")} for r in rows]
        if "MV_PROCESSLIST" in sql:
            return [{"ID": 7, "USER": "sas", "DB": "SASDP", "INFO": "SELECT a FROM t WHERE id = 99"}]
        if "MV_TRACE_EVENTS" in sql:
            return [{"TIME": "2026-12-05 10:00:01", "ms": 1500, "user": "sas", "db": "SASDP", "ok": 1, "error_code": None,
                     "sql": "SELECT slow FROM big WHERE k = 'abc'"}]
        if "NOW(6)" in sql:
            return [{"now": "2026-12-05 10:00:00.000000"}]
        raise AssertionError(sql)

    def ddl_q(self, sql: str) -> list[dict[str, Any]]:
        """trace_guard's DROP / CREATE (its marker left out here); the trace follows them."""
        self.ddl.append(sql)
        if sql.startswith("DROP EVENT TRACE"):
            if self.trace is None:
                raise RuntimeError("Event trace doesn't exist")
            self.trace = None
        elif sql.startswith("CREATE EVENT TRACE"):
            if self.fail_create and "Duration_threshold_ms = 0" in sql:
                raise RuntimeError("Access denied; you need ALTER EVENT TRACE")
            m = re.search(r"WITH \((.*)\)", sql)
            self.trace = dict(p.split(" = ") for p in m.group(1).split(", ")) if m else {}
        return []


def _run(monkeypatch: pytest.MonkeyPatch, cluster: FakeCluster, full: bool) -> dict[str, Any]:
    _wire(monkeypatch, cluster)
    st = saved_sql.start("SAS job", 5, full_text=full)
    assert st["state"] in ("starting", "capturing")
    time.sleep(0.3)
    saved_sql.stop()
    deadline = time.monotonic() + 10
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
    return saved_sql.status()


def _wire(monkeypatch: pytest.MonkeyPatch, cluster: FakeCluster) -> None:
    monkeypatch.setattr(saved_sql, "_q", cluster.q)
    monkeypatch.setattr(trace_guard, "_q", cluster.ddl_q)
    monkeypatch.setattr(trace_guard, "_config", lambda: (cluster.trace is not None, dict(cluster.trace or {})))
    monkeypatch.setattr(trace_guard, "_cluster", lambda: {"name": "Zeus", "cluster": "zeus:3306"})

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
    cluster = FakeCluster(trace={"Query_text": "on", "Duration_threshold_ms": "0", "Trace_all_failed_executions": "on"})
    _wire(monkeypatch, cluster)
    # What a full-text test notes before it changes the trace; then the Studio stopped (another process now).
    (tmp_path / "trace-restore.json").write_text(json.dumps(
        {"id": "x", "owner": "test capture", "pid": None, "cluster": "zeus:3306", "connection": "Zeus", "until": 0,
         "active": True, "config": {"Query_text": "on", "Duration_threshold_ms": 250}}), encoding="utf-8")
    assert saved_sql.pending_restore()["sql"].endswith("Duration_threshold_ms = 250)")
    assert saved_sql.recover() is None
    assert cluster.ddl == ["DROP EVENT TRACE Query_completion",
                           "CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 250)"]
    assert saved_sql.pending_restore() is None

def test_one_test_at_a_time_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = FakeCluster()
    _wire(monkeypatch, cluster)
    st = saved_sql.start("", 99999, full_text=False)
    assert st["seconds"] == saved_sql.PLAIN_MAX_S and st["name"].startswith("Test ")
    with pytest.raises(RuntimeError, match="already running"):
        saved_sql.start("again", 10)
    saved_sql.stop()
    deadline = time.monotonic() + 10
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
    st = saved_sql.start("full", 99999, full_text=True)
    assert st["seconds"] == saved_sql.FULL_MAX_S
    saved_sql.stop()
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
    # No trace before: only dropped again afterwards.
    assert cluster.ddl[-1] == "DROP EVENT TRACE Query_completion"


def test_a_sas_runs_capture_counts_its_statements_and_can_be_saved_as_a_test(monkeypatch: pytest.MonkeyPatch) -> None:
    from singlestore_mcp.apps import sas_workspace

    cluster = FakeCluster()
    _wire(monkeypatch, cluster)
    w = saved_sql.Window()
    w.begin(sample_in_background=True)
    time.sleep(0.2)  # the CAS action runs; the process list is read meanwhile
    got = sas_workspace._capture_result(w, None, "cas", False, "select make, count(*) from cars group by make")
    assert cluster.ddl == []  # reads only
    by_sql = {s["sql"]: s for s in got["statements"]}
    assert by_sql["SELECT a FROM t WHERE id = @"]["runs"] == 3
    assert by_sql["SELECT a FROM t WHERE id = @"]["example"] == "SELECT a FROM t WHERE id = 99"  # full text, seen running
    assert got["statement_count"] == len(got["statements"]) == 3
    t = saved_sql.store_window(got["id"])
    assert t["name"].startswith("FedSQL in CAS: select make") and t["statement_count"] == 3
    assert saved_sql.tests()[0]["id"] == t["id"]
    with pytest.raises(ValueError, match="no longer kept"):
        saved_sql.store_window("nope")


def test_a_capture_that_couldnt_start_says_why() -> None:
    from singlestore_mcp.apps import sas_workspace

    got = sas_workspace._capture_result(None, "Access denied for MV_PLANCACHE", "procsql", False, "select 1")
    assert got == {"error": "Couldn't read the plan cache before the run: Access denied for MV_PLANCACHE"}


def test_a_test_becomes_a_workload_of_its_reads_at_the_rates_they_ran() -> None:
    saved_sql._store_test({"id": "t1", "name": "SAS report", "started": "2026-12-05T10:00:00+01:00", "seconds": 30,
                           "full_text": False, "runs": [], "seen": [], "notes": [], "statements": [
        {"sql": "SELECT a FROM t WHERE id = @", "example": "SELECT a FROM t WHERE id = 99", "database": "SASDP", "runs": 15},
        {"sql": "SELECT b FROM u WHERE k = ^", "database": "SASDP", "runs": 3},             # values never seen
        {"sql": "UPDATE SASDP.u SET v = @", "example": "UPDATE SASDP.u SET v = 1", "database": None, "runs": 2},
        {"sql": "SELECT * FROM information_schema.TABLES", "database": None, "runs": 4, "own": True},
        {"sql": "SELECT slow FROM big WHERE k = 'a@b'", "database": "SASDP", "runs": 1, "not_in_plancache": True},
    ]})
    d = saved_sql.workload_statements("t1")
    assert d["name"] == "Test SAS report"
    assert [(s["sql"], s["per_minute"], s["database"]) for s in d["statements"]] == [
        ("SELECT a FROM t WHERE id = 99", 30.0, "SASDP"), ("SELECT slow FROM big WHERE k = 'a@b'", 2.0, "SASDP")]
    assert [x["reason"].split(":")[0].split(" (")[0] for x in d["skipped"]] == [
        "only the plan cache's text", "it writes", "the Studio's own query"]
    with pytest.raises(ValueError):
        saved_sql.workload_statements("nope")


def test_two_tests_compare_statement_by_statement() -> None:
    def stmt(sql: str, runs: int, total: float, **kw: Any) -> dict[str, Any]:
        return {"stmt": saved_sql.key_of(sql, "SASDP"), "sql": sql, "database": "SASDP", "runs": runs, "failed": 0,
                "total_ms": total, "avg_ms": round(total / runs, 2), **kw}

    base = {"started": "2026-12-05T10:00:00+01:00", "seconds": 60, "full_text": False, "runs": [], "seen": [], "notes": []}
    saved_sql._store_test({**base, "id": "a", "name": "before", "statements": [
        stmt("SELECT a FROM t WHERE id = @", 10, 100.0),
        stmt("SELECT gone FROM old", 2, 50.0),
        stmt("SELECT * FROM information_schema.TABLES", 1, 5.0, own=True)]})
    saved_sql._store_test({**base, "id": "b", "name": "after", "statements": [
        # The same statement, seen with its values this time: matched by the statement key.
        stmt("SELECT a FROM t WHERE id = 7", 10, 400.0, example="SELECT a FROM t WHERE id = 7"),
        stmt("SELECT fresh FROM new", 3, 30.0)]})
    c = saved_sql.compare_tests("a", "b")
    rows = {r["sql"]: r for r in c["statements"]}
    both = rows["SELECT a FROM t WHERE id = 7"]
    assert both["only"] is None and both["before"]["avg_ms"] == 10.0 and both["after"]["avg_ms"] == 40.0
    assert both["avg_change_pct"] == 300.0 and both["total_change_pct"] == 300.0
    assert rows["SELECT gone FROM old"]["only"] == "before" and rows["SELECT gone FROM old"]["after"] is None
    assert rows["SELECT fresh FROM new"]["only"] == "after" and rows["SELECT fresh FROM new"]["avg_change_pct"] is None
    assert c["statements"][0]["sql"] == "SELECT a FROM t WHERE id = 7"  # the biggest total first
    t = c["totals"]
    assert (t["matched"], t["only_before"], t["only_after"]) == (1, 2, 1)
    assert t["before"] == {"statements": 2, "runs": 12, "total_ms": 150.0}  # the Studio's own left out of the totals
    assert t["after"]["total_ms"] == 430.0 and t["total_change_pct"] == 186.7
    assert c["before"]["name"] == "before" and "statements" not in c["before"]
    with pytest.raises(ValueError):
        saved_sql.compare_tests("a", "nope")


class LiveCluster(FakeCluster):
    """The plan cache's counters grow at every read; the text of plans is read by id only."""

    def __init__(self) -> None:
        super().__init__()
        self.text_reads: list[tuple[Any, ...]] = []

    def q(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "MV_PLANCACHE" in sql and "PLAN_ID IN" in sql:
            assert "QUERY_TEXT" in sql and "LAST_EXECUTED" not in sql
            self.text_reads.append(params)
            return [{k: r[k] for k in ("NODE_ID", "PLAN_ID", "DATABASE_NAME", "QUERY_TEXT")} for r in self.plans
                    if r["PLAN_ID"] in params]
        if "MV_PLANCACHE" in sql and "LAST_EXECUTED" not in sql:
            assert "QUERY_TEXT" not in sql  # counters only
            self.reads += 1
            rows = [dict(r) for r in self.plans]
            rows[0].update(RUNS=5 + 2 * (self.reads - 1), EXECUTION_TIME=50.0 + 20 * (self.reads - 1))
            return [{k: v for k, v in r.items() if k not in ("QUERY_TEXT", "DATABASE_NAME")} for r in rows]
        return super().q(sql, params)


def test_a_running_capture_shows_its_top_statements_reading_each_text_once(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = LiveCluster()
    _wire(monkeypatch, cluster)
    w = saved_sql.Window()
    w.begin()
    w.sample()  # the process list
    w.refresh_live()
    live = w.live
    (top,) = live["statements"]
    assert top["sql"] == "SELECT a FROM t WHERE id = @" and top["runs"] == 2 and top["total_ms"] == 20.0
    assert live["plans_ran"] == 1 and live["running"][0]["sql"] == "SELECT a FROM t WHERE id = 99"
    w.refresh_live()
    assert w.live["statements"][0]["runs"] == 4
    assert cluster.text_reads == [(10,)]  # the text of a plan is read once, not at every refresh


def test_a_sas_runs_capture_is_listed_while_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = LiveCluster()
    _wire(monkeypatch, cluster)
    monkeypatch.setattr(saved_sql, "_running", {})
    monkeypatch.setattr(saved_sql, "LIVE_EVERY_S", 0.1)
    w = saved_sql.Window()
    w.begin(sample_in_background=True)
    w._live_at = 0  # the first top at the next sample
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not (saved_sql.running_windows() and saved_sql.running_windows()[0]["live"]):
        time.sleep(0.05)
    (run,) = saved_sql.running_windows()
    assert run["name"] == "SAS run in the SQL Editor" and run["live"]["statements"][0]["sql"] == "SELECT a FROM t WHERE id = @"
    w.end()
    assert saved_sql.running_windows() == []
    # A run that failed without end(): gone from the list too.
    w2 = saved_sql.Window()
    w2.begin(sample_in_background=True)
    w2._stop.set()
    assert saved_sql.running_windows() == []


def test_only_calls_that_are_harmless_to_repeat_are_sent_again_after_a_reconnect() -> None:
    """The browser host re-sends read-only and idempotent calls after a reconnect (browser_view)."""
    import asyncio

    from singlestore_mcp.server_impl import mcp

    hints = {t.name: t.annotations for t in asyncio.run(mcp.list_tools())}

    def repeated(name: str) -> bool:
        a = hints[name].model_dump(by_alias=True) if hints[name] else {}  # as browser_view reads them
        return bool(a.get("readOnlyHint") or a.get("idempotentHint"))

    for name in ("saved_sql_list", "saved_sql_test", "saved_sql_compare", "capture_status", "saved_sql_save",
                 "saved_sql_delete_test", "capture_stop", "alerts_update"):
        assert repeated(name), name
    for name in ("capture_start", "saved_sql_remove", "saved_sql_restore_trace", "alerts_ack", "alerts_clear"):
        assert not repeated(name), name


def test_a_repeated_stop_never_stops_a_test_started_since(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, FakeCluster())
    first = saved_sql.start("one", 60)
    saved_sql.stop(first["id"])
    deadline = time.monotonic() + 10
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
    second = saved_sql.start("two", 60)
    assert saved_sql.stop(first["id"])["state"] in ("starting", "capturing")  # the late repeat: "two" goes on
    time.sleep(0.2)
    assert saved_sql.status()["id"] == second["id"] and saved_sql.status()["state"] == "capturing"
    saved_sql.stop(second["id"])
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline + 10:
        time.sleep(0.05)
