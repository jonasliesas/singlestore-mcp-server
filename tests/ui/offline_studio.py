"""A Studio app server for UI tests without a cluster: the real server and app pages, with the Query History's and
the Cluster Monitor's data and the test capture's cluster reads replaced by fixed data.

    python offline_studio.py   -> prints the base URL (http://127.0.0.1:<port>/<token>/), serves until killed

Only for pages whose data comes from those functions (Query History, Cluster Monitor's Queries tab; with
OFFLINE_SECURITY=1 also the Security view's Users tab and change previews; with OFFLINE_EDITOR=1 the SQL Editor's
Explain)."""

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
        **({"events": [*_events_one(sql), *_compare_events()]} if os.environ.get("OFFLINE_COMPARE") else {}),
    }


def _events_one(sql: str) -> list[dict[str, Any]]:
    from singlestore_mcp import history_store

    return [{"key": "1:1:1", "node_id": 1, "finished": NOW, "started": NOW, "ms": 2500, "user": "sas", "database": "SASDP",
             "category": "DML", "ok": True, "rows": 1, "error_code": None, "plan_id": None, "pool": "default_pool",
             "sql": sql, "sql_truncated": False, "shape": history_store.shape_of(sql), "origin": None, "own": False,
             "stmt": history_store.statement_key(sql, "SASDP"), "tables": ["SASDP.customers"]}]


# OFFLINE_COMPARE=1: two more runs of another statement (a group, for Compare N) and single runs of two more
# statements, their full SQL by event key, a fake EXPLAIN JSON, stored runs of the statements in the local history (the
# figures of the comparison) and a fake in-app Claude (answers after ~1.5 s; a question with "slowly" runs until Stop).
COMPARE_SQL = {"1:1:1": "SELECT name FROM customers WHERE id = 42",
               "1:1:2": "SELECT name, city FROM customers WHERE id = 7 ORDER BY name",
               "1:1:3": "SELECT name, city FROM customers WHERE id = 8 ORDER BY name",
               "1:1:4": "SELECT c.name FROM customers c JOIN cities t ON t.id = c.city_id WHERE c.id = 9",
               "1:1:5": "SELECT COUNT(*) FROM orders WHERE region = 'north'"}


def _compare_events() -> list[dict[str, Any]]:
    from singlestore_mcp import history_store

    out = []
    for key, ms in (("1:1:2", 1200), ("1:1:3", 1300), ("1:1:4", 5000), ("1:1:5", 1100)):
        sql = COMPARE_SQL[key]
        out.append({"key": key, "node_id": 1, "finished": NOW, "started": NOW, "ms": ms, "user": "etl", "database": "SASDP",
                    "category": "DML", "ok": True, "rows": 3, "error_code": None, "plan_id": None, "pool": "default_pool",
                    "sql": sql, "sql_truncated": False, "shape": history_store.shape_of(sql), "origin": None, "own": False,
                    "stmt": history_store.statement_key(sql, "SASDP"), "tables": ["SASDP.customers"]})
    return out


def _offline_compare() -> None:
    from singlestore_mcp import history_store
    from singlestore_mcp.apps import query_history

    def event(key: str) -> dict[str, Any]:
        if key not in COMPARE_SQL:
            raise LookupError("offline: no such run")
        return {"key": key, "node_id": 1, "finished": NOW, "query_text": COMPARE_SQL[key], "context_database": "SASDP",
                "duration_ms": 1000, "user_name": "sas", "success": True}

    def explain(statement: str, database: str | None) -> dict[str, Any]:
        mid = {"op": "Sort", "order": ["name"]} if "ORDER BY" in statement else {"op": "Project"}
        join = [{"op": "Broadcast", "inputs": [{"op": "ColumnStoreScan", "table": "cities", "db": "SASDP", "est_table_rows": "50"}]}] if "JOIN" in statement else []
        ops = [{"op": "Gather", "est_rows": "10", "inputs": [{**mid, "inputs": [
            {"op": "ColumnStoreFilter", "inputs": [{"op": "ColumnStoreScan", "table": "customers", "db": "SASDP", "est_table_rows": "1000"}]},
            *join]}]}]
        return {"kind": "explain", "operators": ops, "missing_histograms": [], "warnings": [], "total_ms": None, "raw": "{}"}

    query_history._event = event
    query_history._explain_json = explain
    history_store.source_id = lambda: "offline:3306"
    history_store.safe_sync = lambda **k: {}
    conn = history_store.connect()
    for key, ms in (("1:1:1", 2500), ("1:1:2", 1200), ("1:1:3", 1300), ("1:1:4", 5000), ("1:1:5", 1100)):
        sql = COMPARE_SQL[key]
        conn.execute("INSERT OR REPLACE INTO runs (source, event_key, finished, ms, user, database, ok, rows, shape, sample, stmt)"
                     " VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?, ?, ?)", ("offline:3306", key, NOW, ms, "sas", "SASDP",
                                                                 history_store.shape_of(sql), sql, history_store.statement_key(sql, "SASDP")))
    conn.commit()
    conn.close()
    _fake_assistant()


