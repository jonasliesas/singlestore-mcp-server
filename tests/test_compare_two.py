"""Query History → Compare 2: two statements side by side (figures from the stored history, both plans with the
differing operators marked) and "Run both" (plain reads only, A and B alternately, each side in its own database).
Offline: the store is a temp SQLite file, EXPLAIN and the cluster runs are faked."""

from __future__ import annotations

from typing import Any

import pytest

from singlestore_mcp import collector, compare, history_store, saved_sql
from singlestore_mcp.apps import history_extras as hx
from singlestore_mcp.apps import query_history as qh

A_SQL = "SELECT name FROM customers WHERE id = 42"
B_SQL = "SELECT name, city FROM customers WHERE id = 7 ORDER BY name"


@pytest.fixture()
def store(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(history_store, "source_id", lambda: "offline:3306")
    monkeypatch.setattr(history_store, "safe_sync", lambda **k: {})
    return tmp_path


def _add_runs(sql: str, database: str, ms: list[int], user: str = "sas", failed: int = 0) -> str:
    stmt = history_store.statement_key(sql, database)
    conn = history_store.connect()
    for i, m in enumerate(ms):
        conn.execute("INSERT INTO runs (source, event_key, finished, ms, user, database, ok, rows, shape, sample, stmt)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     ("offline:3306", f"1:1:{stmt}{i}", f"2026-12-05 10:0{i}:00", m, user, database, 0 if i < failed else 1, 10,
                      history_store.shape_of(sql), sql, stmt))
    conn.commit()
    conn.close()
    return stmt


def test_stmt_stats_and_plans(store: Any) -> None:
    a = _add_runs(A_SQL, "SASDP", [1000, 2000, 3000, 10000], failed=1)
    b = _add_runs(B_SQL, "SASDP", [500], user="etl")
    st = history_store.stmt_stats([a, b, "nope"])
    assert set(st) == {a, b}
    assert st[a]["runs"] == 4 and st[a]["avg_ms"] == 4000 and st[a]["max_ms"] == 10000 and st[a]["p95_ms"] == 10000
    assert st[a]["failed"] == 1 and st[a]["rows"] == 40 and st[a]["databases"] == ["SASDP"] and st[a]["users"] == ["sas"]
    assert st[a]["last"] == "2026-12-05 10:03:00"
    assert history_store.stmt_stats([a], user="etl") == {}, "only that user's runs"
    conn = history_store.connect()
    for key, node, runs in (("1:10", 1, 4), ("2:11", 2, 6)):
        conn.execute("INSERT INTO plans (source, plan_key, node_id, plan_id, database, runs, failed, rows, exec_ms, last_executed, stmt)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", ("offline:3306", key, node, 1, "SASDP", runs, 0, runs, runs * 10.0,
                                                                   f"2026-12-05 0{node}:00:00", b))
    conn.commit()
    conn.close()
    p = history_store.stmt_plans([a, b])
    assert p[b]["runs"] == 10 and p[b]["avg_ms"] == 10.0 and p[b]["plans"] == 2 and p[b]["last_executed"] == "2026-12-05 02:00:00"
    assert a not in p
    assert history_store.stmt_stats([]) == {} and history_store.stmt_plans([]) == {}


def test_collector_answers_the_new_reads() -> None:
    calls = collector._calls()
    assert calls["stmt_stats"][1:] == (("stmts",), "runs")
    assert calls["stmt_plans"][1:] == (("stmts",), "plans")
    assert collector._EMPTY["stmt_plans"] == {}


def _op(op: str, table: str | None = None, *inputs: dict[str, Any]) -> dict[str, Any]:
    n: dict[str, Any] = {"op": op}
    if table:
        n["table"] = table
    if inputs:
        n["inputs"] = list(inputs)
    return n


