"""Actions on selected SQL Editor history entries: a SingleStore entry carries a ``ref`` ({"editor": id}) that the server
resolves from its own copy of the editor's history (full SQL, database, connection), so Compare / ☆ Save / → Workload
never take SQL text from the page. Runs as SAS (PROC SQL, FedSQL, CAS, SAS code) aren't SingleStore SQL: they get no
ref and a ref to one is refused with the reason. Offline: the stores are temp files."""

from __future__ import annotations

from typing import Any

import pytest

from singlestore_mcp import history_store, saved_sql
from singlestore_mcp import sql_editor_state as es
from singlestore_mcp import workload as wl
from singlestore_mcp.apps import history_extras as hx
from singlestore_mcp.apps import sql_editor

READ = "SELECT name FROM customers WHERE id = 42"
READ2 = "SELECT COUNT(*) FROM orders WHERE region = 'north'"
WRITE = "UPDATE customers SET name = 'x' WHERE id = 1"
PROCSQL = "select make, count(*) from sashelp.cars group by make"


@pytest.fixture()
def home(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.delenv("SINGLESTORE_MCP_WORKLOADS_DIR", raising=False)
    monkeypatch.setattr(history_store, "source_id", lambda: "offline:3306")
    es.add_history(READ, "SASDP", ok=True, elapsed_ms=12.5, rows=1, connection="dev")
    es.add_history(READ2, "SASDP", ok=True, elapsed_ms=40, rows=1, connection="dev")
    es.add_history(WRITE, "SASDP", ok=True, kind="write", affected=1, connection="dev")
    es.add_history(PROCSQL, "SASHELP", ok=True, language="procsql", connection="Zeus")
    return tmp_path


def _ids() -> dict[str, int]:
    return {e["sql"]: e["id"] for e in es.list_history()["entries"]}


def test_the_history_list_gives_singlestore_entries_a_ref_and_their_saved_key(home: Any) -> None:
    data = sql_editor.sql_editor_history().structured_content
    by_sql = {e["sql"]: e for e in data["entries"]}
    assert by_sql[READ]["ref"] == {"editor": by_sql[READ]["id"]}
    assert by_sql[READ]["stmt"] == saved_sql.key_of(READ, "SASDP")
    assert "ref" not in by_sql[PROCSQL] and "stmt" not in by_sql[PROCSQL], "a SAS run isn't SingleStore SQL"
    assert data["saved_keys"] == []
    saved_sql.add(READ, "SASDP", "SQL Editor")
    assert sql_editor.sql_editor_history().structured_content["saved_keys"] == [by_sql[READ]["stmt"]]


def test_an_editor_ref_resolves_from_the_servers_copy(home: Any) -> None:
    ids = _ids()
    a = hx._resolve({"editor": ids[READ]})
    assert a["sql"] == READ and a["database"] == "SASDP" and a["from"] == "editor" and not a["parameterized"]
    assert a["label"] == f"SQL Editor history #{ids[READ]} (dev, SASDP)" and a["connection"] == "dev"
    assert a["stmt"] == saved_sql.key_of(READ, "SASDP") and not a["truncated"]
    assert hx._why_not(a, "run") is None
    assert hx._why_not(hx._resolve({"editor": ids[WRITE]}), "run").startswith("Only plain reads")
    with pytest.raises(ValueError, match="ran as PROC SQL \\(SAS\\), not as SingleStore SQL"):
        hx._resolve({"editor": ids[PROCSQL]})
    with pytest.raises(LookupError, match="history entry is gone"):
        hx._resolve({"editor": 9999})
    with pytest.raises(ValueError, match="isn't valid"):
        hx._resolve({"editor": "x"})
    # Compare keys tell editor entries apart; Compare resolves them in order (A is the baseline).
    assert hx.compare_key([{"editor": 1}, {"editor": 2}]) != hx.compare_key([{"editor": 1}, {"editor": 3}])
    sides = hx._resolve_all([{"editor": ids[READ]}, {"editor": ids[READ2]}])
    assert [s["name"] for s in sides] == ["A", "B"] and sides[1]["sql"] == READ2


def test_a_cut_statement_is_marked_truncated(home: Any) -> None:
    es.add_history("SELECT " + "1, " * 10_000 + "1", None, ok=True)
    e = es.list_history()["entries"][0]
    assert e["sql_truncated"]
    s = hx._resolve({"editor": e["id"]})
    assert s["truncated"] and hx._why_not(s, "run").startswith("Only the start")


def test_save_many_saves_editor_entries_once_and_says_why_a_sas_run_is_not(home: Any) -> None:
    ids = _ids()
    refs = [{"editor": ids[READ], "stats": {"ms": 12.5}}, {"editor": ids[READ2]}, {"editor": ids[PROCSQL]}]
    r = hx.saved_sql_save_many(refs, "SQL Editor").structured_content
    assert r["saved"] == 2 and r["already"] == 0 and len(r["failed"]) == 1 and "not as SingleStore SQL" in r["failed"][0]
    items = {i["sql"]: i for i in saved_sql.items()}
    assert set(items) == {READ, READ2} and items[READ]["source"] == "SQL Editor" and items[READ]["stats"] == {"ms": 12.5}
    assert items[READ]["database"] == "SASDP"
    again = hx.saved_sql_save_many(refs[:2], "SQL Editor").structured_content
    assert again["saved"] == 0 and again["already"] == 2
    # Copy (query_history_statements) reads the same server copy.
    st = hx.query_history_statements([{"editor": ids[READ2]}, {"editor": ids[PROCSQL]}]).structured_content["statements"]
    assert st[0]["sql"] == READ2 and st[0]["database"] == "SASDP" and "error" in st[1]


def test_workload_from_editor_entries_keeps_plain_reads(home: Any) -> None:
    ids = _ids()
    d = hx.workload_from_refs([{"editor": ids[READ]}, {"editor": ids[READ2]}, {"editor": ids[WRITE]}, {"editor": ids[PROCSQL]},
                               {"editor": ids[READ]}], "editor picks")
    assert d["statements"] == 2
    reasons = {x["reason"] for x in d["skipped"]}
    assert any(r.startswith("Only plain reads") for r in reasons)
    assert any("not as SingleStore SQL" in r for r in reasons)
    assert "the same statement is already in the workload" in reasons
    w = wl.get("editor picks")
    assert [s["sql"] for s in w["statements"]] == [READ, READ2] and all(s["database"] == "SASDP" for s in w["statements"])
    assert "SQL Editor" in w["description"]
