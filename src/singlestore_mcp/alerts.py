"""Alerts: a background checker in the server process that watches the cluster against simple rules.

Rules (each on/off, thresholds editable in the Alerts view, stored in ``~/.singlestore-mcp/alerts.json``):

- a query running longer than N s (MV_PROCESSLIST);
- a finished query slower than N s, and failed queries (new MV_TRACE_EVENTS since the last check);
- failed pipeline batches, new pipeline errors and pipelines in the Error state
  (PIPELINES_BATCHES_SUMMARY, PIPELINES_ERRORS, PIPELINES);
- node memory over X% of max_memory, disk over X% (MV_SYSINFO_MEM / MV_SYSINFO_DISK, as the Cluster Monitor);
- a node that isn't online (MV_NODES);
- trends from the Cluster Monitor's History (``metrics_store``, local SQLite, no cluster query): a disk that fills,
  or memory that reaches max_memory, within N days at the rate it climbed steadily over the last 24 h.

Every check runs a few queries in parallel (tagged ``/* s2-alerts */`` and left out of everything they watch).
An alert has a stable key, so a long-running query or a full disk is *one* alert with first / last seen and a
count, not one per minute. Alerts that recur after being acknowledged become unacknowledged again.

State is kept in memory and in alerts.json (history capped), re-read when another server process (e.g. the
desktop workspace next to the one Claude runs) changed it. The checker never raises: errors become a
"checks failing" alert.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from typing import Any

from . import fileio, history_store
from .db import db
from .paths import data_dir

MARKER = "/* s2-alerts */"
MAX_ALERTS = 300
_NOT_LIKE_OURS = f"%{history_store.MARKER_PREFIX}%"

DEFAULT_RULES: dict[str, dict[str, Any]] = {
    "long_running": {"enabled": True, "seconds": 60, "label": "Query running longer than", "unit": "s"},
    "slow_query": {"enabled": True, "seconds": 300, "label": "Finished query slower than", "unit": "s"},
    "failed_query": {"enabled": True, "label": "Failed queries"},
    "pipeline": {"enabled": True, "label": "Failed pipeline batches, pipeline errors and stopped-with-error pipelines"},
    "memory": {"enabled": True, "percent": 85, "label": "Node memory above (% of max_memory)", "unit": "%"},
    "disk": {"enabled": True, "percent": 90, "label": "Disk usage above", "unit": "%"},
    "node_offline": {"enabled": True, "label": "Node not online"},
    # Trends from the Cluster Monitor's History (metrics.db, local): a steady climb over the last 24 h.
    "disk_trend": {"enabled": True, "days": 14, "label": "Disk projected full within (growth over the last 24 h)", "unit": "days"},
    "memory_trend": {"enabled": True, "days": 3, "label": "Memory projected to reach max_memory within (last 24 h)", "unit": "days"},
    # ★ Saved statements (Query History → Saved): the average of their recent runs (plan cache counters, last 15 min)
    # against their baseline (the average when saved, else the plan cache's average before) - X times or more.
    "saved_slower": {"enabled": True, "factor": 3, "min_runs": 5, "unit": "×",
                     "label": "★ Saved statement slower than its baseline by (recent runs, plan cache)"},
}
DEFAULT_SETTINGS = {"interval_s": 60, "notify": False}
_RULE_FIELDS = ("enabled", "seconds", "percent", "days", "factor", "min_runs")
SAVED_WINDOW_S = 900        # "recent" runs of a saved statement: the last 15 minutes
SAVED_MIN_EXTRA_MS = 10.0   # and at least this much slower (no alerts on 0.1 ms -> 0.4 ms)

_lock = threading.RLock()
_state: dict[str, Any] = {}
_mtime: float = 0.0
_status: dict[str, Any] = {"running": False, "last_check": None, "last_error": None, "last_seconds": None, "checks": 0}
_thread: threading.Thread | None = None
_stop = threading.Event()
_wake = threading.Event()


def open_alerts_of_users(users_dir: Any, days: int = 7, limit: int = 200) -> list[dict[str, Any]]:
    """Server version: every user's open (unacknowledged) alerts of the last ``days``, newest first, from their
    Studio folders (``<users_dir>/<user>/state/alerts.json``). Each user's alerts stay their own; Studio admins see
    them all (the hub's admin page, and the Alerts view through the collector)."""
    from pathlib import Path

    cut = time.time() - days * 86400
    out: list[dict[str, Any]] = []
    base = Path(users_dir)
    for path in base.glob("*/state/alerts.json") if base.is_dir() else []:
        try:
            data = fileio.read_json(path, {})
        except Exception:  # noqa: BLE001 - a file being written: next refresh
            continue
        user = path.parent.parent.name
        for a in (data.get("alerts") or []) if isinstance(data, dict) else []:
            if isinstance(a, dict) and not a.get("acked") and (a.get("last_seen") or 0) >= cut:
                out.append({**{k: a.get(k) for k in ("kind", "severity", "title", "detail", "count", "first_seen",
                                                     "last_seen", "active", "source")}, "user": user})
    out.sort(key=lambda a: -(a.get("last_seen") or 0))
    return out[:limit]


def _file():
    return data_dir() / "alerts.json"


def _fresh() -> dict[str, Any]:
    return {"rules": copy.deepcopy(DEFAULT_RULES), "settings": dict(DEFAULT_SETTINGS), "alerts": [], "watermarks": {}, "checked_at": {}}


def _load() -> None:
    """(Re)read alerts.json if it changed on disk. Call with _lock held."""
    global _state, _mtime
    path = _file()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        if not _state:
            _state = _fresh()
        return
    if _state and mtime == _mtime:
        return
    try:
        data = fileio.read_json(path, {})
    except OSError:  # still in use after the retries: keep what we have, try again next time
        if not _state:
            _state = _fresh()
        return
    _state, _mtime = _parse(data), mtime


def _parse(data: Any) -> dict[str, Any]:
    """An alerts file's content as a state (defaults for what it lacks)."""
    if not isinstance(data, dict):
        data = {}
    state = _fresh()
    for name, rule in (data.get("rules") or {}).items():
        if name in state["rules"] and isinstance(rule, dict):
            state["rules"][name].update({k: v for k, v in rule.items() if k in _RULE_FIELDS and k in state["rules"][name]})
    state["settings"].update({k: v for k, v in (data.get("settings") or {}).items() if k in DEFAULT_SETTINGS})
    state["alerts"] = [a for a in data.get("alerts") or [] if isinstance(a, dict) and a.get("key")]
    state["watermarks"] = data.get("watermarks") or {}
    state["checked_at"] = data.get("checked_at") or {}
    return state


def _write(path: Any, st: dict[str, Any]) -> None:
    st["alerts"] = st["alerts"][-MAX_ALERTS:]
    rules = {k: {f: v for f, v in r.items() if f in _RULE_FIELDS} for k, r in st["rules"].items()}
    fileio.write_text(path, json.dumps({**st, "rules": rules}, indent=1, default=str))


def _save() -> None:
    """Write alerts.json atomically. Call with _lock held."""
    global _mtime
    path = _file()
    _write(path, _state)
    _mtime = path.stat().st_mtime


def _now() -> float:
    return round(time.time(), 1)


# ------------------------------------------------------------------ public state

def state(include_alerts: bool = True) -> dict[str, Any]:
    with _lock:
        _load()
        alerts = list(reversed(_state["alerts"]))  # newest first
        return {
            "rules": copy.deepcopy(_state["rules"]),
            "settings": dict(_state["settings"]),
            "unacknowledged": sum(1 for a in alerts if not a.get("acked")),
            "active": sum(1 for a in alerts if a.get("active")),
            "total": len(alerts),
            "status": dict(_status, interval_s=_state["settings"]["interval_s"], by_collector=collector_checks()),
            **({"alerts": copy.deepcopy(alerts)} if include_alerts else {}),
            "newest": alerts[0]["last_seen"] if alerts else None,
            "newest_unacked": [{"id": a["id"], "title": a["title"], "severity": a["severity"]}
                               for a in alerts if not a.get("acked")][:5],
        }


def update_rules(rules: dict[str, Any] | None = None, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    with _lock:
        _load()
        for name, change in (rules or {}).items():
            rule = _state["rules"].get(name)
            if rule is None or not isinstance(change, dict):
                raise ValueError(f"Unknown alert rule {name!r}")
            if "enabled" in change:
                rule["enabled"] = bool(change["enabled"])
            if "seconds" in change and "seconds" in rule:
                rule["seconds"] = max(1, int(float(change["seconds"])))
            if "percent" in change and "percent" in rule:
                rule["percent"] = max(1, min(100, int(float(change["percent"]))))
            if "days" in change and "days" in rule:
                rule["days"] = max(1, min(365, int(float(change["days"]))))
            if "factor" in change and "factor" in rule:
                rule["factor"] = round(max(1.1, min(100.0, float(change["factor"]))), 2)
            if "min_runs" in change and "min_runs" in rule:
                rule["min_runs"] = max(1, min(100000, int(float(change["min_runs"]))))
        for key, value in (settings or {}).items():
            if key == "interval_s":
                _state["settings"]["interval_s"] = max(15, min(3600, int(float(value))))
            elif key == "notify":
                _state["settings"]["notify"] = bool(value)
            else:
                raise ValueError(f"Unknown alert setting {key!r}")
        _save()
    _wake.set()  # a new interval / rule applies at once
    return state(include_alerts=False)


def acknowledge(ids: list[str] | None = None) -> int:
    """Acknowledge the given alerts, or all of them (ids None)."""
    n = 0
    with _lock:
        _load()
        for a in _state["alerts"]:
            if not a.get("acked") and (ids is None or a["id"] in ids):
                a["acked"] = _now()
                n += 1
        _save()
    return n


def clear(only_acknowledged: bool = False) -> int:
    with _lock:
        _load()
        before = len(_state["alerts"])
        _state["alerts"] = [a for a in _state["alerts"] if only_acknowledged and not a.get("acked")]
        _save()
        return before - len(_state["alerts"])


# ------------------------------------------------------------------ recording

def _record(found: list[dict[str, Any]], source: str, continuing_kinds: set[str], st: dict[str, Any] | None = None,
            others_unwatched: bool = True) -> None:
    """Merge one check's findings into the alert list (``st``: another state than this process', e.g. a user's file
    in the collector). Call with _lock held.

    ``continuing`` findings (a query still running, a full disk) update one alert; while it stays
    active it isn't re-raised. ``occurrence`` findings (a failure) add to the count and re-open it.
    Continuing alerts of the checked kinds that weren't found again are marked ended.
    """
    alerts_ = (st if st is not None else _state)["alerts"]
    now = _now()
    by_key = {a["key"]: a for a in alerts_ if a.get("source") == source}
    seen: set[str] = set()
    for f in found:
        key = f["key"]
        seen.add(key)
        a = by_key.get(key)
        if a is None:
            a = {"id": f"{int(now * 1000):x}{len(alerts_) % 1000:03d}", "key": key, "source": source,
                 "first_seen": now, "count": 0, "acked": None}
            alerts_.append(a)
            by_key[key] = a
        elif not f.get("continuing") or not a.get("active"):
            # Newest at the end of the list (the view shows newest first).
            alerts_.remove(a)
            alerts_.append(a)
        if f.get("continuing"):
            if not a.get("active"):  # new, or back after it ended
                a["count"] = a.get("count", 0) + 1
                a["acked"] = None
                a.pop("ended", None)
                a.pop("unwatched", None)
            a["active"] = True
        else:
            a["count"] = a.get("count", 0) + int(f.get("count", 1))
            a["acked"] = None
            a["active"] = False
        a.update({k: v for k, v in f.items() if k not in ("key", "count", "continuing")})
        a["last_seen"] = now
    for a in by_key.values():
        if a.get("active") and a["kind"] in continuing_kinds and a["key"] not in seen:
            a["active"] = False
            a["ended"] = now
    for a in alerts_ if others_unwatched else ():
        if a.get("active") and a.get("source") != source:
            # Another cluster (the active connection was switched): no longer watched, so no longer "active".
            a["active"] = False
            a["unwatched"] = True


def record_external(found: list[dict[str, Any]], kinds: set[str]) -> None:
    """Findings of a checker outside ``check_once`` (the SAS Viya probe, on its own interval) into the alert list:
    its continuing alerts of ``kinds`` that weren't found again have ended. Recorded under the cluster's source, as
    the cluster checks' alerts, so the next cluster check doesn't take them for another cluster's."""
    try:
        source = history_store.source_id()
    except Exception:  # noqa: BLE001
        source = "?"
    with _lock:
        _load()
        _record(found, source, kinds, others_unwatched=False)
        _save()


# ------------------------------------------------------------------ the checks

def _q(sql: str, params: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
    return db.execute(f"{MARKER} {sql}", params)[1]


def _short(sql: str | None, n: int = 160) -> str:
    return " ".join((sql or "").split())[:n]


def _running_rows(seconds: int) -> list[dict[str, Any]]:
    return _q(
        "SELECT NODE_ID, ID, USER, DB, TIME, STATE, LEFT(INFO, 2000) AS INFO FROM information_schema.MV_PROCESSLIST"
        " WHERE COMMAND <> 'Sleep' AND USER <> 'distributed' AND TIME >= %s AND INFO IS NOT NULL"
        " AND INFO NOT LIKE %s ORDER BY TIME DESC LIMIT 50",
        (int(seconds), _NOT_LIKE_OURS),
    )


def _running_findings(rows: list[dict[str, Any]], rule: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "key": f"running:{r['NODE_ID']}:{r['ID']}:{history_store.shape_of(r['INFO'])}",
        "kind": "long_running", "severity": "warning" if r["TIME"] < 10 * rule["seconds"] else "critical",
        "title": f"Query running {r['TIME']} s",
        "detail": f"{r['USER']}@{r['DB'] or '-'} (connection {r['ID']}, node {r['NODE_ID']}, {r['STATE'] or 'running'}): {_short(r['INFO'])}",
        "sql": (r["INFO"] or "")[:2000], "seconds": r["TIME"], "connection_id": r["ID"], "node_id": r["NODE_ID"],
        "continuing": True,
    } for r in rows if int(r["TIME"] or 0) >= int(rule["seconds"])]


def _check_running(rule: dict[str, Any]) -> list[dict[str, Any]]:
    return _running_findings(_running_rows(rule["seconds"]), rule)


def _check_history(slow: dict[str, Any] | None, failed: dict[str, Any] | None, mark: dict[str, Any]) -> list[dict[str, Any]]:
    """Finished queries since the last check: slower than the threshold, or failed."""
    return _history_findings(_history_rows(slow, failed, mark), slow, failed)


def _history_rows(slow: dict[str, Any] | None, failed: dict[str, Any] | None, mark: dict[str, Any]) -> list[dict[str, Any]]:
    """The trace's finished runs since the watermark that are slower than ``slow`` or failed (moves the watermark)."""
    if mark.get("trace_time") is None:
        # First check on this cluster: start from now (no flood of old alerts).
        mark["trace_time"] = str(_q("SELECT NOW(6) AS t")[0]["t"])
        return []
    conds = []
    params: list[Any] = [mark["trace_time"], _NOT_LIKE_OURS]
    if slow:
        conds.append("DETAILS::%%duration_ms >= %s")
        params.append(int(slow["seconds"]) * 1000)
    if failed:
        conds.append("DETAILS::%%success = 0")
    rows = _q(
        "SELECT TIME, DETAILS::%%duration_ms AS ms, DETAILS::%%success AS ok, DETAILS::$user_name AS user,"
        " DETAILS::$context_database AS db, DETAILS::$error_code AS error_code, DETAILS::$error_message AS error_message,"
        " LEFT(DETAILS::$query_text, 2000) AS q FROM information_schema.MV_TRACE_EVENTS"
        " WHERE EVENT_TYPE = 'Query_completion' AND TIME > %s"
        " AND (DETAILS::$query_text IS NULL OR DETAILS::$query_text NOT LIKE %s)"
        f" AND ({' OR '.join(conds)}) ORDER BY TIME LIMIT 500",
        tuple(params),
    )
    for r in rows:
        mark["trace_time"] = max(mark["trace_time"], str(r["TIME"]))
    return rows


def _history_findings(rows: list[dict[str, Any]], slow: dict[str, Any] | None,
                      failed: dict[str, Any] | None) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        shape = history_store.shape_of(r["q"])
        ok = r["ok"] not in (0, False)
        ms = int(r["ms"] or 0)
        if not ok and failed:
            key = f"failed:{r['error_code'] or '?'}:{shape}"
            f = out.setdefault(key, {
                "key": key, "kind": "failed_query", "severity": "warning", "count": 0,
                "title": f"Query failed: {r['error_code'] or 'error'}",
                "detail": f"{r['user']}@{r['db'] or '-'}: {(r['error_message'] or '')[:300]}",
                "sql": (r["q"] or "")[:2000], "shape": shape})
            f["count"] += 1
        elif ok and slow and ms >= int(slow["seconds"]) * 1000:
            key = f"slow:{shape}"
            f = out.setdefault(key, {
                "key": key, "kind": "slow_query", "severity": "info", "count": 0, "seconds": 0,
                "detail": f"{r['user']}@{r['db'] or '-'}: {_short(r['q'])}", "sql": (r["q"] or "")[:2000], "shape": shape})
            f["count"] += 1
            f["seconds"] = max(f["seconds"], round(ms / 1000, 1))
            f["title"] = f"Query took {f['seconds']:g} s"
    return list(out.values())


def _check_pipelines(mark: dict[str, Any]) -> list[dict[str, Any]]:
    first = mark.get("batch_id") is None
    batches, errors, states, top = db.parallel(
        lambda: [] if first else _q(
            "SELECT DATABASE_NAME, PIPELINE_NAME, COUNT(*) AS n, MAX(BATCH_ID) AS last_id, MAX(START_TIME) AS t"
            " FROM information_schema.PIPELINES_BATCHES_SUMMARY WHERE BATCH_STATE = 'Failed' AND BATCH_ID > %s"
            " GROUP BY 1, 2", (int(mark["batch_id"]),)),
        lambda: [] if first else _q(
            "SELECT DATABASE_NAME, PIPELINE_NAME, ERROR_CODE, ERROR_KIND, COUNT(*) AS n, MAX(ERROR_UNIX_TIMESTAMP) AS t,"
            " MAX(ERROR_MESSAGE) AS msg FROM information_schema.PIPELINES_ERRORS WHERE ERROR_UNIX_TIMESTAMP > %s"
            " GROUP BY 1, 2, 3, 4", (float(mark["error_ts"]),)),
        lambda: _q("SELECT DATABASE_NAME, PIPELINE_NAME, STATE FROM information_schema.PIPELINES WHERE STATE = 'Error'"),
        lambda: _q("SELECT (SELECT MAX(BATCH_ID) FROM information_schema.PIPELINES_BATCHES_SUMMARY) AS b,"
                   " (SELECT MAX(ERROR_UNIX_TIMESTAMP) FROM information_schema.PIPELINES_ERRORS) AS e"),
    )
    if top:
        mark["batch_id"] = max(int(mark.get("batch_id") or 0), int(top[0]["b"] or 0))
        mark["error_ts"] = max(float(mark.get("error_ts") or 0), float(top[0]["e"] or 0))
    out = []
    for r in batches:
        name = f"{r['DATABASE_NAME']}.{r['PIPELINE_NAME']}"
        out.append({"key": f"pipeline-batch:{name}", "kind": "pipeline", "severity": "warning", "count": int(r["n"]),
                    "title": f"Pipeline batch failed: {name}",
                    "detail": f"{r['n']} failed batch(es), last started {r['t']}.", "pipeline": name})
    for r in errors:
        name = f"{r['DATABASE_NAME']}.{r['PIPELINE_NAME']}"
        out.append({"key": f"pipeline-error:{name}:{r['ERROR_CODE']}", "kind": "pipeline", "severity": "warning",
                    "count": int(r["n"]), "title": f"Pipeline error {r['ERROR_CODE']} ({r['ERROR_KIND']}): {name}",
                    "detail": (r["msg"] or "")[:400], "pipeline": name})
    for r in states:
        name = f"{r['DATABASE_NAME']}.{r['PIPELINE_NAME']}"
        out.append({"key": f"pipeline-state:{name}", "kind": "pipeline_state", "severity": "critical",
                    "title": f"Pipeline stopped with an error: {name}", "pipeline": name,
                    "detail": "The pipeline is in the Error state; it doesn't load until it's started again.",
                    "continuing": True})
    return out


def _check_nodes(rules: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    mem_rule, disk_rule, node_rule = (rules[k] if rules[k]["enabled"] else None for k in ("memory", "disk", "node_offline"))
    nodes, mem, disk = db.parallel(
        lambda: _q("SELECT ID, IP_ADDR, PORT, TYPE, STATE, MAX_MEMORY_MB FROM information_schema.MV_NODES"),
        lambda: _q("SELECT NODE_ID, MEMSQL_B FROM information_schema.MV_SYSINFO_MEM") if mem_rule else [],
        lambda: _q("SELECT NODE_ID, MOUNT_POINT, MEMSQL_DIRS, MOUNT_TOTAL_B, MOUNT_USED_B"
                   " FROM information_schema.MV_SYSINFO_DISK WHERE MEMSQL_DIRS <> ''") if disk_rule else [],
    )
    host = {n["ID"]: n["IP_ADDR"].split(".svc-")[0] for n in nodes}
    out = []
    if node_rule:
        for n in nodes:
            if str(n["STATE"]).lower() != "online":
                out.append({"key": f"node:{n['ID']}", "kind": "node_offline", "severity": "critical",
                            "title": f"Node {host[n['ID']]} is {n['STATE']}", "continuing": True,
                            "detail": f"{n['TYPE']} node {n['IP_ADDR']}:{n['PORT']} reports state {n['STATE']}."})
    if mem_rule:
        max_b = {n["ID"]: (n["MAX_MEMORY_MB"] or 0) * 1024 * 1024 for n in nodes}
        for m in mem:
            total = max_b.get(m["NODE_ID"]) or 0
            if total and m["MEMSQL_B"] is not None:
                pct = m["MEMSQL_B"] / total * 100
                if pct >= mem_rule["percent"]:
                    out.append({"key": f"memory:{m['NODE_ID']}", "kind": "memory", "continuing": True,
                                "severity": "critical" if pct >= 95 else "warning", "percent": round(pct, 1),
                                "title": f"Memory {pct:.0f}% on {host.get(m['NODE_ID'], m['NODE_ID'])}",
                                "detail": f"SingleStore uses {m['MEMSQL_B'] / 1024 ** 3:.1f} GB of {total / 1024 ** 3:.1f} GB max_memory."})
    if disk_rule:
        for d in disk:
            total, used = int(d["MOUNT_TOTAL_B"] or 0), int(d["MOUNT_USED_B"] or 0)
            if total:
                pct = used / total * 100
                if pct >= disk_rule["percent"]:
                    out.append({"key": f"disk:{d['NODE_ID']}:{d['MOUNT_POINT']}", "kind": "disk", "continuing": True,
                                "severity": "critical" if pct >= 97 else "warning", "percent": round(pct, 1),
                                "title": f"Disk {pct:.0f}% full on {host.get(d['NODE_ID'], d['NODE_ID'])}",
                                "detail": f"{d['MOUNT_POINT']} ({d['MEMSQL_DIRS']}): {used / 1024 ** 3:.0f} of {total / 1024 ** 3:.0f} GB used."})
    return out


def _gb(b: float) -> str:
    return f"{b / 1024 ** 3:.1f} GB" if b < 100 * 1024 ** 3 else f"{b / 1024 ** 3:.0f} GB"


def check_trends(disk_rule: dict[str, Any] | None, mem_rule: dict[str, Any] | None,
                 trends: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Disk / memory climbing steadily (Cluster Monitor History, metrics.db): full / at max_memory within the rule's days.
    No cluster query; nothing is found while the history has less than 6 h of samples (or the sampler is off)."""
    from . import metrics_store

    if trends is None:
        trends = metrics_store.current_trends()
    out = []
    for node in trends:
        name = node.get("host") or node["node_id"]
        for kind, rule, what, cap_word in (("disk", disk_rule, "Disk", "full"), ("memory", mem_rule, "Memory", "at max_memory")):
            t = node.get(kind)
            if not rule or not t or t.get("days_left") is None or t["days_left"] > rule["days"]:
                continue
            days = t["days_left"]
            when = f"{days * 24:.0f} h" if days < 2 else f"{days:.0f} days"
            out.append({
                "key": f"{kind}_trend:{node['node_id']}", "kind": f"{kind}_trend", "continuing": True,
                "severity": "critical" if days <= min(2, rule["days"] / 3) else "warning",
                "title": f"{what} on {name} {cap_word} in ~{when} at the current rate",
                "detail": (f"Grew {_gb(t['per_day_b'])}/day over the last {t['span_s'] / 3600:.0f} h (steady climb, fit R² {t['r2']}); "
                           f"{_gb(t['used_b'])} of {_gb(t['cap_b'])} {'used' if kind == 'disk' else 'max_memory in use'}. "
                           "From the Cluster Monitor's History (one sample a minute)."),
                "days_left": days, "node_id": node["node_id"],
            })
    return out


class _PlanWatch:
    """The saved statements' recent runs, from the plan cache's counters between two checks (one light read per check,
    no text): the text only of plans that ran and aren't known yet (a small read, then remembered). In memory, one per
    process; a check after a long gap (another process checked meanwhile, a sleep) starts afresh."""

    def __init__(self) -> None:
        self.source: str | None = None
        self.prev: dict[tuple[int, int], dict[str, Any]] | None = None
        self.prev_at = 0.0
        self.stmt_of: dict[tuple[int, int], str] = {}             # plan -> statement key ("": not known by its text)
        self.recent: dict[str, list[tuple[float, int, float]]] = {}  # statement -> [(when, runs, ms)]
        self.first: dict[str, tuple[int, float]] = {}            # statement -> plan cache totals before its runs here

    def step(self, wanted: set[str], source: str, max_gap: float) -> dict[str, dict[str, Any]]:
        from . import saved_sql

        now_t = time.time()
        if source != self.source:  # another cluster: nothing carries over
            self.prev, self.stmt_of, self.recent, self.first = None, {}, {}, {}
            self.source = source
        now = saved_sql._plans(_q)
        prev, gap = self.prev, now_t - self.prev_at
        self.prev, self.prev_at = now, now_t
        if prev is not None and gap <= max_gap:
            deltas = {}
            for k, r in now.items():
                b = prev.get(k)
                runs = int(r["RUNS"] or 0) - (int(b["RUNS"] or 0) if b else 0)
                if runs > 0:
                    deltas[k] = (runs, max(0.0, float(r["EXECUTION_TIME"] or 0) - (float(b["EXECUTION_TIME"] or 0) if b else 0.0)), b)
            unknown = [k for k in deltas if k not in self.stmt_of][:saved_sql.MAX_TEXT_IDS]
            if unknown:
                if len(self.stmt_of) > 50000:
                    self.stmt_of.clear()
                texts = saved_sql.plan_texts_by_id(unknown, _q)
                for k in unknown:
                    t = texts.get(k)
                    self.stmt_of[k] = (saved_sql.key_of(t["QUERY_TEXT"] or "", t["DATABASE_NAME"] or None, parameterized=True)
                                       if t else "")
            for k, (runs, ms, b) in deltas.items():
                stmt = self.stmt_of.get(k)
                if not stmt or stmt not in wanted:
                    continue
                if stmt not in self.first and b is not None:
                    self.first[stmt] = (int(b["RUNS"] or 0), float(b["EXECUTION_TIME"] or 0))
                self.recent.setdefault(stmt, []).append((now_t, runs, ms))
        out = {}
        for stmt in wanted:
            kept = [x for x in self.recent.get(stmt, []) if x[0] >= now_t - SAVED_WINDOW_S]
            if kept:
                self.recent[stmt] = kept
            else:
                self.recent.pop(stmt, None)
            first = self.first.get(stmt, (0, 0.0))
            out[stmt] = {"runs": sum(x[1] for x in kept), "ms": sum(x[2] for x in kept),
                         "first_runs": first[0], "first_ms": first[1]}
        return out


_watch = _PlanWatch()


def _saved_findings(items: list[dict[str, Any]], stats: dict[str, dict[str, Any]], rule: dict[str, Any]) -> list[dict[str, Any]]:
    """★ Saved statements whose recent average is ``factor`` times their baseline or more: the average when saved (a
    test's or the plan cache's), else the plan cache's average before the runs watched here."""
    out = []
    for it in items:
        st = stats.get(it["stmt"])
        if not st or st["runs"] < int(rule["min_runs"]) or st["runs"] <= 0:
            continue
        recent = st["ms"] / st["runs"]
        saved = (it.get("stats") or {}).get("avg_ms")
        if saved:
            base, how = float(saved), "its average when saved"
        elif st["first_runs"] >= int(rule["min_runs"]) and st["first_ms"] > 0:
            base, how = st["first_ms"] / st["first_runs"], f"its plan cache average before ({st['first_runs']:,} runs)"
        else:
            continue
        if base <= 0 or recent < float(rule["factor"]) * base or recent - base < SAVED_MIN_EXTRA_MS:
            continue
        ratio = recent / base
        out.append({
            "key": f"saved_slower:{it['stmt']}", "kind": "saved_slower", "continuing": True,
            "severity": "critical" if ratio >= 3 * float(rule["factor"]) else "warning",
            "title": f"★ Saved statement {ratio:.1f}× slower",
            "detail": (f"Avg {recent:,.1f} ms over its last {st['runs']:,} runs (last {SAVED_WINDOW_S // 60} min) vs "
                       f"{base:,.1f} ms, {how}: {_short(it.get('sql'))}"),
            "sql": (it.get("sql") or "")[:2000], "stmt": it["stmt"], "ratio": round(ratio, 2),
            "recent_ms": round(recent, 2), "baseline_ms": round(base, 2), "database": it.get("database"),
        })
    return out


def _max_gap(interval: float) -> float:
    return max(300.0, 5 * float(interval))


def _guarded(name: str, fn: Any) -> Any:
    def run() -> tuple[str, Any, str | None]:
        try:
            return name, fn(), None
        except Exception as exc:  # noqa: BLE001 - reported as a "checks failing" alert
            return name, [], f"{name}: {str(exc)[:300]}"
    return run


def _failing(tasks: list[tuple[str, Any]], results: list[tuple[str, Any, str | None]], errors: list[str]) -> list[dict[str, Any]]:
    """A "checks failing" finding when every cluster check failed (the trend check is local: it doesn't say whether
    the cluster answers)."""
    cluster_tasks = [n for n, _ in tasks if n != "trends"]
    if cluster_tasks and len([1 for n, _, e in results if e and n != "trends"]) == len(cluster_tasks):
        return [{"key": "checks-failing", "kind": "check_error", "severity": "critical",
                 "title": "Alert checks can't reach the cluster", "detail": "; ".join(errors)[:600], "continuing": True}]
    return []


def _checked_kinds(on: dict[str, Any], failed_tasks: set[str]) -> set[str]:
    """The continuing kinds this check looked at: their alerts not found again have ended. A kind whose check itself
    failed wasn't really "not found": those alerts stay."""
    checked = {k for k in ("long_running", "memory", "disk", "node_offline", "disk_trend", "memory_trend", "saved_slower")
               if on.get(k)} | {"check_error"}
    if on.get("pipeline"):
        checked.add("pipeline_state")
    for task, kinds in (("long_running", {"long_running"}), ("pipeline", {"pipeline_state"}),
                        ("nodes", {"memory", "disk", "node_offline"}), ("trends", {"disk_trend", "memory_trend"}),
                        ("saved", {"saved_slower"})):
        if task in failed_tasks:
            checked -= kinds
    return checked


def check_once() -> dict[str, Any]:
    """Run every enabled rule once and record the findings. Never raises."""
    started = time.time()
    with _lock:
        _load()
        rules = copy.deepcopy(_state["rules"])
        interval = float(_state["settings"].get("interval_s") or 60)
    try:
        source = history_store.source_id()
    except Exception:  # noqa: BLE001
        source = "?"
    with _lock:
        mark = dict(_state["watermarks"].get(source) or {})
    start_mark = dict(mark)
    on = {k: (r if r["enabled"] else None) for k, r in rules.items()}
    from . import saved_sql

    try:
        items = saved_sql.items() if on["saved_slower"] else []
    except Exception:  # noqa: BLE001 - an unreadable saved_sql.json: nothing to watch
        items = []
    tasks: list[tuple[str, Any]] = []
    if on["long_running"]:
        tasks.append(("long_running", lambda: _check_running(on["long_running"])))
    if on["slow_query"] or on["failed_query"]:
        tasks.append(("history", lambda: _check_history(on["slow_query"], on["failed_query"], mark)))
    if on["pipeline"]:
        tasks.append(("pipeline", lambda: _check_pipelines(mark)))
    if on["memory"] or on["disk"] or on["node_offline"]:
        tasks.append(("nodes", lambda: _check_nodes(rules)))
    if on["disk_trend"] or on["memory_trend"]:
        tasks.append(("trends", lambda: check_trends(on["disk_trend"], on["memory_trend"])))
    if items:
        tasks.append(("saved", lambda: _saved_findings(
            items, _watch.step({i["stmt"] for i in items}, source, _max_gap(interval)), on["saved_slower"])))

    # With the checks: a durable copy of the history for the Trends tab (cheap: only new events; never raises).
    results = db.parallel(*[_guarded(n, f) for n, f in tasks], history_store.safe_sync)[:-1]
    found = [f for _, items_, _ in results for f in items_]
    errors = [e for _, _, e in results if e]
    found += _failing(tasks, results, errors)
    checked = _checked_kinds(on, {n for n, _, e in results if e})
    with _lock:
        _load()
        stored = _state["watermarks"].get(source) or {}
        if any(stored.get(k) != start_mark.get(k) for k in ("trace_time", "batch_id", "error_ts")):
            # Another server process (e.g. the desktop workspace next to Claude's) checked the same cluster
            # meanwhile and already recorded these occurrences: keep only the continuing findings.
            found = [f for f in found if f.get("continuing")]
            mark = {k: max(v, stored[k]) if stored.get(k) is not None and v is not None else (v if v is not None else stored.get(k))
                    for k, v in {**stored, **mark}.items()}
        _record(found, source, checked)
        _state["watermarks"][source] = {**(_state["watermarks"].get(source) or {}), **mark}
        _state.setdefault("checked_at", {})[source] = time.time()
        _save()
    _status.update(last_check=_now(), last_error="; ".join(errors) or None,
                   last_seconds=round(time.time() - started, 2), checks=_status["checks"] + 1, source=source)
    return {"found": len(found), "errors": errors, "seconds": _status["last_seconds"]}


# ------------------------------------------------------------------ the background thread

def _checked_lately(interval: float) -> bool:
    """Another process with the same alerts file (the desktop Studio next to each Claude session's server) checked
    this cluster less than ~an interval ago: this one skips its turn, so the cluster is asked once per interval,
    not once per process."""
    try:
        source = history_store.source_id()
    except Exception:  # noqa: BLE001
        return False
    with _lock:
        _load()
        at = (_state.get("checked_at") or {}).get(source)
    lately = isinstance(at, (int, float)) and 0 <= time.time() - at < interval * 0.8
    if lately:
        _status["last_check"] = round(at, 1)  # the view's "last check" is the other process' (same alerts file)
    return lately


def _loop() -> None:
    time.sleep(float(os.environ.get("SINGLESTORE_MCP_ALERTS_DELAY", "15")))  # let the server start first
    forced = False
    while not _stop.is_set():
        with _lock:
            try:
                _load()
                interval = int(_state["settings"]["interval_s"])
            except Exception:  # noqa: BLE001
                interval = 60
        try:
            if collector_checks():
                # The server version's collector checks this user's rules (once for every user); this Studio only
                # checks itself when the collector hasn't for a few intervals (stopped, or doesn't know this user yet).
                _status["by_collector"] = True
                _hello()
                if forced:
                    ask_collector_to_check()
                elif not _checked_lately(interval * COLLECTOR_GRACE):
                    check_once()
            elif forced or not _checked_lately(interval):
                check_once()
        except Exception as exc:  # noqa: BLE001 - the checker must never take the server down
            _status["last_error"] = f"checker: {str(exc)[:300]}"
        _wake.clear()
        forced = _wake.wait(interval)
        if _stop.is_set():
            break
    _status["running"] = False


def start() -> bool:
    """Start the background checker (once per process). Settings → Monitoring → Alert checks off (or
    SINGLESTORE_MCP_ALERTS=0, which wins) turns it off."""
    global _thread
    from . import settings_store

    if not settings_store.get("monitoring.alerts_enabled"):
        return False
    with _lock:
        if _thread and _thread.is_alive():
            return True
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="s2-alerts", daemon=True)
        _status["running"] = True
        _thread.start()
    return True


def stop(timeout: float = 5.0) -> None:
    _stop.set()
    _wake.set()
    if _thread:
        _thread.join(timeout)


def check_now() -> None:
    """Wake the checker for an immediate check (or run one inline if it isn't running)."""
    if _thread and _thread.is_alive():
        _wake.set()
    else:
        check_once()


def check_now_here_or_collector() -> dict[str, Any]:
    """"Check now" in the Alerts view: by the collector when it checks this user's rules (server version), else here."""
    if collector_checks():
        r = ask_collector_to_check()
        if r is not None:
            return r
    return check_once()


# ------------------------------------------------------------------ server version: the collector checks for everyone
# With the hub's collector (``collector.py``), the alert checks run once, in the collector, for every user's rules -
# not in each Studio process (N users would ask the cluster N times a minute, and a Studio that is stopped while its
# user is away would check nothing). The collector learns each user from their Studio (``alerts_hello``: the SAS user,
# monitor group / admin from the hub's signed token, and the SingleStore user their connection signs in as), runs the
# union of everyone's rules with the service account, and writes each user's findings into that user's own
# alerts.json, filtered to what the user may see: queries of their SingleStore user only unless they are in the
# monitor group or Studio admins (as the Query History), pipelines only for those (the collector doesn't know other
# users' database grants); nodes, memory, disk and trends for everyone. Each user's thresholds apply to their own list.

COLLECTOR_GRACE = 4   # a Studio checks itself when the collector hasn't checked for ~3 intervals (0.8 x 4)


def collector_checks() -> bool:
    """The server version with the hub's collector for the active connection's cluster. Never on the desktop."""
    from . import remote, server_mode

    return server_mode.enabled() and remote.active()


def _hello() -> None:
    """Tell the collector this user's Studio is here (so it checks this user's rules); never raises."""
    from . import remote

    try:
        r = remote.call("alerts_hello")
    except Exception as exc:  # noqa: BLE001 - the collector is down: this Studio checks itself after the grace
        _status["collector_error"] = str(exc)[:300]
        return
    _status["collector_error"] = None
    if isinstance(r, dict) and r.get("last_check"):
        _status["last_check"] = r["last_check"]


def ask_collector_to_check() -> dict[str, Any] | None:
    """Ask the collector to check now (it waits for that check, ~a few seconds). None: no collector answered."""
    from . import remote

    try:
        r = remote.call("alerts_check_now")
    except Exception as exc:  # noqa: BLE001
        _status["collector_error"] = str(exc)[:300]
        return None
    if r is remote.LOCAL or not isinstance(r, dict):
        return None
    with _lock:
        _load()
    return {"collector": True, **r}


def _merge_rules(all_rules: list[dict[str, dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    """Every user's rules in one: a rule is on when anyone has it on, at the loosest threshold anyone set (each user's
    own threshold is applied to their findings afterwards)."""
    out = copy.deepcopy(DEFAULT_RULES)
    for name, r in out.items():
        ons = [rs[name] for rs in all_rules if rs.get(name, {}).get("enabled")]
        r["enabled"] = bool(ons)
        for field, pick in (("seconds", min), ("percent", min), ("days", max), ("factor", min), ("min_runs", min)):
            if ons and field in r:
                r[field] = pick(x.get(field, r[field]) for x in ons)
    return out


def _for_user(user: dict[str, Any], got: dict[str, tuple[list[Any], str | None]], stats: dict[str, Any]) -> list[dict[str, Any]]:
    """One user's findings from the collector's shared check: their rules, their thresholds, what they may see."""
    on = {k: (r if r["enabled"] else None) for k, r in user["rules"].items()}
    mine = (lambda who: True) if user["s2_user"] is None else (lambda who: (who or "") == user["s2_user"])
    out: list[dict[str, Any]] = []
    rows, err = got.get("long_running", ([], None))
    if on["long_running"] and not err:
        out += _running_findings([r for r in rows if mine(r.get("USER"))], on["long_running"])
    rows, err = got.get("history", ([], None))
    if (on["slow_query"] or on["failed_query"]) and not err:
        out += _history_findings([r for r in rows if mine(r.get("user"))], on["slow_query"], on["failed_query"])
    found, err = got.get("pipeline", ([], None))
    if on["pipeline"] and user["s2_user"] is None and not err:
        out += found
    found, err = got.get("nodes", ([], None))
    for f in found if not err else []:
        rule = on.get(f["kind"])
        if rule and ("percent" not in rule or f.get("percent", 100) >= rule["percent"]):
            out.append(f)
    found, err = got.get("trends", ([], None))
    for f in found if not err else []:
        rule = on.get(f["kind"])
        if rule and f.get("days_left") is not None and f["days_left"] <= rule["days"]:
            out.append(f)
    if on["saved_slower"] and user["items"] and not got.get("saved", ([], None))[1]:
        out += _saved_findings(user["items"], stats, on["saved_slower"])
    return out


def check_users(users_dir: Any, profiles: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The collector's check (server version): every known user's rules at once, one set of cluster reads, each user's
    findings into their own alerts.json (``<users_dir>/<folder>/state``). ``profiles``: folder -> {"m", "a",
    "s2_user"} as the user's Studio last told (``alerts_hello``). Never raises; returns what it did."""
    from pathlib import Path

    from . import saved_sql

    started = time.time()
    try:
        source = history_store.source_id()
    except Exception:  # noqa: BLE001
        source = "?"
    users = []
    for folder_name, prof in sorted(profiles.items()):
        folder = Path(users_dir) / folder_name / "state"
        if not folder.is_dir():
            continue
        try:
            st = _parse(fileio.read_json(folder / "alerts.json", {}))
        except Exception:  # noqa: BLE001 - being written: this user's turn comes next round
            continue
        items: list[dict[str, Any]] = []
        if st["rules"]["saved_slower"]["enabled"]:
            try:
                items = saved_sql.items(folder)
            except Exception:  # noqa: BLE001
                items = []
        see_all = bool(prof.get("m") or prof.get("a"))
        users.append({"folder": folder, "rules": st["rules"], "items": items, "interval_s": st["settings"]["interval_s"],
                      "s2_user": None if see_all else (str(prof.get("s2_user") or "").strip() or "\x00")})
    if not users:
        return {"users": 0, "seconds": 0.0, "errors": []}
    rules = _merge_rules([u["rules"] for u in users])
    on = {k: (r if r["enabled"] else None) for k, r in rules.items()}
    with _lock:
        _load()  # the collector's own alerts.json keeps its watermarks
        mark = dict(_state["watermarks"].get(source) or {})
    wanted = {i["stmt"] for u in users for i in u["items"]}
    interval = min(float(u["interval_s"]) for u in users)
    tasks: list[tuple[str, Any]] = []
    if on["long_running"]:
        tasks.append(("long_running", lambda: _running_rows(on["long_running"]["seconds"])))
    if on["slow_query"] or on["failed_query"]:
        tasks.append(("history", lambda: _history_rows(on["slow_query"], on["failed_query"], mark)))
    if on["pipeline"]:
        tasks.append(("pipeline", lambda: _check_pipelines(mark)))
    if on["memory"] or on["disk"] or on["node_offline"]:
        tasks.append(("nodes", lambda: _check_nodes(rules)))
    if on["disk_trend"] or on["memory_trend"]:
        tasks.append(("trends", lambda: check_trends(on["disk_trend"], on["memory_trend"])))
    if wanted:
        tasks.append(("saved", lambda: _watch.step(wanted, source, _max_gap(interval))))
    results = db.parallel(*[_guarded(n, f) for n, f in tasks]) if tasks else []
    got = {n: (v, e) for n, v, e in results}
    stats = got.get("saved", ({}, None))[0] or {}
    errors = [e for _, _, e in results if e]
    failing = _failing(tasks, results, errors)
    failed_tasks = {n for n, _, e in results if e}
    now = time.time()
    for u in users:
        found = _for_user(u, got, stats) + failing
        user_on = {k: (r if r["enabled"] else None) for k, r in u["rules"].items()}
        path = u["folder"] / "alerts.json"
        with _lock:
            try:
                st = _parse(fileio.read_json(path, {}))  # read again right before writing (the Studio may have acked)
                _record(found, source, _checked_kinds(user_on, failed_tasks), st, others_unwatched=False)
                st["watermarks"][source] = {**(st["watermarks"].get(source) or {}), **mark}
                st["checked_at"][source] = now
                _write(path, st)
            except Exception as exc:  # noqa: BLE001 - one user's file: the others still get theirs
                errors.append(f"{u['folder'].parent.name}: {str(exc)[:200]}")
    with _lock:
        _load()
        _state["watermarks"][source] = {**(_state["watermarks"].get(source) or {}), **mark}
        _state["checked_at"][source] = now
        _save()
    return {"users": len(users), "seconds": round(time.time() - started, 2), "errors": errors,
            "interval_s": max(15, int(interval))}