def test_plan_diff_marks_operators_only_in_one_plan() -> None:
    a = [_op("Gather", None, _op("Project", None, _op("ColumnStoreFilter", None, _op("ColumnStoreScan", "customers"))))]
    b = [_op("Gather", None, _op("Sort", None, _op("ColumnStoreFilter", None, _op("ColumnStoreScan", "customers")),
                                 _op("Broadcast", None, _op("ColumnStoreScan", "cities"))))]
    d = hx.plan_diff(a, b)
    assert d["only_a"] == ["Project"] and d["only_b"] == ["Broadcast", "ColumnStoreScan cities", "Sort"] and not d["same"]
    assert a[0]["inputs"][0].get("diff") and not a[0].get("diff")
    assert b[0]["inputs"][0].get("diff") and b[0]["inputs"][0]["inputs"][1].get("diff")
    assert not b[0]["inputs"][0]["inputs"][0].get("diff"), "the scan of customers is in both"
    same = hx.plan_diff([_op("Gather")], [_op("Gather")])
    assert same["same"] and same["only_a"] == []


def _side(sql: str, **kw: Any) -> dict[str, Any]:
    return {"sql": sql, "database": "SASDP", "parameterized": False, "truncated": False} | kw


def test_why_not_explain_or_run() -> None:
    assert hx._why_not(_side(A_SQL), "explain") is None and hx._why_not(_side(A_SQL), "run") is None
    assert hx._why_not(_side("WITH x AS (SELECT 1) SELECT * FROM x"), "run") is None
    plan = _side("SELECT name FROM customers WHERE id = @ AND n = ^", parameterized=True)
    assert "placeholders" in hx._why_not(plan, "explain") and "placeholders" in hx._why_not(plan, "run")
    ep = _side("SELECT * FROM EP.h0123456789ABCDEF0123456789ABCDEF_EP(TABLE(SELECT * FROM t))")
    assert "SAS Embedded Process" in hx._why_not(ep, "explain") and "SAS Embedded Process" in hx._why_not(ep, "run")
    assert "start of its SQL" in hx._why_not(_side(A_SQL, truncated=True), "run")
    for write in ("DELETE FROM customers WHERE id = 1", "SELECT * FROM t INTO OUTFILE '/tmp/x'", "SELECT * FROM t FOR UPDATE"):
        assert "plain reads" in hx._why_not(_side(write), "run"), write
    assert hx._why_not(_side("DELETE FROM customers WHERE id = 1"), "explain") is None, "EXPLAIN compiles a DELETE"
    assert "EXPLAIN only applies" in hx._why_not(_side("SHOW TABLES"), "explain")


@pytest.fixture()
def fake_cluster(store: Any, monkeypatch: pytest.MonkeyPatch) -> list:
    explained: list = []
    events = {"1:1:1": {"query_text": A_SQL, "context_database": "SASDP"},
              "1:1:2": {"query_text": B_SQL, "context_database": "SASDP"}}

    def event(key: str) -> dict[str, Any]:
        if key not in events:
            raise LookupError("gone")
        return {"key": key, **events[key]}

    def explain(statement: str, database: str | None) -> dict[str, Any]:
        explained.append((statement, database))
        ops = [_op("Gather", None, _op("Sort" if "ORDER BY" in statement else "Project", None, _op("ColumnStoreScan", "customers")))]
        return {"kind": "explain", "operators": ops, "missing_histograms": [], "warnings": [], "total_ms": None, "raw": "{}"}
    monkeypatch.setattr(qh, "_event", event)
    monkeypatch.setattr(qh, "_explain_json", explain)
    return explained


def test_compare_two_runs_and_saved(fake_cluster: list) -> None:
    a = _add_runs(A_SQL, "SASDP", [2000, 2000])
    b = _add_runs(B_SQL, "SASDP", [1000, 1000])
    saved = saved_sql.add(B_SQL, "SASDP", source="Query History")
    d = hx.compare_two({"key": "1:1:1"}, {"saved": saved["id"]})
    assert d["a"]["stmt"] == a and d["b"]["stmt"] == b == saved["stmt"]
    assert d["a"]["sql"] == A_SQL and d["b"]["from"] == "saved"
    assert d["a"]["stats"]["runs"] == 2 and d["b"]["stats"]["avg_ms"] == 1000
    assert d["change"]["avg_ms"] == -50.0 and d["change"]["runs"] == 0
    assert d["plan_diff"]["only_a"] == ["Project"] and d["plan_diff"]["only_b"] == ["Sort"]
    assert "raw" not in d["a"]["plan"]["tree"], "no raw JSON in the result"
    assert d["a"]["run_why_not"] is None and d["b"]["run_why_not"] is None
    assert all(s.startswith("EXPLAIN JSON SELECT") and db == "SASDP" for s, db in fake_cluster)
    r = hx.query_history_compare_two({"key": "1:1:1"}, {"key": "1:1:2"})
    assert "B vs A: avg -50.0%" in r.content[0].text and len(r.content[0].text) < 4000


