"""The model-visible app results stay under Claude's 50,000-character limit on a busy cluster (the views then load the
rest themselves)."""
from __future__ import annotations

import json

from singlestore_mcp.apps import cluster_monitor, query_history


def test_cluster_monitor_opening_result_keeps_the_recent_list_short() -> None:
    recent = [{"sql": "SELECT " + "x, " * 400 + str(i), "node": "agg", "runs": 1} for i in range(110)]
    small = {"nodes": [], "recent": recent[:3]}
    assert cluster_monitor._model_slice(small) is small
    d = cluster_monitor._model_slice({"nodes": [], "recent": recent})
    assert d["recent_partial"] and 0 < len(d["recent"]) < 110
    assert len(json.dumps(d["recent"])) <= cluster_monitor._MODEL_RECENT_CHARS
    huge = cluster_monitor._model_slice({"recent": [{"sql": "S" * 60_000}]})
    assert len(huge["recent"][0]["sql"]) == cluster_monitor._MODEL_SQL_CHARS


def test_advisor_slice_drops_tables_past_the_budget() -> None:
    tables = [{"table": f"t{i}", "examples": ["q"], "recommendations": [{"why": "w" * 12_000}]} for i in range(10)]
    d = query_history._advisor_slice({"tables": tables})
    assert d["partial"] and 1 <= len(d["tables"]) < 10
    assert len(json.dumps(d["tables"])) <= query_history._ADVISOR_CHARS
    assert all(t["examples"] == [] for t in d["tables"])
    few = {"tables": [{"table": "t", "examples": [], "recommendations": []}]}
    assert query_history._advisor_slice(few) is few