def _fake_assistant() -> None:
    """The in-app Claude without Claude: the real ask / job / cancel / answer path with ``_run`` faked."""
    from singlestore_mcp import assistant

    assistant.find_claude = lambda: "fake-claude"
    assistant.status = lambda: {"available": True, "claude": "fake-claude", "profiles": [], "default_profile": None,
                                "account": None, "account_label": "Fake"}
    assistant.warm = lambda *a, **k: False  # no process to start

    def run(claude: str, editor_id: str, prompt: str, deliver: Any) -> None:
        job = assistant._jobs[editor_id]
        job.activity = "Reading the plans"
        slow = "slowly" in prompt.split("\n", 1)[0]
        deadline = time.time() + (60 if slow else 1.5)
        while time.time() < deadline and not job.cancelled:
            time.sleep(0.1)
        with assistant._lock:
            assistant._jobs.pop(editor_id, None)
        if job.cancelled:
            deliver(editor_id, "Stopped.", "note")
            return
        deliver(editor_id, f"Fake analysis of {prompt.count(chr(10) + '## ')} statements; plans differ: "
                           f"{'yes' if 'Plans differ' in prompt else 'no'}.\n```sql\nSELECT 1\n```", "claude")
    assistant._run = run


# OFFLINE_EDITOR=1: the SQL Editor on a database SASDP with two tables, and its Explain on fakes: EXPLAIN text / JSON
# (a join with a broadcast), SHOW CREATE TABLE, a PROFILE run (~0.5 s) and the in-app Claude (as OFFLINE_COMPARE's).
EDITOR_TREE = [{"op": "Gather", "est_rows": "10", "inputs": [{"op": "HashJoin", "condition": ["o.customer_id = c.id"], "inputs": [
    {"op": "ColumnStoreFilter", "condition": ["o.day > '2026-01-01'"], "inputs": [
        {"op": "ColumnStoreScan", "table": "orders", "db": "SASDP", "est_table_rows": "5000000", "index": "KEY __UNORDERED ()"}]},
    {"op": "Broadcast", "flags": [["warn", "Broadcast: these rows are copied to every leaf"]], "inputs": [
        {"op": "ColumnStoreScan", "table": "customers", "db": "SASDP", "est_table_rows": "2000"}]}]}]}]
EDITOR_SEEN: list[str] = []


def _offline_editor() -> None:
    import json

    from singlestore_mcp import query_advisor
    from singlestore_mcp.apps import query_history, sql_editor

    cols = lambda *names: [{"name": n, "type": "bigint", "key": None} for n in names]  # noqa: E731
    sql_editor._databases = lambda: ["SASDP"]
    sql_editor._schema_data = lambda database: {
        "database": database, "routines": [],
        "tables": [{"name": "customers", "view": False, "columns": cols("id", "name")},
                   {"name": "orders", "view": False, "columns": cols("id", "customer_id", "day")}]}

    def query(sql: str, params: tuple[Any, ...] = (), database: str | None = None) -> list[dict[str, Any]]:
        EDITOR_SEEN.append(sql)
        if " EXPLAIN " in f" {sql} ":
            return [{"EXPLAIN": line} for line in ("Gather partitions:all est_rows:10", "HashJoin", "Broadcast",
                                                    "ColumnStoreScan SASDP.customers")]
        if "SHOW CREATE TABLE" in sql:
            name = sql.rsplit(" ", 1)[1].strip("`")
            return [{"Create Table": f"CREATE TABLE `{name}` (`id` bigint, SHARD KEY (`id`), SORT KEY ())"}]
        raise RuntimeError(f"offline: {sql[:80]}")

    def explain(statement: str, database: str | None) -> dict[str, Any]:
        doc = {"explain": EDITOR_TREE}
        return {"kind": "explain", "operators": json.loads(json.dumps(EDITOR_TREE)), "missing_histograms": [],
                "warnings": [], "total_ms": None, "raw": json.dumps(doc, indent=1)}

    def profile(target: str, database: str | None, timeout_s: float, on_start: Any = None) -> dict[str, Any]:
        time.sleep(0.5)
        ops = [{"op": "Gather", "m": {"actual_total_time": 40, "actual_row_count": 10}, "inputs": [
            {"op": "ColumnStoreScan", "table": "orders", "m": {"actual_total_time": 35, "actual_row_count": 5000}}]}]
        return {"kind": "profile", "operators": ops, "missing_histograms": [], "warnings": [], "total_ms": 42,
                "raw": json.dumps({"profile": ops}), "wall_ms": 50}

    query_history._query = query
    query_history._explain_json = explain
    query_history._profile_run = profile
    query_advisor.column_counts = lambda tables: {}
    _fake_assistant()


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


