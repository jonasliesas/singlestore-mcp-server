"""SQL Editor → Explain: the Query History's analysis on the editor's SQL (sql_editor_explain), PROFILE of a read
(sql_editor_profile / _wait / _stop; never a SAS EP call) and the in-app Claude (sql_editor_explain_ask, answered through
query_history_answer). Offline: EXPLAIN, SHOW CREATE TABLE, the PROFILE run and Claude are faked."""

from __future__ import annotations

import json
import threading
from typing import Any

import pytest

from singlestore_mcp import chat, compare, query_advisor
from singlestore_mcp.apps import query_history as qh
from singlestore_mcp.apps import sql_editor as se

SQL = "SELECT o.id, c.name FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.day > '2026-01-01'"
EP_CALLS = [
    "SELECT * FROM EP.h0123456789ABCDEF0123456789ABCDEF_EP(TABLE(SELECT * FROM t))",
    "SELECT EP.h0123456789abcdef0123456789abcdef_EP(a, b) FROM t",
    "SELECT * FROM sasepFunction(TABLE(SELECT * FROM t), 'x')",
    "/* SAS */ SELECT `sasepFunction`(1)",
]


def _tree() -> dict[str, Any]:
    scan = lambda t, rows: {"op": "ColumnStoreScan", "table": t, "db": "SASDP", "index": "KEY __UNORDERED () USING CLUSTERED COLUMNSTORE",  # noqa: E731
                            "est_table_rows": str(rows), "storage": "columnar"}
    ops = [{"op": "Gather", "est_rows": "10", "inputs": [
        {"op": "NestedLoopJoin", "inputs": [
            {"op": "ColumnStoreFilter", "inputs": [scan("orders", 5_000_000)]},
            {"op": "Broadcast", "flags": [["warn", "Broadcast"]], "inputs": [scan("customers", 200_000)]}]}]}]
    return {"kind": "explain", "operators": ops, "warnings": [], "total_ms": None, "raw": json.dumps({"explain": ops}),
            "missing_histograms": [{"database": "SASDP", "table": "orders", "columns": ["day"]}]}


@pytest.fixture()
def fake_cluster(monkeypatch: pytest.MonkeyPatch) -> list:
    seen: list = []

    def query(sql: str, params: tuple = (), database: str | None = None) -> list[dict[str, Any]]:
        seen.append((sql, database))
        if "EXPLAIN " in sql:
            if "nope" in sql:
                raise RuntimeError("Table 'SASDP.nope' doesn't exist")
            return [{"EXPLAIN": "Gather partitions:all"}, {"EXPLAIN": "NestedLoopJoin"}, {"EXPLAIN": "Broadcast"}]
        if "SHOW CREATE TABLE" in sql:
            return [{"Create Table": "CREATE TABLE `orders` (`id` bigint, SHARD KEY (`id`), SORT KEY ())"}]
        raise AssertionError(f"unexpected query: {sql}")

    def explain_json(statement: str, database: str | None) -> dict[str, Any]:
        seen.append((statement, database))
        if "nope" in statement:
            raise RuntimeError("Table 'SASDP.nope' doesn't exist")
        return _tree()

    monkeypatch.setattr(qh, "_query", query)
    monkeypatch.setattr(qh, "_explain_json", explain_json)
    monkeypatch.setattr(query_advisor, "column_counts", lambda tables: {})
    monkeypatch.setattr(se, "_analyses", {})
    monkeypatch.setattr(se, "_measured", {})
    return seen


def test_explain_raw_sql_gives_the_query_history_findings(fake_cluster: list) -> None:
    a = qh.analyze_sql(f"-- mine\n{SQL};", "SASDP")
    assert a["sql"] == SQL and a["database"] == "SASDP" and a["plan"] is None and a["sas_ep"] is None
    titles = [r["title"] for r in a["recommendations"]]
    assert "Missing column statistics" in titles and "Nested-loop join" in titles
    assert "A table is broadcast to every leaf" in titles
    assert any("no sort key" in t for t in titles), titles
    assert a["profile_allowed"] and a["profile_why_not"] is None
    # EXPLAIN text and JSON ran in the editor's database (they compile; nothing runs).
    assert (f"EXPLAIN {SQL}", "SASDP") in [(s.replace("/* s2-query-history */ ", ""), d) for s, d in fake_cluster]
    assert (f"EXPLAIN JSON {SQL}", "SASDP") in fake_cluster


