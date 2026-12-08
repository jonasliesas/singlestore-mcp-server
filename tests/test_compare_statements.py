"""Query History → Compare N: 2-4 statements side by side (figures from the stored history, the plans with the
operators not in all plans marked), "Run all" (plain reads only, in rotation, each in its own database), Ask Claude in
the app (the prompt built server-side) and saved comparisons. Offline: the store is a temp SQLite file, EXPLAIN, the
cluster runs and Claude are faked."""

from __future__ import annotations

from typing import Any

import pytest

from singlestore_mcp import collector, compare, history_store, saved_sql
from singlestore_mcp.apps import history_extras as hx
from singlestore_mcp.apps import query_history as qh

A_SQL = "SELECT name FROM customers WHERE id = 42"
B_SQL = "SELECT name, city FROM customers WHERE id = 7 ORDER BY name"
C_SQL = "SELECT c.name FROM customers c JOIN cities t ON t.id = c.city_id WHERE c.id = 9"


@pytest.fixture()
def store(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(history_store, "source_id", lambda: "offline:3306")
    monkeypatch.setattr(history_store, "safe_sync", lambda **k: {})
    monkeypatch.setattr(hx, "_recent", {})  # the comparisons as shown, per test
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


def test_plan_diff_marks_operators_not_in_all_plans() -> None:
    a = [_op("Gather", None, _op("Project", None, _op("ColumnStoreFilter", None, _op("ColumnStoreScan", "customers"))))]
    b = [_op("Gather", None, _op("Sort", None, _op("ColumnStoreFilter", None, _op("ColumnStoreScan", "customers")),
                                 _op("Broadcast", None, _op("ColumnStoreScan", "cities"))))]
    d = hx.plan_diff([a, b])
    assert d["extra"] == [["Project"], ["Broadcast", "ColumnStoreScan cities", "Sort"]] and not d["same"]
    assert a[0]["inputs"][0].get("diff") and not a[0].get("diff")
    assert b[0]["inputs"][0].get("diff") and b[0]["inputs"][0]["inputs"][1].get("diff")
    assert not b[0]["inputs"][0]["inputs"][0].get("diff"), "the scan of customers is in both"
    same = hx.plan_diff([[_op("Gather")], [_op("Gather")]])
    assert same["same"] and same["extra"] == [[], []]
    # Three plans (one statement without a plan): what isn't in every plan that exists.
    c = [_op("Gather", None, _op("Project", None, _op("ColumnStoreScan", "customers")))]
    d3 = hx.plan_diff([[_op("Gather", None, _op("Project"))], None, c])
    assert d3["extra"] == [[], None, ["ColumnStoreScan customers"]] and d3["ops"] == [2, None, 3]
    assert hx.plan_diff([[_op("Gather")], None]) is None, "one plan: nothing to compare"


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
              "1:1:2": {"query_text": B_SQL, "context_database": "SASDP"},
              "1:1:3": {"query_text": C_SQL, "context_database": "OTHER"}}

    def event(key: str) -> dict[str, Any]:
        if key not in events:
            raise LookupError("gone")
        return {"key": key, **events[key]}

    def explain(statement: str, database: str | None) -> dict[str, Any]:
        explained.append((statement, database))
        mid = _op("Sort" if "ORDER BY" in statement else "Project", None, _op("ColumnStoreScan", "customers"),
                  *([_op("Broadcast", None, _op("ColumnStoreScan", "cities"))] if "JOIN" in statement else []))
        ops = [_op("Gather", None, mid)]
        return {"kind": "explain", "operators": ops, "missing_histograms": [], "warnings": [], "total_ms": None, "raw": "{}"}
    monkeypatch.setattr(qh, "_event", event)
    monkeypatch.setattr(qh, "_explain_json", explain)
    return explained


