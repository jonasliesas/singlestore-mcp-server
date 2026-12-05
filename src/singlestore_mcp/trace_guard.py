"""One guard for every change this Studio makes to the cluster's Query_completion event trace.

A test capture with full text and a workload run with "trace every query" both set the trace to 0 ms for a while
(DROP + CREATE: there is no ALTER) and set it back afterwards. Before this module each kept its own note of the
settings to put back, and neither knew of the other, so:

- a capture started during a traced workload noted "0 ms" as the settings to put back, and left the cluster
  tracing every query for good;
- a Studio that opened the Saved tab "recovered" the trace in the middle of another process' capture;
- a note left by a cut-off test was restored on whatever connection was active, also another cluster.

Now:

- ``begin`` reads the trace first. When it already traces every query with its text (someone else's run, or an
  admin's choice) nothing changes and nothing is noted: ``end`` then leaves it alone too.
- Otherwise the settings are noted in **one** file (``trace-restore.json`` in the data folder) with the cluster
  (host:port), the process and the time by which its run ends. While a note exists no second change starts: it's
  set back first (when it's ours to set back) or the start is refused.
- ``end`` / ``recover`` only set the trace back when the active connection is the noted cluster, and only while the
  trace still is the 0 ms trace we created (someone changed it since: theirs now, the note is dropped).
- ``recover`` leaves a note of a run still going in another process alone (until its end time has passed).
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from . import fileio
from .paths import data_dir

log = logging.getLogger(__name__)

MARKER = "/* s2-trace */"
OPTIONS = ("Query_text", "Duration_threshold_ms", "Trace_all_failed_executions", "Enhanced_stats_collection")
FULL = {"Query_text": "on", "Duration_threshold_ms": 0, "Trace_all_failed_executions": "on"}
FULL_SQL = ("CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 0,"
            " Trace_all_failed_executions = on)")
GRACE_S = 120  # a note's run counts as gone this long after the end time it gave

_lock = threading.RLock()
_mine: set[str] = set()  # ids of the changes this process made and hasn't set back


def _file():
    return data_dir() / "trace-restore.json"


def _legacy_files():
    # Before the guard: the workload's own note (a test capture's never shipped).
    return [data_dir("workloads") / "trace-restore.json", data_dir() / "capture_trace_restore.json"]


def _q(sql: str) -> list[dict[str, Any]]:
    from .db import db

    return db.execute(f"{MARKER} {sql}")[1]


def _cluster() -> dict[str, Any]:
    """The active connection: its name and the cluster it reaches (the trace is per cluster)."""
    from . import connections

    p = connections.active()
    if p is None:
        return {"name": None, "cluster": None}
    return {"name": p.name, "cluster": f"{p.host}:{p.port}".lower()}


def _config() -> tuple[bool, dict[str, Any]]:
    """(active, configuration) of the Query_completion trace now; raises when it can't be read."""
    from .apps.query_history import trace_status

    st = trace_status()
    if st.get("error"):
        raise RuntimeError(f"Couldn't read the event trace's settings: {st['error']}")
    active = [n["config"] for n in st.get("nodes", []) if n.get("active")]
    return bool(active), dict(active[0]) if active else {}


def _on(value: Any) -> bool:
    return str(value).strip().lower() in ("on", "1", "true", "yes")


def is_full(active: bool, config: dict[str, Any]) -> bool:
    """The trace already keeps every run with its text."""
    try:
        threshold = int(str(config.get("Duration_threshold_ms", "-1")).strip())
    except ValueError:
        return False
    return active and threshold == 0 and _on(config.get("Query_text"))


def _option(key: str, value: Any) -> str | None:
    """``key = value`` for CREATE EVENT TRACE, only for known options and plain values (never raw text)."""
    if key not in OPTIONS or value is None:
        return None
    # MV_TRACE_EVENTS_STATUS reports switches as 1 / 0 (Zeus, 9.0: "Query_text": 1); written back as on / off.
    switch = not key.endswith("_ms")
    if isinstance(value, bool):
        return f"{key} = {'on' if value else 'off'}"
    if isinstance(value, (int, float)):
        if switch:
            return f"{key} = {'on' if value else 'off'}" if value in (0, 1) else None
        return f"{key} = {int(value)}"
    text = str(value).strip()
    if re.fullmatch(r"\d+", text):
        if switch:
            return f"{key} = {'on' if int(text) else 'off'}" if int(text) in (0, 1) else None
        return f"{key} = {int(text)}"
    if re.fullmatch(r"[A-Za-z]+", text):
        return f"{key} = {text.lower()}"
    return None


def create_sql(config: dict[str, Any]) -> str:
    opts = [o for o in (_option(k, config.get(k)) for k in OPTIONS) if o]
    return "CREATE EVENT TRACE Query_completion" + (f" WITH ({', '.join(opts)})" if opts else "")


def _restorable(config: dict[str, Any]) -> str | None:
    """Why ``config`` can't be put back exactly (None: it can)."""
    for k, v in config.items():
        if k not in OPTIONS:
            return f"the trace has a setting this Studio doesn't know ({k})"
        if _option(k, v) is None and v is not None:
            return f"the trace's {k} has a value this Studio can't write back ({str(v)[:40]})"
    return None


def _read_note() -> dict[str, Any] | None:
    try:
        note = json.loads(_file().read_text(encoding="utf-8"))
        return note if isinstance(note, dict) else None
    except (OSError, ValueError):
        return None


def _alive(note: dict[str, Any]) -> bool:
    """The note's run is still going in another process (or here)."""
    if note.get("id") in _mine:
        return True
    if note.get("pid") == os.getpid():
        return False  # this process noted it and no longer runs it (e.g. after a restart with the same pid: rare)
    return time.time() < float(note.get("until") or 0) + GRACE_S