# OFFLINE_SECURITY=1: the Security view's Users tab, user detail and change previews from a fixed cluster state
# (connected as admin; bob has database / table grants, a group, a pool, REQUIRE SSL; JWT is set up). Applying a change
# fails: these tests only preview.
def _sec_ctx() -> dict[str, Any]:
    from singlestore_mcp.security import grantee

    me, bob = grantee("admin", "%"), grantee("bob", "%")
    return {
        "me": {"user": "admin", "host": "%"},
        "users": {me: {"user": "admin", "host": "%", "connections": 1, "default_pool": None, "type": "NATIVE", "status": "OPEN"},
                  bob: {"user": "bob", "host": "%", "connections": 0, "default_pool": "etl", "type": "NATIVE", "status": "OPEN",
                        "failed_login_attempts": 0, "password_lock_time": 0}},
        "users_readable": True, "ssl": {bob}, "my_tls": True, "sync_permissions": "ON",
        "global": {me: {"SUPER", "CREATE USER", "SELECT"}, bob: {"USAGE"}}, "grantable": {me: True},
        "schema": {bob: {"SASDP": {"SELECT", "INSERT", "GRANT OPTION"}}}, "table": {bob: {("SASDP", "CARS"): {"UPDATE"}}},
        "user_groups": {bob: {"analysts"}}, "group_roles": {"analysts": {"reader"}}, "roles": {"reader"},
        "groups": {"analysts"}, "role_privs": {"reader": {("SASDP", None): {"SELECT"}}},
        "pools": {"default_pool": {}, "system_auto": {}, "system_optimizer_pool": {}, "etl": {}},
        "pool_grants": [(bob, "etl")], "databases": {"SASDP"},
        "my_grants": ["GRANT SUPER, CREATE USER, SELECT ON *.* TO 'admin'@'%' WITH GRANT OPTION"], "my_roles": set(),
        "cpu_mode": "SOFT", "transfer_mode": None,
        "auth_vars": {"jwks_endpoint": "https://login.example/keys", "jwks_username_field": "upn", "jwks_require_audience": "",
                      "jwt_auth_config_file": None, "gssapi_keytab_path": None, "gssapi_principal_name": None},
    }


def _sec_users(unused_days: int = 90) -> dict[str, Any]:
    base = {"connections": 0, "is_local": False, "created": NOW, "password_updated": NOW, "password_age_days": 1,
            "password_expires_in_s": None, "failed_login_attempts": 0, "password_lock_time": 0, "account_status": "OPEN",
            "comment": None, "roles": [], "require_ssl": False, "global_privileges": [], "role_global_privileges": [],
            "schema_grants": 0, "table_grants": 0, "last_seen": None, "history_queries": 0, "unused": None, "flags": [],
            "all_checked": True}
    return {"generated_at": NOW, "mode": "cluster", "me": {"user": "admin", "host": "%"}, "unused_days": unused_days,
            "password_expiration_seconds": None, "errors": {},
            "history": {"oldest": None, "covers_days": None, "stored": 0, "source": "offline", "error": None, "note": ""},
            "users": [{**base, "user": "admin", "host": "%", "type": "NATIVE", "default_pool": None, "groups": [],
                       "global_privileges": ["CREATE USER", "SELECT", "SUPER"], "flags": ["super", "grant_option", "any_host"]},
                      {**base, "user": "bob", "host": "%", "type": "NATIVE", "default_pool": "etl", "groups": ["analysts"],
                       "roles": ["reader"], "require_ssl": True, "schema_grants": 3, "table_grants": 1, "flags": ["any_host"]},
                      {**base, "user": "Jonas.Lie-Nielsen@sas.com", "host": "%", "type": "JWT", "default_pool": None,
                       "groups": [], "require_ssl": True, "flags": ["any_host", "require_ssl"]}]}