def test_explain_tool_result_stays_small(fake_cluster: list, monkeypatch: pytest.MonkeyPatch) -> None:
    r = se.sql_editor_explain(SQL, "SASDP")
    d = r.structured_content
    assert d["key"] == se.explain_key(SQL, "SASDP") and d["key"].startswith("editor:")
    assert "raw" not in d["tree"] and d["tree"]["raw_id"] and "event" not in d
    assert json.loads(se.sql_editor_plan_text(d["tree"]["raw_id"]).structured_content["text"])["explain"]
    assert d["explain"]["lines"] == ["Gather partitions:all", "NestedLoopJoin", "Broadcast"]
    assert "Nested-loop join" in r.content[0].text and len(json.dumps(d)) < se._RESULT_MAX + 2000
    # A long EXPLAIN text and a huge tree stay on the server.
    monkeypatch.setattr(se, "_TEXT_INLINE", 10)
    monkeypatch.setattr(se, "_RESULT_MAX", 500)
    d = se.sql_editor_explain(SQL, "SASDP").structured_content
    assert d["explain"]["lines"] == [] and d["explain"]["text_id"] and d["explain"]["line_count"] == 3
    assert d["tree"]["too_big"] and d["tree"]["operators"] == [] and all("ddl" not in t for t in d["tables"])


def test_explain_refusals(fake_cluster: list) -> None:
    for sql in ("SHOW TABLES", "CREATE TABLE t (a int)", "DROP TABLE x"):
        with pytest.raises(ValueError, match="EXPLAIN only applies"):
            qh.analyze_sql(sql, "SASDP")
    with pytest.raises(ValueError, match="no SQL to explain"):
        qh.analyze_sql("  ;\n", "SASDP")
    with pytest.raises(ValueError, match="EXPLAIN failed: Table 'SASDP.nope'"):
        qh.analyze_sql("SELECT * FROM nope", "SASDP")
    # A SAS EP call is explained (compiled), but never profiled.
    a = qh.analyze_sql(EP_CALLS[0], "SASDP")
    assert not a["profile_allowed"] and "SAS Embedded Process" in a["profile_why_not"] and a["sas_ep"] is None
    d = qh.analyze_sql("DELETE FROM orders WHERE id = 1", "SASDP")
    assert not d["profile_allowed"] and "SELECT / WITH" in d["profile_why_not"]


@pytest.fixture()
def fake_profile(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"runs": [], "release": threading.Event(), "kill": []}

    def run(target: str, database: str | None, timeout_s: float, on_start: Any = None) -> dict[str, Any]:
        seen["runs"].append((target, database, timeout_s))
        if on_start:
            on_start(77, "job1")
        if "slow" in target and not seen["release"].wait(10):
            raise RuntimeError("timed out")
        if seen["kill"]:
            raise RuntimeError("Query execution was interrupted")
        ops = [{"op": "Gather", "m": {"actual_total_time": 40, "actual_row_count": 10}, "inputs": [
            {"op": "ColumnStoreScan", "table": "orders", "m": {"actual_total_time": 35, "actual_row_count": 5000}}]}]
        return {"kind": "profile", "operators": ops, "missing_histograms": [], "warnings": [], "total_ms": 42,
                "raw": "{\"profile\": []}", "wall_ms": 50}

    def kill(conn_id: int, job: str) -> bool:
        seen["kill"].append((conn_id, job))
        seen["release"].set()
        return True

    monkeypatch.setattr(qh, "_profile_run", run)
    monkeypatch.setattr(compare, "_kill", kill)
    monkeypatch.setattr(se, "_profiles", {})
    monkeypatch.setattr(se, "_measured", {})
    return seen