def test_compare_runs_and_saved(fake_cluster: list) -> None:
    a = _add_runs(A_SQL, "SASDP", [2000, 2000])
    b = _add_runs(B_SQL, "SASDP", [1000, 1000])
    saved = saved_sql.add(B_SQL, "SASDP", source="Query History")
    d = hx.compare_statements([{"key": "1:1:1"}, {"saved": saved["id"]}])
    sa, sb = d["sides"]
    assert sa["name"] == "A" and sb["name"] == "B" and sa["stmt"] == a and sb["stmt"] == b == saved["stmt"]
    assert sa["sql"] == A_SQL and sb["from"] == "saved"
    assert sa["stats"]["runs"] == 2 and sb["stats"]["avg_ms"] == 1000
    assert d["change"][0] is None and d["change"][1]["avg_ms"] == -50.0 and d["change"][1]["runs"] == 0
    assert d["plan_diff"]["extra"] == [["Project"], ["Sort"]]
    assert "raw" not in sa["plan"]["tree"], "no raw JSON in the result"
    assert sa["run_why_not"] is None and sb["run_why_not"] is None
    assert all(s.startswith("EXPLAIN JSON SELECT") and db == "SASDP" for s, db in fake_cluster)
    r = hx.query_history_compare_statements([{"key": "1:1:1"}, {"key": "1:1:2"}])
    assert "B vs A: avg -50.0%" in r.content[0].text and len(r.content[0].text) < 4000


def test_compare_three_and_the_limits(fake_cluster: list) -> None:
    _add_runs(A_SQL, "SASDP", [2000])
    _add_runs(C_SQL, "OTHER", [3000])
    d = hx.compare_statements([{"key": "1:1:1"}, {"key": "1:1:2"}, {"key": "1:1:3"}])
    assert [s["name"] for s in d["sides"]] == ["A", "B", "C"] and d["sides"][2]["database"] == "OTHER"
    assert d["change"][2]["avg_ms"] == 50.0 and d["change"][1]["avg_ms"] is None, "B has no stored runs"
    extra = d["plan_diff"]["extra"]
    assert extra[0] == ["Project"] and extra[1] == ["Sort"] and "Broadcast" in extra[2] and "ColumnStoreScan cities" in extra[2]
    summary = hx._many_summary(d)
    assert "C vs A: avg +50.0%" in summary and "- C: Broadcast" in summary
    with pytest.raises(ValueError, match="2 to 4"):
        hx.compare_statements([{"key": "1:1:1"}])
    with pytest.raises(ValueError, match="2 to 4"):
        hx.compare_statements([{"key": "1:1:1"}] * 5)
    with pytest.raises(LookupError, match="^C: "):
        hx.compare_statements([{"key": "1:1:1"}, {"key": "1:1:2"}, {"key": "9:9:9"}])