def _sec_detail(user: str, host: str | None = None) -> dict[str, Any]:
    host = host or "%"
    bob = user == "bob"
    return {"user": user, "host": host, "grantee": f"'{user}'@'{host}'", "type": "JWT" if "@" in user else "NATIVE",
            "default_pool": "etl" if bob else None, "account_status": "OPEN", "require_ssl": bob, "failed_login_attempts": 0,
            "password_lock_time": 0, "connections": 0, "groups": ["analysts"] if bob else [],
            "chain": [("analysts", "reader")] if bob else [],
            "effective": [{"privilege": "SELECT", "object": "SASDP.*", "scope": "database", "how": ["direct"], "grantable": True}] if bob else [],
            "resource_pools": [{"pool": "etl", "privilege": "USAGE"}] if bob else [],
            "show_grants": [f"GRANT USAGE ON *.* TO '{user}'@'{host}'"], "errors": {}}


def _no_change(*a: Any, **k: Any) -> Any:
    raise RuntimeError("offline: no changes")


def _offline_security() -> None:
    from singlestore_mcp import security as sec
    from singlestore_mcp import security_admin as adm

    adm.load_context = _sec_ctx
    adm._connection_label = lambda: "Offline (offline:3306)"
    adm.db.execute = _no_change  # type: ignore[method-assign]
    sec.collect_users = _sec_users
    sec.user_privileges = _sec_detail


# OFFLINE_ASK=1: the Schema Explorer on SASDP.customers and the Pipeline Monitor with one failing pipeline, from fixed
# data (for Ask Claude without a host chat: the question goes to the Chat view).
def _offline_ask() -> None:
    from singlestore_mcp.apps import pipeline_monitor, schema_explorer

    table = {"name": "customers", "type": "BASE TABLE", "storage": "COLUMNSTORE", "reference": False, "rows": 1000,
             "memory_bytes": 0, "disk_bytes": 4096, "size_bytes": 4096, "created": NOW, "updated": None, "altered": None,
             "comment": None, "owner": "sas"}
    schema_explorer.list_databases = lambda: [{"name": "SASDP", "system": False, "tables": 1, "views": 0,
                                               "storage": {"kind": "local", "data_directory": "/data"}}]
    schema_explorer.list_tables = lambda database: {"database": database, "tables": [table]}
    schema_explorer._require_database = lambda database: None
    ddl = "CREATE TABLE `customers` (\n  `id` bigint NOT NULL,\n  `name` text,\n  SHARD KEY `__SHARDKEY` (`id`),\n  SORT KEY `__SORTKEY` ()\n)"
    schema_explorer.table_detail = lambda database, table_name: {
        "database": database, "table": table_name, "info": table, "ddl": ddl, "ddl_error": None,
        "keys": schema_explorer.parse_keys(ddl),
        "columns": [{"position": 1, "name": "id", "type": "bigint(20)", "data_type": "bigint", "nullable": False, "key": "PRI",
                     "default": None, "extra": None, "comment": None},
                    {"position": 2, "name": "name", "type": "text", "data_type": "text", "nullable": True, "key": None,
                     "default": None, "extra": None, "comment": None}]}
    pipeline_monitor.collect = lambda database=None: {"database": database, "generated_at": "2026-12-05T09:00:00+00:00", "pipelines": [{
        "database": "SASDP", "name": "orders_feed", "state": "Error", "source_type": "S3", "source": "bucket/orders/",
        "target_table": "orders", "created_unix": 1764900000, "altered_unix": None, "last_batch": None, "recent_batches": [],
        "progress": None, "error_count": 2,
        "last_error": {"unix": 1764925000, "type": "Error", "message": "Leaf Error: invalid value 'abc' for column amount"}}]}


def main() -> None:
    if os.environ.get("OFFLINE_ASK"):
        _offline_ask()
    if os.environ.get("OFFLINE_SECURITY"):
        _offline_security()
    if os.environ.get("OFFLINE_COMPARE"):
        _offline_compare()
    if os.environ.get("OFFLINE_EDITOR"):
        _offline_editor()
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
