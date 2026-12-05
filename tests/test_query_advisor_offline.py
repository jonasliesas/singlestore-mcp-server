"""The workload advisor's logic without a cluster: statement targets, SELECT * findings, plan parsing, rebuild
SQL and a whole advise() run over a fake query history, fake EXPLAIN plans and fake table metadata."""

from __future__ import annotations

from typing import Any

import pytest

from singlestore_mcp import query_advisor as qa

# --------------------------------------------------------------------------- pure helpers


def test_explain_target() -> None:
    assert qa.explain_target("/* tag */ -- note\nSELECT 1") == ("SELECT 1", None)
    assert qa.explain_target("delete from t where id = 1")[0] == "delete from t where id = 1"
    sql, why = qa.explain_target("CREATE ROWSTORE TABLE IF NOT EXISTS w.t AS SELECT a FROM s.x")
    assert sql == "SELECT a FROM s.x" and why is None
    sql, why = qa.explain_target("DROP TABLE t")
    assert sql is None and "EXPLAIN only applies" in why
    assert qa.explain_target("SELECT " + "1," * 100_001 + "1")[0] is None  # too long


def test_normalize_groups_runs_with_other_values() -> None:
    a = qa._normalize("SELECT *  FROM t WHERE id = 17 AND name = 'Bob' AND x IN (1, 2, 3)")
    b = qa._normalize("select * from t where id = 99 and name = 'O''Neil' and x in (4)")
    assert a == b == "select * from t where id = ? and name = ? and x in (?)"


def test_select_star_findings() -> None:
    star = qa.select_star("SELECT * FROM sales.orders WHERE region = 'EU'", None)
    assert star == {"tables": ["sales.orders"], "exempt": None}
    assert qa.select_star("SELECT o.* FROM orders o", "sales")["tables"] == ["sales.orders"]
    assert qa.select_star("SELECT * FROM orders WHERE 0=1", "sales")["exempt"].startswith("a metadata probe")
    assert qa.select_star("SELECT * FROM work._dmTmp1", None)["exempt"].startswith("SAS in-database")
    assert qa.select_star("SELECT * FROM (SELECT a, b FROM orders) q", "sales") is None  # derived table
    assert qa.select_star("SELECT a, b FROM orders", "sales") is None
    assert qa.star_finding(None, {}) == (False, None)
    assert qa.star_finding({"tables": ["d.t"], "exempt": None}, {"d.t": 2}) == (False, "the table has only 2 columns")
    assert qa.star_finding({"tables": ["d.t"], "exempt": None}, {"d.t": 30}) == (True, None)
    assert qa.star_finding({"tables": ["d.t"], "exempt": None}, {}) == (True, None)  # width unknown: flag it


# EXPLAIN output in SingleStore's text format (one line per operator).
ORDERS_PLAN = [
    "Project [o.id, c.name]",
    "Gather partitions:all",
    "Project [o.id, c.name]",
    "HashJoin [o.customer_id = c.id]",
    "|---Repartition [c.id] AS r0 shard_key:[id]",
    "|   ColumnStoreScan sales.customers AS c, SORT KEY __UNORDERED () table_type:sharded_columnstore est_table_rows:2,000,000",
    "ColumnStoreFilter [o.region = 'EU' AND o.created > '2024-01-01']",
    "ColumnStoreScan sales.orders AS o, SORT KEY __UNORDERED () table_type:sharded_columnstore est_table_rows:50,000,000",
    "ANALYZE TABLE sales.orders COLUMNS region ENABLE",
]
GROUP_PLAN = [
    "Project [t.k, cnt]",
    "HashGroupBy [COUNT(*) AS cnt] groups:[t.k]",
    "Broadcast [t.k] AS r1",
    "TableScan sales.small_dim AS t table_type:sharded_rowstore est_table_rows:500",
    "Filter [t.code IS NULL]",
]


def test_parse_plan() -> None:
    p = qa.parse_plan(ORDERS_PLAN, "sales")
    assert set(p["tables"]) == {"sales.customers", "sales.orders"}
    assert p["tables"]["sales.orders"] == {"op": "ColumnStoreScan", "rows": 50_000_000, "unsorted": True}
    assert ("sales.orders", "region", "equality") in p["filters"] and ("sales.orders", "created", "range") in p["filters"]
    assert set(p["joins"]) == {("sales.orders", "customer_id"), ("sales.customers", "id")}
    assert p["reshuffle"] and not p["broadcast"]
    assert p["analyze"] == [("sales.orders", ["region"])]
    g = qa.parse_plan(GROUP_PLAN, "sales")
    assert g["groups"] == [("sales.small_dim", "k")] and g["broadcast"]
    assert g["filters"] == []  # IS NULL can't skip segments
    # A bare table name gets the default database.
    assert set(qa.parse_plan(["ColumnStoreScan orders est_table_rows:10"], "db1")["tables"]) == {"db1.orders"}


