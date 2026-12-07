"""A Studio app server for UI tests without a cluster: the real server and app pages, with the Query History's and
the Cluster Monitor's data and the test capture's cluster reads replaced by fixed data.

    python offline_studio.py   -> prints the base URL (http://127.0.0.1:<port>/<token>/), serves until killed

Only for pages whose data comes from those functions (Query History, Cluster Monitor's Queries tab)."""

from __future__ import annotations

import os
import sys
import time
from typing import Any

NOW = "2026-12-05 10:00:00"


def history_data(min_ms: int = 1000, hours: float | None = None, limit: int = 5000, fresh: bool = False) -> dict[str, Any]:
    from singlestore_mcp import history_store, saved_sql

    time.sleep(float(os.environ.get("OFFLINE_HISTORY_DELAY_S", "0")))  # a slow read, for tests of changes meanwhile
    sql = "SELECT name FROM customers WHERE id = 42"
    return {
        "min_ms": min_ms, "hours": hours, "limit": limit, "limited": False,
        "events": [{"key": "1:1:1", "node_id": 1, "finished": NOW, "started": NOW, "ms": 2500, "user": "sas", "database": "SASDP",
                    "category": "DML", "ok": True, "rows": 1, "error_code": None, "plan_id": None, "pool": "default_pool",
                    "sql": sql, "sql_truncated": False, "shape": history_store.shape_of(sql), "origin": None, "own": False,
                    "stmt": history_store.statement_key(sql, "SASDP"), "tables": ["SASDP.customers"]}],
        "history": {"events": 1, "oldest": NOW, "newest": NOW},
        "kept": {"runs": 0, "oldest": None, "error": None}, "repository": None, "utc_offset_min": 0, "enabled_hint": None,
        "trace": {"nodes": [], "active": True, "duration_threshold_ms": 1000, "query_text": True, "trace_failed": True,
                  "same_everywhere": True},
        "plan_stats": {}, "plans": [], "plancache_error": None, "cache_age_s": {"plans": 0, "trace": 0},
        "saved": saved_sql.keys(),
    }


def monitor_data(include_internal: bool = False) -> dict[str, Any]:
    from singlestore_mcp import history_store, saved_sql

    running = "SELECT COUNT(*) FROM orders WHERE region = 'north'"
    recent = "SELECT * FROM SASDP.prices WHERE sku = ^"
    queries = [{"node_id": 1, "node": "agg1", "id": 77, "user": "sas", "client": "10.0.0.5:5000", "database": "SASDP",
                "command": "Query", "seconds": 2, "state": "executing", "sql": running, "transaction": None,
                "resource_pool": None, "queued_reason": None, "own": False,
                "stmt": history_store.statement_key(running, "SASDP")}]
    if os.environ.get("OFFLINE_MONITOR_KILL"):
        queries = [q for q in [*queries, *_kill_queries()] if (q["node_id"], q["id"]) not in KILLED]
    return {
        "generated_at": "2026-12-05T09:00:00+00:00", "sample_seconds": 5.0, "include_internal": include_internal,
        "nodes": [], "idle_connections": 3, "recent_seconds": 300,
        "queries": queries,
        "recent": [{"node_id": 1, "node": "agg1", "database": None, "sql": recent, "runs": 12, "rollbacks": 0, "avg_ms": 0.4,
                    "ago_s": 3, "own": False, "stmt": history_store.statement_key(recent, None, parameterized=True)}],
        "saved": saved_sql.keys(), "history": [], "history_seconds": 900,
    }


# OFFLINE_MONITOR_KILL=1: more running queries for the Queries tab's select / kill / copy / collapse tests (a long
# report, the Studio's own read), and the kill check answered from this list (a killed query leaves it).
LONG_SQL = ("SELECT region,\n" + "".join(f"       SUM(amount_{i}) AS total_{i},\n" for i in range(30))
            + "       COUNT(*) AS n\nFROM sales\nGROUP BY region -- END_OF_LONG_SQL")
