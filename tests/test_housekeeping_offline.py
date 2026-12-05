"""Clean-up of leftover work tables without a cluster: settings, name matching, scan (candidates, size, last use,
risks) and drop (re-checks, dependent views, dry run, one statement per object, the log) over a fake database."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from singlestore_mcp import housekeeping as hk

NOW = dt.datetime(2026, 12, 5, 12, 0, 0)


def _t(schema: str, name: str, created_days: float, *, typ: str = "BASE TABLE", distributed: int = 1,
       altered_days: float | None = None) -> dict[str, Any]:
    return {"TABLE_SCHEMA": schema, "TABLE_NAME": name, "TABLE_TYPE": typ, "STORAGE_TYPE": "COLUMNSTORE",
            "DISTRIBUTED": distributed, "CREATE_TIME": NOW - dt.timedelta(days=created_days),
            "ALTER_TIME": None if altered_days is None else NOW - dt.timedelta(days=altered_days),
            "UPDATE_TIME": None, "CREATE_USER": "sas", "TABLE_COMMENT": ""}


TABLES = [
    _t("work", "_dmAllChars", 30),
    _t("work", "_dmCorrInTbl", 30),
    _t("work", "_dmCorrInTbl2", 2),                  # created recently
    _t("work", "_flw000d7eb2ea03ef511f1_0_0_1", 60, distributed=0),
    _t("sales", "orders", 400),                      # old, but no work-table name
    _t("sales", "customers", 400, altered_days=3),   # old, altered recently
    _t("work", "SASTMP_view_src", 40),
]
VIEWS = [
    {"TABLE_SCHEMA": "work", "TABLE_NAME": "v_corr", "VIEW_DEFINITION": "select * from `work`.`_dmCorrInTbl` where x > 1"},
    {"TABLE_SCHEMA": "rep", "TABLE_NAME": "v_other", "VIEW_DEFINITION": "select * from `_dmAllChars`"},  # another db's table
]
HISTORY = [
    {"TIME": NOW - dt.timedelta(hours=5), "user": "anna", "db": "work", "q": "SELECT COUNT(*) FROM _dmAllChars"},
    {"TIME": NOW - dt.timedelta(days=1), "user": "bob", "db": "sales", "q": "SELECT * FROM _dmCorrInTbl2"},  # other db
    {"TIME": NOW - dt.timedelta(days=20), "user": "cid", "db": "sales", "q": "SELECT * FROM work._flw000d7eb2ea03ef511f1_0_0_1"},
]


class FakeDb:
    """Answers the module's information_schema queries; records every other statement (the drops)."""

    def __init__(self) -> None:
        self.tables = list(TABLES)
        self.views = list(VIEWS)
        self.ran: list[str] = []
        self.fail: set[str] = set()

    def parallel(self, *calls: Any) -> list[Any]:
        return [c() for c in calls]

    def execute(self, sql: str, params: Any = None, **_: Any) -> tuple[list[str], list[dict[str, Any]]]:
        if not sql.startswith(hk.MARKER):
            if sql in self.fail:
                raise RuntimeError("permission denied")
            self.ran.append(sql)
            return [], []
        body = sql[len(hk.MARKER):].strip()
        p = list(params or ())
        if "NOT LIKE" in body:
            assert p[0] == f"%{hk.MARKER}%"  # its own statements never count as use
        if body.startswith("SELECT NOW()"):
            return [], [{"now": NOW}]
        if body.startswith("SELECT CURRENT_USER()"):
            return [], [{"u": "admin@%"}]
        if "information_schema.TABLES" in body and "TABLE_SCHEMA IN" in body:  # drop's re-check
            start = body.index("TABLE_SCHEMA IN (")
            nd = body[start: body.index(")", start)].count("%s")
            dbs, names = set(p[:nd]), set(p[nd:])
            return [], [t for t in self.tables if t["TABLE_SCHEMA"] in dbs and t["TABLE_NAME"] in names]
        if "information_schema.TABLES" in body:
            return [], [t for t in self.tables if t["TABLE_SCHEMA"] not in p and t["TABLE_TYPE"] == "BASE TABLE"]
        if "information_schema.VIEWS" in body:
            return [], list(self.views)
        if "TABLE_STATISTICS" in body:
            return [], [{"DATABASE_NAME": "work", "TABLE_NAME": "_dmAllChars", "master_rows": 1000, "ref_rows": None,
                         "master_mem": 4096, "ref_mem": None},
                        {"DATABASE_NAME": "work", "TABLE_NAME": "_flw000d7eb2ea03ef511f1_0_0_1", "master_rows": None,
                         "ref_rows": 7, "master_mem": None, "ref_mem": 100}]
        if "COLUMNAR_SEGMENTS" in body:
            return [], [{"DATABASE_NAME": "work", "TABLE_NAME": "_dmAllChars", "disk": 1_048_576}]
        if "MV_TRACE_EVENTS" in body and "COUNT(*)" in body:
            return [], [{"n": 12345, "oldest": NOW - dt.timedelta(days=30)}]
        if "MV_TRACE_EVENTS" in body:
            return [], list(HISTORY)
        raise AssertionError(f"unexpected SQL: {body[:200]}")


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDb:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    f = FakeDb()
    monkeypatch.setattr(hk, "db", f)
    return f