ORDERS_DDL = (
    "CREATE TABLE `orders` (\n"
    "  `id` bigint NOT NULL,\n"
    "  `customer_id` bigint DEFAULT NULL,\n"
    "  `region` varchar(10) DEFAULT NULL,\n"
    "  `created` datetime DEFAULT NULL,\n"
    "  SORT KEY `__UNORDERED` (),\n"
    "  SHARD KEY `__SHARDKEY` (`id`)\n"
    ") AUTOSTATS_CARDINALITY_MODE=INCREMENTAL"
)


def test_rebuild_sql() -> None:
    sql = qa.rebuild_sql(ORDERS_DDL, "sales", "orders", "_sorted", sort=["region", "created"], current_shard=["id"])
    assert sql.splitlines()[2] == "CREATE TABLE `sales`.`orders_sorted` ("
    assert "  SORT KEY (`region`, `created`)" in sql and "  SHARD KEY (`id`)" in sql and "__UNORDERED" not in sql
    assert "INSERT INTO `sales`.`orders_sorted` SELECT * FROM `sales`.`orders`;" in sql
    assert "-- ALTER TABLE `sales`.`orders` RENAME TO `orders_old`;" in sql
    ref = qa.rebuild_sql(ORDERS_DDL, "sales", "orders", "_ref", reference=True, current_shard=["id"])
    assert "CREATE REFERENCE TABLE" in ref and "SHARD KEY" not in ref
    assert qa.rebuild_sql("not a ddl", "d", "t", "_x") is None


# --------------------------------------------------------------------------- advise() over a fake cluster

DDL = {
    "sales.orders": ORDERS_DDL,
    "sales.customers": "CREATE TABLE `customers` (\n  `id` bigint NOT NULL,\n  `name` text,\n"
                       "  SORT KEY `__UNORDERED` (),\n  SHARD KEY () \n) ",
    "sales.small_dim": "CREATE ROWSTORE TABLE `small_dim` (\n  `k` int,\n  `code` int,\n  SHARD KEY (`code`)\n) ",
}


class FakeDb:
    def __init__(self, history: list[dict[str, Any]]) -> None:
        self.history = history
        self.explained: list[str] = []

    def execute(self, sql: str, params: Any = None, database: str | None = None) -> tuple[list[str], list[dict[str, Any]]]:
        assert sql.startswith(qa.MARKER), sql  # every statement is tagged, so it never shows up as workload
        body = sql[len(qa.MARKER):].strip()
        if "MV_TRACE_EVENTS" in body:
            return [], self.history
        if body.startswith("EXPLAIN "):
            self.explained.append(body)
            if "small_dim" in body:
                return [], [{"EXPLAIN": line} for line in GROUP_PLAN]
            if "temp_gone" in body:
                return [], [{"EXPLAIN": "ColumnStoreScan sales.temp_gone est_table_rows:5"}]
            if "information_schema" in body:
                return [], [{"EXPLAIN": "TableScan information_schema.TABLES est_table_rows:1"}]
            if "bad_syntax" in body:
                raise RuntimeError("syntax error")
            return [], [{"EXPLAIN": line} for line in ORDERS_PLAN]
        if body.startswith("SHOW CREATE TABLE"):
            key = f"{database}.{body.split('`')[1]}"
            if key not in DDL:
                raise RuntimeError("Table doesn't exist")
            return [], [{"Table": key, "Create Table": DDL[key]}]
        if "TABLE_STATISTICS" in body:
            return [], [{"DATABASE_NAME": "sales", "TABLE_NAME": "orders", "n": 60_000_000},
                        {"DATABASE_NAME": "sales", "TABLE_NAME": "customers", "n": 2_000_000},
                        {"DATABASE_NAME": "sales", "TABLE_NAME": "small_dim", "n": 500}]
        if "OPTIMIZER_STATISTICS" in body:
            return [], [{"DATABASE_NAME": "sales", "TABLE_NAME": "customers", "COLUMN_NAME": "id", "card": 2_000_000},
                        {"DATABASE_NAME": "sales", "TABLE_NAME": "orders", "COLUMN_NAME": "customer_id", "card": 1_900_000}]
        if "information_schema.COLUMNS" in body:
            return [], [{"d": "sales", "t": "orders", "n": 4}, {"d": "sales", "t": "small_dim", "n": 2}]
        raise AssertionError(f"unexpected SQL: {body[:200]}")


def _ev(q: str | None, ms: int = 1000, ok: int = 1, rows: int = 10, db: str | None = "sales", code: str | None = None) -> dict:
    return {"q": q, "db": db, "ms": ms, "ok": ok, "row_count": rows, "error_code": code}


