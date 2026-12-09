"""Actions on selected rows (Query History → Queries / ★ Saved and the Cluster Monitor's Queries tab): the monitor keeps
the statements it showed server-side (``ref``: {"monitor": id}) so Compare / Save / → Workload never take SQL from the
page; Copy reads the full SQL of the selection, Save saves several at once, → Workload makes a saved workload of the
plain reads. Offline: the history's trace read is faked, the stores are temp files."""

from __future__ import annotations

from typing import Any

import pytest

from singlestore_mcp import chat, history_store, saved_sql
from singlestore_mcp import workload as wl
from singlestore_mcp.apps import cluster_monitor as cm
from singlestore_mcp.apps import history_extras as hx
from singlestore_mcp.apps import query_history as qh

RUN_SQL = "SELECT COUNT(*) FROM orders WHERE region = 'north'"
PLAN_SQL = "SELECT * FROM SASDP.prices WHERE sku = ^"
HIST_SQL = "SELECT name FROM customers WHERE id = 42"


@pytest.fixture()
def home(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.delenv("SINGLESTORE_MCP_WORKLOADS_DIR", raising=False)
    monkeypatch.setattr(history_store, "source_id", lambda: "offline:3306")
    monkeypatch.setattr(history_store, "safe_sync", lambda **k: {})
    monkeypatch.setattr(hx, "_recent", {})
    monkeypatch.setattr(cm, "_shown", {})
    events = {"1:1:1": {"query_text": HIST_SQL, "context_database": "SASDP"},
              "1:1:2": {"query_text": "UPDATE customers SET name = 'x' WHERE id = 1", "context_database": "SASDP"}}

    def event(key: str) -> dict[str, Any]:
        if key not in events:
            raise LookupError("That query is no longer in the query history.")
        return {"key": key, **events[key]}
    monkeypatch.setattr(qh, "_event", event)
    return tmp_path


def _monitor_data() -> dict[str, Any]:
    return {"queries": [{"node_id": 1, "node": "agg1", "id": 77, "user": "sas", "database": "SASDP", "sql": RUN_SQL,
                         "stmt": history_store.statement_key(RUN_SQL, "SASDP")},
                        {"node_id": 1, "node": "agg1", "id": 80, "user": "sas", "database": None, "sql": None, "command": "Query"}],
            "recent": [{"node_id": 1, "node": "agg1", "database": None, "sql": PLAN_SQL, "runs": 12, "avg_ms": 0.4,
                        "stmt": history_store.statement_key(PLAN_SQL, None, parameterized=True)}]}


def test_the_monitor_keeps_what_it_showed_and_compare_resolves_it(home: Any) -> None:
    d = cm.remember_shown(_monitor_data())
    run, nosql = d["queries"]
    plan = d["recent"][0]
    assert set(run["ref"]) == {"monitor"} and len(run["ref"]["monitor"]) == 16 and "ref" not in nosql
    # The same row read again keeps its id (the selection survives a refresh); another statement gets another.
    again = cm.remember_shown(_monitor_data())
    assert again["queries"][0]["ref"] == run["ref"] and again["recent"][0]["ref"] == plan["ref"] != run["ref"]
    a = hx._resolve(run["ref"])
    assert a["sql"] == RUN_SQL and a["database"] == "SASDP" and a["from"] == "monitor" and not a["parameterized"]
    assert "running" in a["label"] and "conn 77" in a["label"] and a["stmt"] == run["stmt"]
    b = hx._resolve(plan["ref"])
    assert b["parameterized"] and "plan cache" in b["label"] and b["database"] is None
    # Plan cache text can be compared, not run.
    assert hx._why_not(b, "run").startswith("Plan cache text") and hx._why_not(a, "run") is None
    with pytest.raises(LookupError, match="no longer has that statement"):
        hx._resolve({"monitor": "0" * 16})
    assert hx.compare_key([run["ref"], plan["ref"]]) != hx.compare_key([run["ref"], run["ref"]]), "monitor refs are told apart"


def test_the_kept_statements_are_bounded(home: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cm, "_SHOWN_MAX", 3)
    first = cm.remember_shown({"queries": [{"node_id": 1, "id": 1, "sql": "SELECT 1"}]})["queries"][0]["ref"]["monitor"]
    for i in range(2, 6):
        cm.remember_shown({"queries": [{"node_id": 1, "id": i, "sql": f"SELECT {i}"}]})
    assert len(cm._shown) == 3 and cm.shown_statement(first) is None


def test_copy_reads_the_full_sql_in_order_and_says_what_is_gone(home: Any) -> None:
    d = cm.remember_shown(_monitor_data())
    r = hx.query_history_statements([{"key": "1:1:1"}, d["queries"][0]["ref"], {"key": "9:9:9"}, d["recent"][0]["ref"]])
    st = r.structured_content["statements"]
    assert [s.get("sql") for s in st] == [HIST_SQL, RUN_SQL, None, PLAN_SQL]
    assert "no longer" in st[2]["error"] and st[3]["parameterized"] is True
    assert r.content[0].text == "3 statement(s), 1 gone"
    with pytest.raises(ValueError, match="at least one"):
        hx.query_history_statements([])


def test_save_many_skips_the_saved_ones(home: Any) -> None:
    d = cm.remember_shown(_monitor_data())
    saved_sql.add(HIST_SQL, "SASDP", source="Query History")
    r = hx.saved_sql_save_many([{"key": "1:1:1"}, {**d["queries"][0]["ref"], "stats": {"ms": 2000, "user": "sas", "x": 1}},
                                d["recent"][0]["ref"], {"saved": "nope"}], source="Cluster Monitor")
    sc = r.structured_content
    assert (sc["saved"], sc["already"], len(sc["failed"])) == (2, 1, 1), sc
    assert r.content[0].text == "2 saved, 1 already saved, 1 not found"
    items = {i["sql"]: i for i in saved_sql.items()}
    assert items[RUN_SQL]["source"] == "Cluster Monitor" and items[RUN_SQL]["stats"] == {"ms": 2000, "user": "sas"}
    assert items[PLAN_SQL]["parameterized"] and set(sc["keys"]) == set(saved_sql.keys())
    # Again: all already saved.
    again = hx.saved_sql_save_many([{"key": "1:1:1"}, d["queries"][0]["ref"]]).structured_content
    assert (again["saved"], again["already"]) == (0, 2)


def test_workload_from_the_selection_keeps_plain_reads_only(home: Any) -> None:
    d = cm.remember_shown(_monitor_data())
    refs = [{"key": "1:1:1"}, d["queries"][0]["ref"], d["recent"][0]["ref"], {"key": "1:1:2"}, {"key": "1:1:1"}, {"key": "9:9:9"}]
    r = hx.query_history_workload_create(refs, "From monitor")
    sc = r.structured_content
    assert sc["workload"] == "From monitor" and sc["statements"] == 2
    reasons = " | ".join(x["reason"] for x in sc["skipped"])
    assert len(sc["skipped"]) == 4 and "Plan cache text" in reasons and "plain reads" in reasons
    assert "already in the workload" in reasons and "no longer" in reasons
    w = wl.get("From monitor")
    assert [s["sql"] for s in w["statements"]] == [HIST_SQL, RUN_SQL] and w["statements"][1]["database"] == "SASDP"
    assert all(s["per_minute"] == 6 for s in w["statements"]) and not w["settings"]["allow_writes"]
    assert "saved with 2 statement(s); 4 left out" in r.content[0].text
    # Never replaces a workload; nothing replayable is refused with the reasons.
    with pytest.raises(ValueError, match="already exists"):
        hx.query_history_workload_create([{"key": "1:1:1"}], "From monitor")
    with pytest.raises(ValueError, match="None of the selected statements can be replayed: .*Plan cache text"):
        hx.query_history_workload_create([d["recent"][0]["ref"]], "Only plans")
    with pytest.raises(ValueError, match="Name"):
        hx.query_history_workload_create([{"key": "1:1:1"}], "bad/name")


def test_query_history_opens_on_compare_with_handed_over_refs(home: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qh, "collect", lambda min_ms=1000, hours=None, **k: {
        "events": [], "history": {"events": 0}, "plans": [], "kept": {"runs": 0}, "trace": {}, "min_ms": min_ms, "hours": hours})
    monkeypatch.setattr(qh, "_first_slice", lambda full, *a: dict(full))
    monkeypatch.setattr(qh, "_summary", lambda full: "summary")
    refs = [{"monitor": "a" * 16}, {"monitor": "b" * 16}]
    data = qh.query_history(compare=refs).structured_content
    assert data["tab"] == "compare" and data["compare"] == refs
    assert qh.query_history(tab="compare").structured_content["tab"] == "compare"
    assert "compare" not in qh.query_history().structured_content


def test_tests_tab_says_how_many_tests_are_kept(home: Any) -> None:
    assert qh.saved_sql_list().structured_content["max_tests"] == saved_sql.MAX_TESTS == 50


def test_new_tools_are_classified_for_the_chat() -> None:
    table = chat.policy_table()
    want = {"query_history_statements": "read", "saved_sql_save_many": "do", "query_history_workload_create": "do"}
    assert {t: table[t]["policy"] for t in want} == want