# --------------------------------------------------------------------------- settings and helpers


def test_settings_defaults_and_round_trip(fake: FakeDb) -> None:
    s = hk.load_settings()
    assert s["patterns"] == hk.DEFAULT_PATTERNS and s["dry_run"] is True and s["recent_days"] == 7
    saved = hk.save_settings({"patterns": ["_dm*", "*", "%", {"pattern": "_dm*"}, {"pattern": "tmp_*", "kind": "mine"}, 5],
                              "recent_days": "0", "older_than_days": "90", "dry_run": 0, "unknown": 1})
    assert saved["patterns"] == [{"pattern": "_dm*", "kind": "work table"}, {"pattern": "tmp_*", "kind": "mine"}]
    assert saved["recent_days"] == 7 and saved["older_than_days"] == 90 and saved["dry_run"] is False
    assert "unknown" not in json.loads((Path(hk._settings_file())).read_text(encoding="utf-8"))
    assert hk.load_settings() == saved
    Path(hk._settings_file()).write_text("{broken", encoding="utf-8")
    assert hk.load_settings()["patterns"] == hk.DEFAULT_PATTERNS  # unreadable file: defaults


def test_name_matching() -> None:
    assert hk.match_kind("_DMcorr", hk.DEFAULT_PATTERNS)["kind"] == "SAS DM"  # case-insensitive
    assert hk.match_kind("sastmp01", hk.DEFAULT_PATTERNS)["kind"] == "temp"
    assert hk.match_kind("orders", hk.DEFAULT_PATTERNS) is None
    rx = hk._name_re("_dmCorrInTbl")
    assert rx.search("from work._dmcorrintbl where") and not rx.search("from _dmCorrInTbl2")
    assert hk._like("a_b%c") == "%a\\_b\\%c%"
    assert hk.drop_statement("w`d", "t", view=True) == "DROP VIEW IF EXISTS `w``d`.`t`"
    assert hk._bytes(1536) == "1.5 KB" and hk._bytes(0) == "0 B" and hk._bytes(50 * 1024 ** 3) == "50 GB"


# --------------------------------------------------------------------------- scan


def test_scan_finds_work_tables_with_size_use_and_risks(fake: FakeDb) -> None:
    data = hk.scan()
    c = {x["name"]: x for x in data["candidates"]}
    assert set(c) == {"_dmAllChars", "_dmCorrInTbl", "_dmCorrInTbl2", "_flw000d7eb2ea03ef511f1_0_0_1", "SASTMP_view_src"}
    assert data["tables_scanned"] == len(TABLES) and not data["truncated"]

    a = c["_dmAllChars"]
    assert (a["rows"], a["memory_bytes"], a["disk_bytes"], a["size_bytes"]) == (1000, 4096, 1_048_576, 1_052_672)
    assert a["last_used"]["user"] == "anna" and a["risks"] == ["used 5 h ago"] and a["risky"]
    assert a["views"] == []  # rep.v_other names _dmAllChars without the work database: not this table

    corr = c["_dmCorrInTbl"]
    assert corr["views"] == [{"database": "work", "name": "v_corr"}] and corr["risks"] == ["1 dependent view"]
    assert c["_dmCorrInTbl2"]["last_used"] is None  # bob ran the bare name in another database
    assert c["_dmCorrInTbl2"]["risks"] == ["created 2 days ago"]

    flw = c["_flw000d7eb2ea03ef511f1_0_0_1"]
    assert flw["reference"] and flw["rows"] == 7 and flw["size_bytes"] == 100  # one copy for a reference table
    assert flw["last_used"]["user"] == "cid" and not flw["risky"]  # qualified name, 20 days ago
    assert flw["age_days"] == 60.0

    assert data["by_database"]["work"]["tables"] == 5 and data["total_bytes"] == 1_052_772
    assert data["history"] == {"events": 12345, "oldest": (NOW - dt.timedelta(days=30)).isoformat(sep=" ")}
    text = hk.scan_summary(data)
    assert text.startswith("5 candidate work table(s), 1.0 MB in total (3 flagged as risky):")
    assert "work._dmAllChars (SAS DM, 1000 rows, 1.0 MB; used 5 h ago)" in text