ORDERS_Q = ("SELECT o.id, c.name FROM orders o JOIN customers c ON o.customer_id = c.id "
            "WHERE o.region = '{r}' AND o.created > '2024-01-01'")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeDb:
    history = (
        [_ev(ORDERS_Q.format(r=r), ms=60_000) for r in ("EU", "US", "APAC")]  # one shape, three runs
        + [_ev("SELECT t.k, COUNT(*) FROM small_dim t WHERE t.code IS NULL GROUP BY t.k", ms=2000)]
        + [_ev("SELECT * FROM orders", ms=20_000, rows=2_000_000)]            # SELECT * on a wide table, big result
        + [_ev("SELECT * FROM small_dim", ms=15_000, rows=500)]               # SELECT * on a 2-column table
        + [_ev("SELECT 1 FROM temp_gone", ms=500)]                            # its table was dropped since
        + [_ev("SELECT * FROM information_schema.TABLES", ms=400, db=None)]   # system tables are not advised on
        + [_ev("SELECT bad_syntax FROM", ms=100)]                             # EXPLAIN fails
        + [_ev("SELECT x FROM nope", ok=0, code="1146", ms=5), _ev("SELECT y FROM nope", ok=0, code="1146", ms=5)]
        + [_ev(None), _ev("SHOW TABLES", ms=50)]                              # no text / not explainable
    )
    f = FakeDb(history)
    monkeypatch.setattr(qa, "db", f)
    monkeypatch.setattr(qa, "_cache", {})
    return f


def test_advise_recommends_keys_from_the_workload(fake: FakeDb) -> None:
    r = qa.advise()
    assert r["events"] == len(fake.history) and r["explain_failed"] == 1
    assert len(fake.explained) == r["query_shapes"] == r["analyzed"] + r["explain_failed"]
    assert sum("orders o JOIN" in s for s in fake.explained) == 1  # the three runs are one shape, explained once
    tables = {t["table"]: t for t in r["tables"]}
    assert set(tables) == {"sales.orders", "sales.customers", "sales.small_dim"}  # gone + system tables left out

    orders = tables["sales.orders"]
    assert orders["rows"] == 60_000_000 and orders["runs"] >= 3 and orders["priority"] == "high"
    recs = {x["kind"]: x for x in orders["recommendations"]}
    # Equality before range: region = ? AND created > ?.
    assert recs["sort"]["title"] == "SORT KEY (region, created)" and recs["sort"]["priority"] == "high"
    assert recs["sort"]["new_table"] == "orders_sorted" and "SORT KEY (`region`, `created`)" in recs["sort"]["sql"]
    assert recs["shard"]["title"] == "SHARD KEY (customer_id)" and "1,900,000 distinct values" in recs["shard"]["detail"]
    assert recs["stats"]["sql"] == "ANALYZE TABLE `sales`.`orders` COLUMNS `region` ENABLE;"
    order = {"high": 0, "medium": 1, "low": 2, "ok": 3}
    assert [order[t["priority"]] for t in r["tables"]] == sorted(order[t["priority"]] for t in r["tables"])  # urgent first

    dim = tables["sales.small_dim"]
    assert dim["storage"] == "rowstore"
    assert {x["kind"] for x in dim["recommendations"]} >= {"reference"}

    wl = r["workload"]
    assert [s["tables"] for s in wl["select_star"]] == [["sales.orders"]]  # the 2-column table isn't flagged
    assert wl["big_results"][0]["rows"] == 2_000_000
    assert wl["failures"] == [{"error_code": "1146", "count": 2, "ms": 10, "sample": "SELECT x FROM nope"}]
    text = qa.summary(r)
    assert "SORT KEY (region, created)" in text and "failures: 2× 1146" in text


def test_advise_is_cached_until_the_history_changes(fake: FakeDb) -> None:
    first = qa.advise()
    n = len(fake.explained)
    again = qa.advise()
    assert again["cached"] and len(fake.explained) == n
    assert again["tables"] == first["tables"]
    fake.history.append(_ev("SELECT id FROM orders WHERE region = 'NO'", ms=100))
    fresh = qa.advise()
    assert not fresh.get("cached") and len(fake.explained) > n
    qa.advise(refresh=True)
    assert len(fake.explained) > n + fresh["query_shapes"] - 1


def test_max_queries_skips_the_lightest_shapes(fake: FakeDb) -> None:
    r = qa.advise(max_queries=2)
    assert r["analyzed"] + r["explain_failed"] == 2 and r["skipped"] == r["query_shapes"] - 2
    assert any("orders o JOIN" in s for s in fake.explained)  # the heaviest shape is always analyzed


def test_sort_key_already_fits() -> None:
    p = {"queries": 1, "runs": 1, "ms": 1000, "est_rows": 5_000_000, "moves": {"queries": 0, "ms": 0, "broadcast_queries": 0},
         "filters": {"region": {"queries": 1, "runs": 1, "ms": 1000, "kinds": {"equality"}}}, "joins": {}, "groups": {},
         "analyze": set(), "examples": []}
    t = {"sort_key": ["region"], "shard_key": ["id"], "rows": 5_000_000, "indexes": [], "cardinality": {"region": 12}}
    out = qa._recommend("d.t", p, t)
    assert out["priority"] == "ok" and out["recommendations"][0]["title"] == "Sort key (region) fits the workload"
    assert qa._recommend("d.t", p, {"missing": True}) == {"gone": True}