@dataclass
class Change:
    """What ``begin`` did: ``changed`` False when the trace already traced every query (or couldn't be changed)."""
    id: str | None
    changed: bool
    note: str


def begin(owner: str, seconds: float) -> Change:
    """Trace every run with its text for about ``seconds``. Never raises for "can't": returns a Change saying why."""
    with _lock:
        problem = recover()
        pending = _read_note()
        try:
            active, config = _config()
        except Exception as exc:  # noqa: BLE001 - typically no permission
            return Change(None, False, f"Not tracing every query: {str(exc)[:200]}. Needs the ALTER EVENT TRACE permission.")
        if pending is not None:
            if _alive(pending) and is_full(active, config) and _cluster()["cluster"] == pending.get("cluster"):
                return Change(None, False, f"Every query was already traced with its text, by another run ({pending.get('owner')}"
                                           f" since {pending.get('at') or '?'}); that run sets the trace back when it ends, so "
                                           "runs after that aren't all traced.")
            return Change(None, False, f"Not tracing every query: {problem or _pending_text(pending)}")
        if is_full(active, config):
            return Change(None, False, "Every query was already traced with its text (the event trace was at 0 ms before "
                                       "this started), so the trace was left as it was.")
        why = _restorable(config) if active else None
        if why:
            return Change(None, False, f"Not tracing every query: {why}, so it couldn't be set back exactly.")
        cluster = _cluster()
        cid = f"{owner}-{os.getpid()}-{int(time.time() * 1000)}"
        note = {"id": cid, "owner": owner, "pid": os.getpid(), "cluster": cluster["cluster"], "connection": cluster["name"],
                "active": active, "config": {k: config[k] for k in OPTIONS if k in config},
                "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "until": time.time() + seconds}
        fileio.write_json(_file(), note)  # first: a crash from here on is set back by the next recover
        _mine.add(cid)
        log.info("trace: %s sets the event trace to 0 ms on %s (was %s)", owner, cluster["cluster"],
                 create_sql(note["config"]) if active else "off")
        try:
            if active:
                _q("DROP EVENT TRACE Query_completion")
            _q(FULL_SQL)
        except Exception as exc:
            _mine.discard(cid)
            _put_back(note)
            raise RuntimeError(f"Couldn't trace every query: {str(exc)[:300]}") from exc
        return Change(cid, True, "Every query was traced during this run (Query_completion, Duration_threshold_ms = 0) "
                                 "and the trace was set back afterwards.")


def end(change: Change | None) -> str | None:
    """Set the trace back after ``begin``. None when done (or nothing to do), else the reason (the note stays)."""
    if change is None or not change.changed:
        return None
    with _lock:
        _mine.discard(change.id or "")
        note = _read_note()
        if note is None or note.get("id") != change.id:
            return None  # set back already (recover elsewhere) or never noted
        return _put_back(note)


def _put_back(note: dict[str, Any]) -> str | None:
    cluster = _cluster()
    if note.get("cluster") and cluster["cluster"] != note["cluster"]:
        return (f"the trace was changed on {note.get('connection') or note['cluster']}, and the active connection is "
                f"{cluster['name'] or 'none'}: switch back to it to set the trace back")
    try:
        active, config = _config()
        if active and not is_full(active, config):
            # Not the trace we created any more: someone set it since. Theirs now – drop the note.
            _file().unlink(missing_ok=True)
            log.info("trace: not set back, it was changed meanwhile (%s)", create_sql(config))
            return None
        if active:
            _q("DROP EVENT TRACE Query_completion")
        if note.get("active"):
            _q(create_sql(note.get("config") or {}))
    except Exception as exc:  # noqa: BLE001 - reported; the note stays for the next try
        log.error("trace: couldn't set the event trace back: %s", exc)
        return str(exc)[:300]
    _file().unlink(missing_ok=True)
    log.info("trace: set back (%s)", create_sql(note.get("config") or {}) if note.get("active") else "off")
    return None


def _pending_text(note: dict[str, Any]) -> str:
    where = note.get("connection") or note.get("cluster") or "a cluster"
    if _alive(note):
        return f"another run ({note.get('owner')}) traces every query on {where} until it ends"
    return f"the event trace on {where} from an earlier run isn't set back yet"


def recover() -> str | None:
    """Set back a change whose run is gone (the Studio stopped mid-run). None when nothing is left to do, else why
    not (another run still going, another cluster active, an error). Never touches a run still going."""
    with _lock:
        for legacy in _legacy_files():
            if legacy.exists() and not _file().exists():
                _adopt(legacy)
        note = _read_note()
        if note is None:
            return None
        if _alive(note):
            return _pending_text(note)
        return _put_back(note)


def _adopt(path) -> None:
    """A note written before the guard: as a note of a run that's gone, on the cluster active now (as before)."""
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        path.unlink(missing_ok=True)
        return
    if "existed" in old:  # the workload's format: CONFIGURATION as JSON text
        cfg = old.get("configuration")
        cfg = json.loads(cfg) if isinstance(cfg, str) else dict(cfg or {})
        old = {"active": bool(old.get("existed")), "config": cfg}
    note = {"id": "legacy", "owner": "earlier version", "pid": None, "cluster": None, "connection": None,
            "active": bool(old.get("active")), "config": old.get("config") or {}, "until": 0}
    fileio.write_json(_file(), note)
    path.unlink(missing_ok=True)


def pending() -> dict[str, Any] | None:
    """The note of a change not set back yet (for the app: what, where, the SQL that sets it back)."""
    note = _read_note()
    if note is None:
        return None
    return {**note, "running": _alive(note),
            "sql": create_sql(note.get("config") or {}) if note.get("active") else "DROP EVENT TRACE Query_completion"}