def test_scan_older_than_adds_old_tables(fake: FakeDb) -> None:
    data = hk.scan(patterns=[{"pattern": "_flw*"}], older_than_days=100, recent_days=1)
    c = {x["name"]: x for x in data["candidates"]}
    assert set(c) == {"_flw000d7eb2ea03ef511f1_0_0_1", "orders"}  # customers was altered 3 days ago
    assert c["orders"]["kind"] == "older than 100 days" and c["orders"]["pattern"] is None


def test_scan_with_nothing_found(fake: FakeDb) -> None:
    data = hk.scan(patterns=[{"pattern": "zz*"}])
    assert data["candidates"] == [] and data["history"] is None
    assert hk.scan_summary(data).startswith("No leftover work tables found (7 tables scanned; patterns: zz*)")


# --------------------------------------------------------------------------- drop


def test_drop_dry_run_runs_nothing_and_blocks_dependent_views(fake: FakeDb) -> None:
    out = hk.drop([{"database": "work", "name": "_dmAllChars"}, ("work", "_dmCorrInTbl"), ("work", "missing")])
    assert out["dry_run"] and fake.ran == [] and out["log"] is None
    assert out["statements"] == ["DROP TABLE IF EXISTS `work`.`_dmAllChars`"]
    status = {r["name"]: r["status"] for r in out["results"]}
    assert status == {"_dmAllChars": "dry-run", "_dmCorrInTbl": "blocked", "missing": "skipped"}
    assert out["blocked"] == 2 and not Path(hk._log_file()).exists()
    assert "would run" in hk.drop_summary(out)


def test_drop_included_views_first_one_statement_each_and_logged(fake: FakeDb) -> None:
    fake.fail.add("DROP TABLE IF EXISTS `work`.`_dmAllChars`")
    out = hk.drop([("work", "_dmCorrInTbl"), ("work", "_dmAllChars")], views=[("work", "v_corr")], dry_run=False)
    assert fake.ran == ["DROP VIEW IF EXISTS `work`.`v_corr`", "DROP TABLE IF EXISTS `work`.`_dmCorrInTbl`"]
    assert out["dropped"] == 2 and out["errors"] == 1
    log = [json.loads(line) for line in Path(hk._log_file()).read_text(encoding="utf-8").splitlines()]
    assert [(e["type"], e["name"], e["status"]) for e in log] == [
        ("view", "v_corr", "dropped"), ("table", "_dmCorrInTbl", "dropped"), ("table", "_dmAllChars", "error")]
    assert log[0]["user"] == "admin@%" and log[2]["error"] == "permission denied"
    assert [e["name"] for e in out["log"]] == ["_dmAllChars", "_dmCorrInTbl", "v_corr"]  # newest first
    assert "Dropped 2 object(s)" in hk.drop_summary(out) and "_dmAllChars: error" in hk.drop_summary(out)


def test_drop_refuses_bad_requests(fake: FakeDb) -> None:
    with pytest.raises(ValueError, match="No tables"):
        hk.drop([])
    with pytest.raises(ValueError, match="system database"):
        hk.drop([("information_schema", "TABLES")])
    with pytest.raises(ValueError, match="Not a table reference"):
        hk.drop(["work._dmAllChars"])
    fake.tables.append(_t("work", "_dmView", 30, typ="VIEW"))
    out = hk.drop([("work", "_dmView")], dry_run=False)
    assert fake.ran == [] and out["results"][0]["error"] == "is a view, not a table"
