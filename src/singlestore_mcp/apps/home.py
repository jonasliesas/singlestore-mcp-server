"""Home view of the Workspace and the data of its command palette (Ctrl+K).

Home is the Workspace's start page: recent work (SQL tabs and files, notebooks, workloads, saved statements), the
cluster at a glance and shortcuts. Everything but the cluster line is local state (files under
``SINGLESTORE_MCP_HOME``); the cluster line is one round trip (two information_schema reads in parallel).

The palette's list (views, tabs, recent files, connections, tables) comes from ``workspace_palette``: the tables of
every user database in one read of information_schema.TABLES, kept for a minute.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from mcp.types import CallToolResult, ToolAnnotations

from .. import connections as conn_mod
from .. import saved_sql
from .. import sql_editor_state as editor_state
from .. import workload as wl
from ..db import db
from ._core import APP_ONLY, apps, jsonable_rows, register_app, tool_result
from .sql_editor import _relative, sql_dir

URI = "ui://singlestore/home.html"
READ_ONLY = ToolAnnotations(readOnlyHint=True)
_MARKER = "/* s2-home */"
_SYSTEM_DBS = ("information_schema", "memsql", "cluster", "sys", "mysql", "performance_schema")
_PALETTE_TTL_S = 60
_MAX_TABLES = 5000

register_app(URI, "home.html", name="Home", description="The Workspace's start page: recent work, cluster status and shortcuts")


def _notebooks(limit: int = 8) -> list[dict[str, Any]]:
    root = sql_dir()
    files = []
    if root.is_dir():
        for path in root.rglob("*.ipynb"):
            if path.is_file() and ".ipynb_checkpoints" not in path.parts:
                try:
                    files.append({"name": _relative(path.resolve()), "modified": round(path.stat().st_mtime)})
                except (OSError, ValueError):
                    continue
    files.sort(key=lambda f: f["modified"], reverse=True)
    return files[:limit]


def _cluster() -> dict[str, Any]:
    """Nodes by type and state, pipelines by state: one round trip (two reads in parallel)."""
    try:
        nodes, pipes = db.parallel(
            lambda: db.execute(f"{_MARKER} SELECT TYPE, STATE, COUNT(*) AS n FROM information_schema.MV_NODES GROUP BY 1, 2")[1],
            lambda: db.execute(f"{_MARKER} SELECT STATE, COUNT(*) AS n FROM information_schema.PIPELINES GROUP BY 1")[1],
        )
    except Exception as exc:  # noqa: BLE001 - Home still shows the local work
        return {"error": str(exc)[:300]}
    online = sum(int(r["n"]) for r in nodes if str(r["STATE"]).lower() == "online")
    return {"nodes": jsonable_rows(nodes), "nodes_total": sum(int(r["n"]) for r in nodes), "nodes_online": online,
            "pipelines": {str(r["STATE"]): int(r["n"]) for r in pipes}}


def _local() -> dict[str, Any]:
    tabs = editor_state.list_tabs()
    workloads = wl.list_workloads()
    try:
        saved = len(saved_sql.items())
    except Exception:  # noqa: BLE001 - another module's file; Home shows what it can
        saved = None
    return {
        "sql_tabs": tabs["tabs"], "sql_active": tabs["active"],
        "recent_files": editor_state.recent_files()[:10],
        "notebooks": _notebooks(),
        "workloads": [{"name": w["name"], "statements": len(w.get("statements") or []), "runs": w.get("runs", 0),
                       "last_run": (w.get("last_run") or {}).get("started")} for w in workloads],
        "workload_running": wl.running() is not None,
        "saved_statements": saved,
        "history_count": editor_state.history_count(),
    }


def home_data_dict(cluster: bool = True) -> dict[str, Any]:
    p = conn_mod.active()
    data = {**_local(), "connection": p.name if p else None}
    if cluster:
        data["cluster"] = _cluster()
    return data


def _summary(d: dict[str, Any]) -> str:
    c = d.get("cluster") or {}
    parts = [f"Home: {len(d['sql_tabs'])} SQL tab(s), {len(d['notebooks'])} recent notebook(s), {len(d['workloads'])} workload(s)"]
    if d.get("saved_statements") is not None:
        parts.append(f"{d['saved_statements']} saved statement(s)")
    if c.get("nodes_total"):
        parts.append(f"cluster {c['nodes_online']}/{c['nodes_total']} nodes online")
    return ", ".join(parts) + "."


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def workspace_home() -> CallToolResult:
    """The Workspace's Home view: recent work, the cluster at a glance and shortcuts."""
    d = home_data_dict()
    return tool_result(_summary(d), d)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def workspace_home_data(cluster: bool = True) -> CallToolResult:
    """Refresh the Home view (``cluster`` false: local state only, no cluster round trip)."""
    d = home_data_dict(cluster=cluster)
    return tool_result(_summary(d), d)


# ------------------------------------------------------------------ command palette

_palette_lock = threading.Lock()
_palette_cache: dict[str, tuple[float, list[dict[str, Any]], bool]] = {}


def _tables(refresh: bool = False) -> tuple[list[dict[str, Any]], bool]:
    p = conn_mod.active()
    key = p.name if p else ""
    now = time.time()
    with _palette_lock:
        hit = _palette_cache.get(key)
        if hit and not refresh and now - hit[0] < _PALETTE_TTL_S:
            return hit[1], hit[2]
    placeholders = ", ".join(["%s"] * len(_SYSTEM_DBS))
    rows = db.execute(
        f"{_MARKER} SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES"
        f" WHERE TABLE_SCHEMA NOT IN ({placeholders}) ORDER BY TABLE_SCHEMA, TABLE_NAME LIMIT {_MAX_TABLES + 1}",
        _SYSTEM_DBS,
    )[1]
    truncated = len(rows) > _MAX_TABLES
    tables = [{"database": r["TABLE_SCHEMA"], "table": r["TABLE_NAME"], "view": r["TABLE_TYPE"] != "BASE TABLE"}
              for r in rows[:_MAX_TABLES]]
    with _palette_lock:
        _palette_cache[key] = (now, tables, truncated)
    return tables, truncated


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def workspace_palette(refresh: bool = False) -> CallToolResult:
    """Items for the Workspace's command palette: tables, recent files, notebooks and saved connections."""
    error = None
    try:
        tables, truncated = _tables(refresh)
    except Exception as exc:  # noqa: BLE001 - the palette still lists views, tabs and files
        tables, truncated, error = [], False, str(exc)[:300]
    p = conn_mod.active()
    data = {
        "tables": tables, "tables_truncated": truncated, "tables_error": error,
        "recent_files": editor_state.recent_files()[:20],
        "notebooks": _notebooks(20),
        "connections": [{"name": c.name, "active": bool(p and c.name == p.name)} for c in conn_mod.profiles()],
    }
    return tool_result(f"{len(tables)} table(s), {len(data['recent_files'])} recent file(s)", data)