def test_compare_two_plan_cache_text_is_not_explained(fake_cluster: list, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = {"plan_key": "1:10", "text": "SELECT name FROM customers WHERE id = @", "text_len": 39, "database": "SASDP",
            "stmt": "abc", "plan_id": 10, "node_id": 1}
    monkeypatch.setattr(history_store, "stored_plan", lambda k: plan if k == "1:10" else None)
    d = hx.compare_two({"plan_key": "1:10"}, {"key": "1:1:1"})
    assert d["a"]["plan"]["tree"] is None and "placeholders" in d["a"]["plan"]["error"]
    assert d["plan_diff"] is None and "placeholders" in d["a"]["run_why_not"]
    assert len(fake_cluster) == 1, "only B was explained"
    assert "Plan A: Plan cache text" in hx._pair_summary(d)
    with pytest.raises(ValueError, match="A: Plan cache text"):
        hx.query_history_compare_two_start({"plan_key": "1:10"}, {"key": "1:1:1"})
    with pytest.raises(LookupError):
        hx.compare_two({"key": "9:9:9"}, {"key": "1:1:1"})
    with pytest.raises(ValueError):
        hx.compare_two({}, {"key": "1:1:1"})


def test_run_both_alternates_with_each_side_in_its_database(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    connected: list = []
    ran: list = []

    class Conn:
        def __init__(self, dbname: str | None) -> None:
            self.dbname = dbname

        def close(self) -> None:
            pass

    class Cur:
        def __init__(self, conn: Conn) -> None:
            self.conn = conn

        def execute(self, sql: str) -> None:
            pass

        def fetchall(self) -> list:
            return [(len(connected),)]

        def close(self) -> None:
            pass
    Conn.cursor = lambda self: Cur(self)  # type: ignore[attr-defined]

    def connect(dbname: str | None) -> Conn:
        connected.append(dbname)
        return Conn(dbname)

    def timed(conn: Conn, sql: str, timeout_s: float, job: str, conn_id: int, rtt: float) -> dict[str, Any]:
        side = "A" if "customers" in sql else "B"
        ran.append((side, conn.dbname))
        return {"ms": 10 if side == "A" else 20, "wall_ms": 30, "rows": 5}
    monkeypatch.setattr(compare, "_connect", connect)
    monkeypatch.setattr(compare, "_timed", timed)
    monkeypatch.setattr(compare, "_rtt", lambda conn: 0.001)
    threads: list = []
    real_thread = threading.Thread

    def no_thread(*a: Any, **k: Any) -> Any:
        t = real_thread(*a, **k)
        threads.append(t)
        return t
    monkeypatch.setattr(compare.threading, "Thread", no_thread)
    monkeypatch.setattr(compare, "_jobs", {})

    with pytest.raises(ValueError, match="B isn't a plain read"):
        compare.start_pair(A_SQL, "SASDP", "UPDATE t SET x = 1", "OTHER")
    job = compare.start_pair(A_SQL + ";", "SASDP", "SELECT x FROM other_t", "OTHER", runs=2)
    for t in threads:
        t.join(10)
    st = compare.status(job["id"])
    assert st["state"] == "done" and st["total_runs"] == 4 and st["done_runs"] == 4
    assert ran == [("A", "SASDP"), ("B", "OTHER"), ("B", "OTHER"), ("A", "SASDP")], "alternating, each in its own database"
    assert sorted(connected, key=str) == ["OTHER", "SASDP"]
    q = st["queries"][0]
    assert q["old_median_ms"] == 10 and q["new_median_ms"] == 20 and q["rows_match"] is True
    assert not q["sql"].endswith(";")
    assert hx._compare_summary(st).startswith("Comparison A vs B: done")
