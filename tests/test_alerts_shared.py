"""Alerts offline: processes sharing one alerts file check the cluster once per interval, not once each."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from singlestore_mcp import alerts, history_store


@pytest.fixture(autouse=True)
def _home(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(alerts, "_state", {})
    monkeypatch.setattr(alerts, "_mtime", None)
    monkeypatch.setattr(history_store, "source_id", lambda: "zeus:3306")


def _stamp(seconds_ago: float) -> None:
    with alerts._lock:
        alerts._load()
        alerts._state.setdefault("checked_at", {})["zeus:3306"] = time.time() - seconds_ago
        alerts._save()
    alerts._mtime = None  # as another process: it reads the file again


def test_a_check_by_another_process_this_interval_is_enough() -> None:
    assert not alerts._checked_lately(60)  # never checked
    _stamp(10)
    assert alerts._checked_lately(60)
    assert alerts._status["last_check"] is not None
    _stamp(55)  # most of an interval ago: this process' turn
    assert not alerts._checked_lately(60)


def test_the_stamp_survives_a_reload_of_the_file() -> None:
    _stamp(5)
    alerts._state = {}
    alerts._mtime = None
    with alerts._lock:
        alerts._load()
        assert "zeus:3306" in alerts._state["checked_at"]


# ------------------------------------------------------------------ ★ saved statement slower than its baseline

class Plans:
    """MV_PLANCACHE: one aggregator plan of a saved statement, its counters as the test sets them; text by id."""

    def __init__(self) -> None:
        self.runs, self.ms = 100, 1000.0  # 10 ms per run so far
        self.text_reads = 0

    def q(self, sql: str, params: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
        assert "MV_PLANCACHE" in sql
        if "PLAN_ID IN" in sql:
            self.text_reads += 1
            return [{"NODE_ID": 1, "PLAN_ID": 10, "DATABASE_NAME": "SASDP", "QUERY_TEXT": "SELECT a FROM t WHERE id = @"}]
        return [{"NODE_ID": 1, "PLAN_ID": 10, "RUNS": self.runs, "ROLLBACKS": 0, "EXECUTION_TIME": self.ms},
                {"NODE_ID": 1, "PLAN_ID": 11, "RUNS": 1, "ROLLBACKS": 0, "EXECUTION_TIME": 1.0}]


def test_a_saved_statement_that_runs_three_times_slower_raises_an_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    from singlestore_mcp import saved_sql

    plans = Plans()
    monkeypatch.setattr(alerts, "_q", plans.q)
    monkeypatch.setattr(alerts, "_watch", alerts._PlanWatch())
    item = saved_sql.add("SELECT a FROM t WHERE id = 5", "SASDP", "Query History")
    rule = {"enabled": True, "factor": 3, "min_runs": 5}
    step = lambda: alerts._watch.step({item["stmt"]}, "zeus:3306", 300)  # noqa: E731
    assert alerts._saved_findings([item], step(), rule) == []  # the first read: nothing to compare with
    plans.runs, plans.ms = 106, 1000.0 + 6 * 50  # 6 runs at 50 ms
    (f,) = alerts._saved_findings([item], step(), rule)
    assert f["kind"] == "saved_slower" and f["continuing"] and f["ratio"] == 5.0 and f["baseline_ms"] == 10.0
    assert "plan cache average before (100 runs)" in f["detail"] and f["key"] == f"saved_slower:{item['stmt']}"
    # Saved with its average (from a test): that is the baseline.
    item = saved_sql.add("SELECT a FROM t WHERE id = 5", "SASDP", stats={"avg_ms": 40.0})
    assert alerts._saved_findings([item], step(), rule) == []  # 50 ms is 1.25 x 40 ms
    assert alerts._saved_findings([item], step(), {**rule, "factor": 1.2})[0]["detail"].count("when saved") == 1
    # Too few recent runs: no average yet.
    assert alerts._saved_findings([item], step(), {**rule, "factor": 1.2, "min_runs": 50}) == []
    assert plans.text_reads == 1  # the plan's text is read once


def test_the_slowdown_rule_is_editable() -> None:
    st = alerts.update_rules({"saved_slower": {"factor": 2.5, "min_runs": 3, "enabled": False}})
    assert st["rules"]["saved_slower"] | {} == {**alerts.DEFAULT_RULES["saved_slower"], "factor": 2.5, "min_runs": 3, "enabled": False}
    st = alerts.update_rules({"saved_slower": {"factor": 0.5}})
    assert st["rules"]["saved_slower"]["factor"] == 1.1


# ------------------------------------------------------------------ server version: the collector checks for every user

class Cluster:
    """What the collector's check reads: two long-running queries (alice 90 s, bob 200 s), a pipeline in the Error
    state, one node at 90% of max_memory."""

    def q(self, sql: str, params: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
        if "MV_PROCESSLIST" in sql:
            return [{"NODE_ID": 1, "ID": 5, "USER": "alice", "DB": "SASDP", "TIME": 90, "STATE": "", "INFO": "SELECT 1 FROM a"},
                    {"NODE_ID": 1, "ID": 6, "USER": "bob", "DB": "SASDP", "TIME": 200, "STATE": "", "INFO": "SELECT 2 FROM b"}]
        if "NOW(6)" in sql:
            return [{"t": "2026-12-05 10:00:00"}]
        if "MAX(BATCH_ID)" in sql:
            return [{"b": 7, "e": 0}]
        if "information_schema.PIPELINES WHERE" in sql:
            return [{"DATABASE_NAME": "d", "PIPELINE_NAME": "p", "STATE": "Error"}]
        if "MV_NODES" in sql:
            return [{"ID": 1, "IP_ADDR": "agg1", "PORT": 3306, "TYPE": "MA", "STATE": "online", "MAX_MEMORY_MB": 1000}]
        if "MV_SYSINFO_MEM" in sql:
            return [{"NODE_ID": 1, "MEMSQL_B": 900 * 1024 * 1024}]
        if "MV_SYSINFO_DISK" in sql:
            return []
        raise AssertionError(sql)


def _user(users, name: str, rules: dict[str, Any] | None = None):
    state = users / name / "state"
    state.mkdir(parents=True)
    if rules:
        (state / "alerts.json").write_text(json.dumps({"rules": rules}), encoding="utf-8")
    return state


def test_the_collector_checks_once_for_every_user_with_their_own_rules_and_view(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(alerts, "_q", Cluster().q)
    monkeypatch.setattr(alerts, "db", SimpleNamespace(parallel=lambda *fns: [f() for f in fns]))
    monkeypatch.setattr(alerts, "check_trends", lambda *a: [])
    users = tmp_path / "users"
    admin = _user(users, "admin")
    bob = _user(users, "bob", {"long_running": {"seconds": 120}, "memory": {"percent": 95}})
    _user(users, "nobody")  # never said hello: not checked
    r = alerts.check_users(users, {"admin": {"m": True}, "bob": {"m": False, "s2_user": "bob"}, "gone": {"m": True}})
    assert r["users"] == 2 and r["errors"] == []

    def kinds(folder):
        data = json.loads((folder / "alerts.json").read_text(encoding="utf-8"))
        assert "zeus:3306" in data["checked_at"] and data["watermarks"]["zeus:3306"]["trace_time"]
        return sorted((a["kind"], a.get("detail", "")[:5]) for a in data["alerts"])

    # The monitor group sees everyone's queries and the pipelines; its own thresholds (60 s, 85%).
    assert kinds(admin) == [("long_running", "alice"), ("long_running", "bob@S"), ("memory", "Singl"), ("pipeline_state", "The p")]
    # Bob: only his SingleStore user's query, at his threshold; no pipelines; memory under his 95%.
    assert kinds(bob) == [("long_running", "bob@S")]
    assert not (users / "nobody" / "state" / "alerts.json").exists()
    # Bob's rules stay his (the collector doesn't write the merged ones into his file).
    assert json.loads((bob / "alerts.json").read_text(encoding="utf-8"))["rules"]["long_running"]["seconds"] == 120


def test_studios_leave_the_checks_to_the_collector_only_in_the_server_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from singlestore_mcp import remote, server_mode

    monkeypatch.setattr(remote, "active", lambda: True)
    monkeypatch.delenv("SINGLESTORE_MCP_SERVER_MODE", raising=False)
    assert not alerts.collector_checks()  # the desktop: checks as before, also with a (stale) collector setting
    monkeypatch.setattr(server_mode, "enabled", lambda: True)
    assert alerts.collector_checks()
    assert alerts.state(include_alerts=False)["status"]["by_collector"]
    monkeypatch.setattr(remote, "active", lambda: False)  # another cluster than the collector's: the Studio checks
    assert not alerts.collector_checks()


def test_the_collector_remembers_the_users_and_checks_now_on_request(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import threading

    from singlestore_mcp import collector

    col = collector.Collector.__new__(collector.Collector)
    col.status, col.alert_interval, col.alert_checks = {}, 60, 0
    col.alert_lock, col.alert_wake, col.alert_done = threading.Lock(), threading.Event(), threading.Condition()
    col.alert_users = col._read_alert_users()
    assert col.note_user({"u": "bob", "m": False}, "bob_s2") == "bob"
    assert collector.Collector._read_alert_users(col) == {"bob": {"u": "bob", "m": False, "a": False, "s2_user": "bob_s2",
                                                                  "seen": col.alert_users["bob"]["seen"]}}

    def loop_once() -> None:  # the collector's alert loop: wakes, checks, tells the waiters
        assert col.alert_wake.wait(5)
        col.status["alerts_last_check"] = 123.0
        with col.alert_done:
            col.alert_checks += 1
            col.alert_done.notify_all()

    t = threading.Thread(target=loop_once)
    t.start()
    r = col.alerts_call("alerts_check_now", {"u": "ann", "m": True}, None)
    t.join(5)
    assert r["last_check"] == 123.0 and set(col.alert_users) == {"bob", "ann"}
    assert col.alert_users["ann"]["s2_user"] is None and col.alert_users["ann"]["m"]
