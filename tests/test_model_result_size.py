"""The model-visible app results stay under Claude's 50,000-character limit on a busy cluster (the views then load the
rest themselves)."""
from __future__ import annotations

import json

from singlestore_mcp.apps import cluster_monitor, cluster_ops, query_history


def test_cluster_monitor_opening_result_keeps_the_recent_list_short() -> None:
    recent = [{"sql": "SELECT " + "x, " * 400 + str(i), "node": "agg", "runs": 1} for i in range(110)]
    small = {"nodes": [], "recent": recent[:3]}
    assert cluster_monitor._model_slice(small) is small
    d = cluster_monitor._model_slice({"nodes": [], "recent": recent})
    assert d["recent_partial"] and 0 < len(d["recent"]) < 110
    assert len(json.dumps(d["recent"])) <= cluster_monitor._MODEL_RECENT_CHARS
    huge = cluster_monitor._model_slice({"recent": [{"sql": "S" * 60_000}]})
    assert len(huge["recent"][0]["sql"]) == cluster_monitor._MODEL_SQL_CHARS


def test_cluster_monitor_opening_result_keeps_the_running_list_short() -> None:
    running = [{"id": i, "sql": "SELECT " + "y, " * 400 + str(i), "user": "u"} for i in range(60)]
    d = cluster_monitor._model_slice({"nodes": [], "queries": running, "recent": []})
    assert d["queries_partial"] and 0 < len(d["queries"]) < 60 and "recent_partial" not in d
    assert len(json.dumps(d["queries"])) <= cluster_monitor._MODEL_QUERIES_CHARS


def test_health_result_keeps_the_newest_events_that_fit() -> None:
    events = [{"type": "BLOBCACHE_LOW_DISK", "details": "d" * 200, "ago_s": i} for i in range(300)]
    d = cluster_ops._events_slice({"issues": [], "events": events})
    assert d["events_total"] == 300 and 0 < len(d["events"]) < 300
    assert d["events"][0]["ago_s"] == 0  # the newest first, as MV_EVENTS was read
    assert len(json.dumps(d["events"])) <= cluster_ops._EVENTS_CHARS
    few = {"events": events[:3]}
    assert cluster_ops._events_slice(few) is few


def test_advisor_slice_drops_tables_past_the_budget() -> None:
    tables = [{"table": f"t{i}", "examples": ["q"], "recommendations": [{"why": "w" * 12_000}]} for i in range(10)]
    d = query_history._advisor_slice({"tables": tables})
    assert d["partial"] and 1 <= len(d["tables"]) < 10
    assert len(json.dumps(d["tables"])) <= query_history._ADVISOR_CHARS
    assert all(t["examples"] == [] for t in d["tables"])
    few = {"tables": [{"table": "t", "examples": [], "recommendations": []}]}
    assert query_history._advisor_slice(few) is few