def test_profile_never_runs_sas_ep_calls_or_writes(fake_profile: dict[str, Any]) -> None:
    for sql in EP_CALLS:
        with pytest.raises(ValueError, match="SAS Embedded Process"):
            se.sql_editor_profile(sql, "SASDP")
        with pytest.raises(ValueError, match="SAS Embedded Process"):
            qh.profile_sql(sql, "SASDP")
    for sql in ("DELETE FROM orders", "SELECT * FROM t INTO OUTFILE '/tmp/x'", "SELECT * FROM t FOR UPDATE", "SHOW TABLES"):
        with pytest.raises(ValueError):
            se.sql_editor_profile(sql, "SASDP")
    assert fake_profile["runs"] == [], "nothing was profiled"


def test_profile_a_read(fake_profile: dict[str, Any]) -> None:
    d = se.sql_editor_profile(f"{SQL};", "SASDP", timeout_s=99999).structured_content
    assert not d["pending"] and d["total_ms"] == 42 and d["raw_id"] and "raw" not in d
    assert d["operators"][0]["op"] == "Gather"
    assert fake_profile["runs"] == [(SQL, "SASDP", 1800.0)], "trailing ; gone, timeout capped at 30 min"
    measured = se._measured[se.explain_key(SQL, "SASDP")]
    assert measured["total_ms"] == 42 and measured["slowest"][0] == {"op": "Gather", "table": None, "ms": 40, "rows": 10}


def test_profile_pending_then_stop(fake_profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(se, "PROFILE_WAIT_S", 0.2)
    d = se.sql_editor_profile("SELECT slow FROM big", "SASDP").structured_content
    assert d["pending"] and d["job"]
    assert se.sql_editor_profile_wait(d["job"]).structured_content["pending"]
    assert se.sql_editor_profile_stop(d["job"]).structured_content["stopped"]
    assert fake_profile["kill"] == [(77, "job1")]
    with pytest.raises(ValueError, match="Stopped"):
        se._wait_profile(d["job"], 5)
    assert not se.sql_editor_profile_stop(d["job"]).structured_content["stopped"], "nothing left to stop"
    with pytest.raises(LookupError):
        se.sql_editor_profile_wait("nope")


def test_ask_claude_about_the_plan(fake_cluster: list, fake_profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from singlestore_mcp import assistant

    prompts: list = []

    def ask(editor_id: str, prompt: str, deliver: Any, profile: Any = None, retry_key: Any = None) -> bool:
        prompts.append(prompt)
        deliver(editor_id, "Shard both on customer_id.", "claude")
        return True
    monkeypatch.setattr(assistant, "ask", ask)
    monkeypatch.setattr(assistant, "job_state", lambda editor_id: None)
    monkeypatch.setattr(qh, "_answers", {})
    se.sql_editor_explain(SQL, "SASDP")
    explained = len(fake_cluster)
    se.sql_editor_profile(SQL, "SASDP")
    r = se.sql_editor_explain_ask(SQL, "SASDP").structured_content
    assert len(fake_cluster) == explained, "the analysis as shown: no second EXPLAIN"
    assert r["key"] == se.explain_key(SQL, "SASDP")
    p = prompts[-1]
    assert SQL in p and "hasn't run" in p and "Nested-loop join" in p and "EXPLAIN:\n```\nGather partitions:all" in p
    assert "PROFILE (the user ran it once): 42 ms" in p and "Gather 40 ms / 10 rows" in p
    assert "CREATE TABLE `orders`" in p and "Don't run the statement itself" in p
    assert qh.query_history_answer(r["key"]).structured_content["answer"]["text"] == "Shard both on customer_id."
    se.sql_editor_explain_ask(SQL, "OTHER", question="Is the broadcast a problem?")
    assert prompts[-1].startswith("Question: Is the broadcast a problem?") and "PROFILE" not in prompts[-1]


def test_new_tools_are_classified_for_the_chat() -> None:
    table = chat.policy_table()
    want = {"sql_editor_explain": "read", "sql_editor_plan_text": "read", "sql_editor_profile": "confirm",
            "sql_editor_profile_wait": "read", "sql_editor_profile_stop": "do", "sql_editor_explain_ask": "never"}
    assert {t: table[t]["policy"] for t in want} == want