def test_compare_two_plan_cache_text_is_not_explained(fake_cluster: list, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = {"plan_key": "1:10", "text": "SELECT name FROM customers WHERE id = @", "text_len": 39, "database": "SASDP",
            "stmt": "abc", "plan_id": 10, "node_id": 1}
    monkeypatch.setattr(history_store, "stored_plan", lambda k: plan if k == "1:10" else None)
    d = hx.compare_statements([{"plan_key": "1:10"}, {"key": "1:1:1"}])
    sa = d["sides"][0]
    assert sa["plan"]["tree"] is None and "placeholders" in sa["plan"]["error"]
    assert d["plan_diff"] is None and "placeholders" in sa["run_why_not"]
    assert len(fake_cluster) == 1, "only B was explained"
    assert "Plan A: Plan cache text" in hx._many_summary(d)
    with pytest.raises(ValueError, match="A: Plan cache text"):
        hx.query_history_compare_statements_start([{"plan_key": "1:10"}, {"key": "1:1:1"}])
    with pytest.raises(LookupError):
        hx.compare_statements([{"key": "9:9:9"}, {"key": "1:1:1"}])
    with pytest.raises(ValueError):
        hx.compare_statements([{}, {"key": "1:1:1"}])


@pytest.fixture()
def fake_runs(monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    """compare's cluster faked: each statement's side is told by its table, A 10 ms, B 20 ms, C 40 ms."""
    import threading

    seen: dict[str, list] = {"connected": [], "ran": [], "threads": []}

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
            return [(len(seen["connected"]),)]

        def close(self) -> None:
            pass
    Conn.cursor = lambda self: Cur(self)  # type: ignore[attr-defined]

    def connect(dbname: str | None) -> Conn:
        seen["connected"].append(dbname)
        return Conn(dbname)

    def timed(conn: Conn, sql: str, timeout_s: float, job: str, conn_id: int, rtt: float) -> dict[str, Any]:
        side = "C" if "cities" in sql else "B" if "other_t" in sql else "A"
        seen["ran"].append((side, conn.dbname))
        return {"ms": {"A": 10, "B": 20, "C": 40}[side], "wall_ms": 50, "rows": 5}
    monkeypatch.setattr(compare, "_connect", connect)
    monkeypatch.setattr(compare, "_timed", timed)
    monkeypatch.setattr(compare, "_rtt", lambda conn: 0.001)
    real_thread = threading.Thread

    def thread(*a: Any, **k: Any) -> Any:
        t = real_thread(*a, **k)
        seen["threads"].append(t)
        return t
    monkeypatch.setattr(compare.threading, "Thread", thread)
    monkeypatch.setattr(compare, "_jobs", {})
    return seen


def _finish(seen: dict[str, list], job_id: str) -> dict[str, Any]:
    for t in seen["threads"]:
        t.join(10)
    return compare.status(job_id)


def test_run_two_alternates_with_each_side_in_its_database(fake_runs: dict[str, list]) -> None:
    with pytest.raises(ValueError, match="B isn't a plain read"):
        compare.start_many([(A_SQL, "SASDP"), ("UPDATE t SET x = 1", "OTHER")])
    with pytest.raises(ValueError, match="2 to 4"):
        compare.start_many([(A_SQL, "SASDP")])
    job = compare.start_many([(A_SQL + ";", "SASDP"), ("SELECT x FROM other_t", "OTHER")], runs=2)
    st = _finish(fake_runs, job["id"])
    assert st["state"] == "done" and st["total_runs"] == 4 and st["done_runs"] == 4
    assert fake_runs["ran"] == [("A", "SASDP"), ("B", "OTHER"), ("B", "OTHER"), ("A", "SASDP")], "alternating, each in its own database"
    assert sorted(fake_runs["connected"], key=str) == ["OTHER", "SASDP"]
    q = st["queries"][0]
    assert q["summary"]["a"]["median_ms"] == 10 and q["summary"]["b"]["median_ms"] == 20 and q["rows_match"] is True
    assert "_sql" not in q and "sql" not in q, "the full SQL stays on the server"
    assert compare._jobs[job["id"]]["queries"][0]["_sql"]["a"] == A_SQL, "without the ;"
    assert hx._compare_summary(st).startswith("Comparison statements vs A, B: done") and "A 10 ms, B 20 ms; rows match" in hx._compare_summary(st)


def test_run_three_rotates(fake_runs: dict[str, list]) -> None:
    job = compare.start_many([(A_SQL, "SASDP"), ("SELECT x FROM other_t", "OTHER"), (C_SQL, "OTHER")], runs=3)
    st = _finish(fake_runs, job["id"])
    assert st["total_runs"] == 9 and st["done_runs"] == 9
    assert [s for s, _ in fake_runs["ran"]] == list("ABC" "BCA" "CAB"), "each round starts with the next statement"
    q = st["queries"][0]
    assert [s["label"] for s in q["sides"]] == ["A", "B", "C"] and len(q["c"]) == 3
    assert q["summary"]["c"] == {"runs": 3, "median_ms": 40, "avg_ms": 40.0, "rows": 5}


def test_table_comparison_still_alternates(fake_runs: dict[str, list]) -> None:
    job = compare._launch("db.t", "db.t2", [{"shape": "s", "sql": "SELECT a FROM customers", "new_sql": "SELECT a FROM other_t",
                                              "database": "db"}], 2, 60)
    st = _finish(fake_runs, job["id"])
    q = st["queries"][0]
    assert [s for s, _ in fake_runs["ran"]] == ["A", "B", "B", "A"] and q["old_median_ms"] == 10 and q["new_median_ms"] == 20
    assert st["total_runs"] == 4 and q["speedup"] == 0.5


# ------------------------------------------------------------------ Ask Claude about the comparison (in the app)

@pytest.fixture()
def fake_claude(monkeypatch: pytest.MonkeyPatch) -> list:
    """The in-app assistant faked: ask() records the prompt and answers at once."""
    from singlestore_mcp import assistant

    prompts: list = []

    def ask(editor_id: str, prompt: str, deliver: Any, profile: Any = None, retry_key: Any = None) -> bool:
        prompts.append(prompt)
        deliver(editor_id, "Use B.", "claude")
        return True
    monkeypatch.setattr(assistant, "ask", ask)
    monkeypatch.setattr(assistant, "job_state", lambda editor_id: None)
    monkeypatch.setattr(qh, "_answers", {})
    return prompts


def test_ask_compare_prompt_is_built_on_the_server(fake_cluster: list, fake_runs: dict[str, list], fake_claude: list) -> None:
    _add_runs(A_SQL, "SASDP", [2000])
    _add_runs(C_SQL, "OTHER", [1000])
    refs = [{"key": "1:1:1"}, {"key": "1:1:2"}, {"key": "1:1:3"}]
    job = hx.query_history_compare_statements_start(refs, runs=2).structured_content
    _finish(fake_runs, job["id"])
    r = hx.query_history_ask_compare(refs, job_id=job["id"]).structured_content
    assert r["key"] == hx.compare_key(refs) and r["key"].startswith("compare:")
    prompt = fake_claude[-1]
    for sql in (A_SQL, B_SQL, C_SQL):
        assert sql in prompt
    assert "deep analysis" in prompt and "Don't run the slow statements" in prompt
    assert "Plans differ (operators not in all plans)" in prompt and "- C: Broadcast" in prompt
    assert "ColumnStoreScan cities" in prompt and "  Sort" in prompt, "each plan's EXPLAIN operator lines"
    assert "Run all (2× each" in prompt and "- C: median" in prompt and "vs A)" in prompt
    assert "vs A: avg -50.0%" in prompt, "the figures against A"
    ans = qh.query_history_answer(r["key"]).structured_content
    assert ans["answer"]["text"] == "Use B."
    # An own question replaces the default one; without a job there are no run results.
    hx.query_history_ask_compare(refs[:2], question="Which is cheaper on memory?")
    assert fake_claude[-1].startswith("Question: Which is cheaper on memory?") and "Run all" not in fake_claude[-1]
    assert hx.compare_key(refs[:2]) != hx.compare_key(refs) and hx.compare_key([{"key": "1:1:1", "stmt": "x"}]) == hx.compare_key([{"key": "1:1:1"}])


def test_ask_compare_waits_for_another_question(fake_cluster: list, monkeypatch: pytest.MonkeyPatch) -> None:
    from singlestore_mcp import assistant

    monkeypatch.setattr(assistant, "job_state", lambda editor_id: {"state": "running"})
    monkeypatch.setitem(qh._asking, "key", "1:1:9")
    with pytest.raises(ValueError, match="still answering about another query"):
        hx.query_history_ask_compare([{"key": "1:1:1"}, {"key": "1:1:2"}])


def test_secrets_are_masked_in_the_prompt(fake_cluster: list) -> None:
    d = hx.compare_statements([{"key": "1:1:1"}, {"key": "1:1:2"}])
    d["sides"][0]["sql"] = "SELECT * FROM t WHERE password = 'hunter2'"
    from singlestore_mcp import sas_ep

    assert sas_ep.masked(d["sides"][0]["sql"]) in hx.compare_prompt(d, None, None)


# ------------------------------------------------------------------ saved comparisons

def test_saved_comparisons_store(store: Any) -> None:
    stmts = [{"name": "A", "sql": A_SQL, "database": "SASDP", "stmt": "s1"}, {"name": "B", "sql": "SELECT " + "x" * 30000, "database": None, "stmt": "s2"}]
    with pytest.raises(ValueError):
        saved_sql.add_comparison("x", stmts[:1])
    item = saved_sql.add_comparison("", stmts, {"sides": []}, {"done_runs": 4}, {"text": "Use A", "kind": "claude"}, "why?")
    assert item["name"] == "A vs B" and item["statement_count"] == 2 and item["has_runs"] and item["has_answer"]
    full = saved_sql.comparison(item["id"])
    assert full["statements"][0]["sql"] == A_SQL and full["statements"][1]["truncated"] and len(full["statements"][1]["sql"]) == saved_sql.MAX_SQL
    assert full["question"] == "why?" and full["data"] == {"sides": []}
    assert saved_sql.rename_comparison(item["id"], "Before / after") and saved_sql.comparisons()[0]["name"] == "Before / after"
    with pytest.raises(ValueError):
        saved_sql.rename_comparison(item["id"], "  ")
    assert not saved_sql.rename_comparison("nope", "x")
    assert saved_sql.items() == [] and saved_sql.tests() == [], "the other saved things are untouched"
    assert saved_sql.delete_comparison(item["id"]) and not saved_sql.delete_comparison(item["id"])
    assert saved_sql.comparisons() == [] and saved_sql.comparison(item["id"]) is None


def test_save_open_and_compare_again(fake_cluster: list, fake_runs: dict[str, list], fake_claude: list) -> None:
    _add_runs(A_SQL, "SASDP", [2000])
    refs = [{"key": "1:1:1"}, {"key": "1:1:3"}]
    shown = hx.query_history_compare_statements(refs).structured_content
    explained = len(fake_cluster)
    job = hx.query_history_compare_statements_start(refs, runs=1).structured_content
    _finish(fake_runs, job["id"])
    hx.query_history_ask_compare(refs, job_id=job["id"])
    r = hx.query_history_comparison_save(refs, "Join or not", job_id=job["id"], question=None).structured_content
    assert len(fake_cluster) == explained, "the figures as shown: no second EXPLAIN"
    assert r["comparison"]["name"] == "Join or not" and r["comparisons"][0]["has_runs"] and r["comparisons"][0]["has_answer"]
    cid = r["comparison"]["id"]
    c = hx.query_history_comparison(cid).structured_content
    assert [s["sql"] for s in c["statements"]] == [A_SQL, C_SQL] and c["statements"][1]["database"] == "OTHER"
    assert c["data"]["sides"][0]["stats"] == shown["sides"][0]["stats"] and c["job"]["queries"][0]["summary"]["b"]["median_ms"] == 40
    assert c["answer"]["text"] == "Use B."
    # Compare again works from the saved statements alone (the history may be gone), with the same refusals.
    qh_event = qh._event
    try:
        qh._event = lambda key: (_ for _ in ()).throw(LookupError("aged out"))
        again = hx.compare_statements([{"comparison": cid, "n": 0}, {"comparison": cid, "n": 1}])
        assert [s["sql"] for s in again["sides"]] == [A_SQL, C_SQL] and again["sides"][0]["from"] == "comparison"
        assert "Join or not" in again["sides"][0]["label"]
    finally:
        qh._event = qh_event
    with pytest.raises(LookupError, match="B: "):
        hx.compare_statements([{"comparison": cid, "n": 0}, {"comparison": cid, "n": 7}])
    saved = saved_sql.add_comparison("cut", [{"name": "A", "sql": A_SQL, "database": "SASDP", "stmt": "s"},
                                             {"name": "B", "sql": "SELECT name FROM customers WHERE id = @", "database": "SASDP",
                                              "stmt": "p", "parameterized": True}])
    with pytest.raises(ValueError, match="B: Plan cache text"):
        hx.query_history_compare_statements_start([{"comparison": saved["id"], "n": 0}, {"comparison": saved["id"], "n": 1}])
    assert hx.query_history_comparison_rename(cid, "Renamed").structured_content["renamed"]
    assert hx.query_history_comparison_delete(cid).structured_content["deleted"]
    with pytest.raises(LookupError):
        hx.query_history_comparison(cid)