OWN_SQL = "/* s2-cluster-monitor */ SELECT NODE_ID FROM information_schema.MV_NODES"
KILLED: set[tuple[int, int]] = set()


def _kill_queries() -> list[dict[str, Any]]:
    base = {"client": "10.0.0.6:5001", "command": "Query", "state": "executing", "transaction": None, "resource_pool": None,
            "queued_reason": None, "stmt": None}
    return [{**base, "node_id": 2, "node": "agg2", "id": 78, "user": "etl", "database": "SASDP", "seconds": 75, "sql": LONG_SQL,
             "own": False},
            {**base, "node_id": 1, "node": "agg1", "id": 79, "user": "sas", "database": None, "seconds": 0, "sql": OWN_SQL, "own": True}]


def _processlist(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    for q in monitor_data()["queries"]:
        if (q["node_id"], q["id"]) == (params[0], params[1]):
            return [{"USER": q["user"], "COMMAND": q["command"], "INFO": q["sql"]}]
    return []


def _kill(sql: str) -> None:
    _, _, conn_id, node_id = sql.split()  # KILL QUERY <id> <node_id>
    KILLED.add((int(node_id), int(conn_id)))


class FakeCluster:
    """What a test capture reads: the plan cache before and after (one fast statement ran 3 times), the process list,
    one traced run."""

    def __init__(self) -> None:
        self.reads = 0

    def q(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "MV_PLANCACHE" in sql and ("LAST_EXECUTED" in sql or "PLAN_ID IN" in sql):  # the text of plans that ran
            return [{"NODE_ID": 1, "PLAN_ID": 10, "DATABASE_NAME": "SASDP", "QUERY_TEXT": "SELECT a FROM fast WHERE id = @"}]
        if "MV_PLANCACHE" in sql:
            self.reads += 1
            runs = 2 + 3 * self.reads  # 3 more runs at every read (a capture's before / live / after)
            return [{"NODE_ID": 1, "PLAN_ID": 10, "DATABASE_NAME": "SASDP", "QUERY_TEXT": "SELECT a FROM fast WHERE id = @",
                     "RUNS": runs, "ROLLBACKS": 0, "EXECUTION_TIME": runs * 2.0, "ROWCOUNT": runs}]
        if "MV_PROCESSLIST" in sql:
            return [{"ID": 7, "USER": "sas", "DB": "SASDP", "INFO": "SELECT a FROM fast WHERE id = 99"}]
        if "MV_TRACE_EVENTS" in sql:
            return [{"TIME": NOW, "ms": 1500, "user": "sas", "db": "SASDP", "ok": 1, "error_code": None,
                     "sql": "SELECT slow FROM big WHERE k = 'abc'"}]
        if "NOW(6)" in sql:
            return [{"now": NOW}]
        if sql.startswith(("DROP EVENT TRACE", "CREATE EVENT TRACE")):
            return []
        raise RuntimeError(f"offline: {sql[:80]}")


def main() -> None:
    from singlestore_mcp import saved_sql, server_impl, trace_guard
    from singlestore_mcp.apps import cluster_monitor, query_history
    from singlestore_mcp.apps.browser_view import BrowserView

    query_history.collect = history_data
    cluster_monitor.collect = lambda include_internal=False: monitor_data(include_internal)
    cluster_monitor.history = lambda: []
    cluster_monitor._query = _processlist  # the kill check (the Queries tab's data comes from monitor_data)
    cluster_monitor._execute = _kill
    cluster = FakeCluster()
    saved_sql._q = cluster.q
    trace_guard._q = cluster.q
    trace_guard._config = lambda: (True, {"Query_text": "on", "Duration_threshold_ms": 1000})
    trace_guard._cluster = lambda: {"name": "Offline", "cluster": "offline:3306"}
    saved_sql.SAMPLE_EVERY_S = 0.2

    view = BrowserView(server_impl.mcp, port=0)
    url = view.url("query_history", {})
    print(url.split("?")[0], flush=True)
    while True:
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
