"""Saved statements and test captures (the Query History's Saved tab; ★ in the Cluster Monitor and the history).

Saved statements: SQL the user keeps from the Cluster Monitor or the Query History. Each has the statement key the
history groups runs by (``history_store.statement_key``: literals replaced, same database), so a saved statement is
starred on every run of it, also with other values and in the plan cache's parameterized text.

Test captures: every statement that ran on the cluster during a short period, kept as a test of its own:

- the plan cache (MV_PLANCACHE) on the aggregators before and after: every statement that ran, also the fastest,
  with its runs and time in the period (text with the values replaced: ^ strings, @ numbers);
- the process list once a second: full text of what was seen running;
- the trace's runs in the period (MV_TRACE_EVENTS): full text of each run the trace kept.

Optionally ("full text for every run") the Query_completion event trace is set to 0 ms for the test (DROP + CREATE:
there is no ALTER) and set back afterwards, with the settings it had, through ``trace_guard`` (shared with the
workloads' "trace every query": it never stacks two changes, never sets back a run still going or on another
cluster). That needs ALTER EVENT TRACE, and the documentation warns that 0 ms costs the cluster something, so the
period is at most ``FULL_MAX_S``. The test's events are read before the trace is set back.

Stored per user in ``saved_sql.json`` in the data folder (the server version: each user's own folder).
"""

from __future__ import annotations

import datetime
import json
import logging
import threading
import time
import uuid
from typing import Any

from . import fileio, history_store, trace_guard
from .paths import data_dir

log = logging.getLogger(__name__)

MARKER = "/* s2-capture */"
FULL_MAX_S = 300           # full text (trace at 0 ms): at most 5 minutes
PLAIN_MAX_S = 1800         # plan cache + process list only: at most 30 minutes
SAMPLE_EVERY_S = 1.0
MAX_RUNS = 5000            # runs kept per test
MAX_SQL = 20000            # characters kept of one statement
MAX_ITEMS = 2000
MAX_TESTS = 50
_lock = threading.RLock()


def _file():
    return data_dir() / "saved_sql.json"


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _load() -> dict[str, Any]:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("items", [])
            data.setdefault("tests", [])
            return data
    except (OSError, ValueError):
        pass
    return {"items": [], "tests": []}


def _save(data: dict[str, Any]) -> None:
    fileio.write_json(_file(), data)


def key_of(sql: str, database: str | None, parameterized: bool | None = None) -> str:
    """The history's statement key. Plan cache text (with ^ / @ placeholders) is recognised by itself."""
    if parameterized is None:
        parameterized = bool(history_store.PLAN_PARAM.search(history_store.strip_comments(sql or "")))
    return history_store.statement_key(sql, database or None, parameterized=parameterized)


# ------------------------------------------------------------------ saved statements

def keys() -> list[str]:
    with _lock:
        return sorted({i["stmt"] for i in _load()["items"]})


def items() -> list[dict[str, Any]]:
    with _lock:
        return _load()["items"]


def add(sql: str, database: str | None = None, source: str = "", note: str = "",
        stats: dict[str, Any] | None = None) -> dict[str, Any]:
    """Save a statement (again: updates the saved one with this text). Returns the saved item."""
    sql = (sql or "").strip()
    if not sql:
        raise ValueError("No SQL to save")
    database = database or None
    stmt = key_of(sql, database)
    with _lock:
        data = _load()
        item = next((i for i in data["items"] if i["stmt"] == stmt), None)
        if item is None:
            item = {"id": uuid.uuid4().hex[:12], "stmt": stmt, "saved": _now()}
            data["items"].insert(0, item)
            del data["items"][MAX_ITEMS:]
        item.update(sql=sql[:MAX_SQL], database=database, source=source or item.get("source") or "",
                    parameterized=bool(history_store.PLAN_PARAM.search(history_store.strip_comments(sql))))
        if note:
            item["note"] = note[:500]
        if stats:
            item["stats"] = {k: stats[k] for k in ("runs", "avg_ms", "ms", "user", "test") if k in stats}
        _save(data)
        return dict(item)


def remove(item_id: str | None = None, stmt: str | None = None) -> bool:
    with _lock:
        data = _load()
        before = len(data["items"])
        data["items"] = [i for i in data["items"] if i["id"] != item_id and i["stmt"] != stmt]
        if len(data["items"]) == before:
            return False
        _save(data)
        return True


# ------------------------------------------------------------------ tests (summaries; one in full)

def _summary(t: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in t.items() if k not in ("statements", "runs", "seen")} | {
        "statement_count": len(t.get("statements") or []), "run_count": len(t.get("runs") or [])}


def tests() -> list[dict[str, Any]]:
    with _lock:
        return [_summary(t) for t in _load()["tests"]]


def test(test_id: str) -> dict[str, Any] | None:
    with _lock:
        return next((t for t in _load()["tests"] if t["id"] == test_id), None)


def delete_test(test_id: str) -> bool:
    with _lock:
        data = _load()
        before = len(data["tests"])
        data["tests"] = [t for t in data["tests"] if t["id"] != test_id]
        if len(data["tests"]) == before:
            return False
        _save(data)
        return True


def _store_test(t: dict[str, Any]) -> None:
    with _lock:
        data = _load()
        data["tests"] = [x for x in data["tests"] if x["id"] != t["id"]]
        data["tests"].insert(0, t)
        del data["tests"][MAX_TESTS:]
        _save(data)


# ------------------------------------------------------------------ cluster reads

def _q(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    from .db import db

    return db.execute(f"{MARKER} {sql}", params)[1]


# ------------------------------------------------------------------ the capture

_PLAN_SQL = (
    "SELECT p.NODE_ID, p.PLAN_ID, p.DATABASE_NAME, p.QUERY_TEXT, p.COMMITS + p.ROLLBACKS AS RUNS, p.ROLLBACKS,"
    " p.EXECUTION_TIME, p.ROWCOUNT FROM information_schema.MV_PLANCACHE p"
    " JOIN information_schema.MV_NODES n ON n.ID = p.NODE_ID WHERE n.TYPE <> 'LEAF'"
)
_PROC_SQL = (
    "SELECT ID, USER, DB, INFO FROM information_schema.MV_PROCESSLIST"
    " WHERE COMMAND <> 'Sleep' AND USER <> 'distributed' AND INFO IS NOT NULL"
)
_EVENTS_SQL = (
    "SELECT TIME, DETAILS::%%duration_ms AS ms, DETAILS::$user_name AS user, DETAILS::$context_database AS db,"
    " DETAILS::%%success AS ok, DETAILS::$error_code AS error_code, DETAILS::$query_text AS sql"
    " FROM information_schema.MV_TRACE_EVENTS WHERE EVENT_TYPE = 'Query_completion' AND TIME >= %s"
    " ORDER BY TIME LIMIT %s"
)


def _plans() -> dict[tuple[int, int], dict[str, Any]]:
    return {(int(r["NODE_ID"]), int(r["PLAN_ID"])): r for r in _q(_PLAN_SQL)}


class _Capture:
    def __init__(self, name: str, seconds: int, full_text: bool) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.name = name
        self.seconds = seconds
        self.full_text = full_text
        self.started = time.time()
        self.stop = threading.Event()
        self.state = "starting"  # starting -> capturing -> finishing -> done | failed
        self.error: str | None = None
        self.seen: dict[str, dict[str, Any]] = {}
        self.thread = threading.Thread(target=self._run, name="s2-capture", daemon=True)

    def status(self) -> dict[str, Any]:
        left = max(0, round(self.seconds - (time.time() - self.started)))
        return {"id": self.id, "name": self.name, "state": self.state, "seconds": self.seconds, "left_s": left,
                "full_text": self.full_text, "seen": len(self.seen), "error": self.error}

    def _sample(self) -> None:
        for r in _q(_PROC_SQL):
            sql = r["INFO"] or ""
            if MARKER in sql:
                continue
            k = f"{r['DB'] or ''}\n{sql[:2000]}"
            s = self.seen.get(k)
            if s is None:
                self.seen[k] = {"sql": sql[:MAX_SQL], "database": r["DB"] or None, "user": r["USER"], "times": 1}
            else:
                s["times"] += 1

    def _run(self) -> None:
        change: trace_guard.Change | None = None
        try:
            if self.full_text:
                change = trace_guard.begin("test capture", self.seconds + 30)
                if not change.changed and change.note.startswith("Not tracing"):
                    raise RuntimeError(change.note)
            t0 = _q("SELECT NOW(6) AS now")[0]["now"]
            before = _plans()
            self.state = "capturing"
            self.started = time.time()
            log.info("capture %s: started (%d s, full text %s)", self.id, self.seconds, self.full_text)
            while not self.stop.wait(SAMPLE_EVERY_S) and time.time() - self.started < self.seconds:
                try:
                    self._sample()
                except Exception as exc:  # noqa: BLE001 - one missed sample doesn't end the test
                    log.info("capture %s: a process list sample failed: %s", self.id, exc)
            self.state = "finishing"
            ended = time.time()
            after = _plans()
            events = _q(_EVENTS_SQL, (t0, MAX_RUNS))
            restored = trace_guard.end(change)
            change, done = None, change
            _store_test(self._result(before, after, events, ended, done, restored))
            self.state = "done"
        except Exception as exc:  # noqa: BLE001 - shown in the app
            self.error = str(exc)[:500]
            self.state = "failed"
            log.error("capture %s failed: %s", self.id, exc)
            restored = trace_guard.end(change)
            if restored:
                self.error += f" (the event trace wasn't set back: {restored})"

    def _result(self, before: dict, after: dict, events: list[dict[str, Any]], ended: float,
                change: trace_guard.Change | None, restored: str | None) -> dict[str, Any]:
        # Every statement that ran in the period: plan cache runs after minus before, per aggregator, summed by
        # statement. A plan compiled during the test counts all its runs.
        stmts: dict[str, dict[str, Any]] = {}
        for k, r in after.items():
            b = before.get(k)
            runs = int(r["RUNS"] or 0) - (int(b["RUNS"] or 0) if b else 0)
            if runs <= 0:
                continue
            ms = float(r["EXECUTION_TIME"] or 0) - (float(b["EXECUTION_TIME"] or 0) if b else 0)
            failed = int(r["ROLLBACKS"] or 0) - (int(b["ROLLBACKS"] or 0) if b else 0)
            sql, database = r["QUERY_TEXT"] or "", r["DATABASE_NAME"] or None
            if MARKER in sql or sql.startswith("SELECT SQL_NO_LOGGING"):
                continue
            stmt = key_of(sql, database, parameterized=True)
            s = stmts.setdefault(stmt, {"stmt": stmt, "sql": sql[:MAX_SQL], "database": database, "runs": 0, "failed": 0,
                                        "total_ms": 0.0, "own": history_store.is_studio_query(sql, database)})
            s["runs"] += runs
            s["failed"] += max(0, failed)
            s["total_ms"] += max(0.0, ms)
        runs_out = []
        for e in events:
            sql = e["sql"] or ""
            if MARKER in sql:
                continue
            database = e["db"] or None
            stmt = key_of(sql, database, parameterized=False)
            runs_out.append({"at": str(e["TIME"]), "ms": int(e["ms"] or 0), "user": e["user"], "database": database,
                             "ok": e["ok"] is None or bool(e["ok"]), "error_code": e["error_code"], "sql": sql[:MAX_SQL],
                             "stmt": stmt, "own": history_store.is_studio_query(sql, database)})
        seen = []
        for s in self.seen.values():
            s["stmt"] = key_of(s["sql"], s["database"], parameterized=False)
            s["own"] = history_store.is_studio_query(s["sql"], s["database"])
            seen.append(s)
        # Full text of each statement, where the trace or the process list has one.
        for src in (*runs_out, *seen):
            s = stmts.get(src["stmt"])
            if s is None:  # not in the plan cache (not planned, or evicted meanwhile): listed from its runs
                s = stmts[src["stmt"]] = {"stmt": src["stmt"], "sql": src["sql"], "database": src["database"], "runs": 0,
                                          "failed": 0, "total_ms": 0.0, "own": src["own"], "not_in_plancache": True}
            s.setdefault("example", src["sql"])
        for s in stmts.values():
            if s.get("not_in_plancache"):
                mine = [r for r in runs_out if r["stmt"] == s["stmt"]]
                s["runs"] = len(mine) or 1
                s["failed"] = sum(not r["ok"] for r in mine)
                s["total_ms"] = float(sum(r["ms"] for r in mine))
            s["avg_ms"] = round(s["total_ms"] / s["runs"], 2) if s["runs"] else None
            s["total_ms"] = round(s["total_ms"], 1)
        notes = []
        if change is not None and change.changed:
            notes.append("Full text: the event trace traced every run during the test"
                         + (" and was set back afterwards." if not restored else f", but couldn't be set back: {restored}"))
        elif change is not None:
            notes.append(f"Full text: {change.note}")
        return {
            "id": self.id, "name": self.name, "started": datetime.datetime.fromtimestamp(self.started).astimezone().isoformat(timespec="seconds"),
            "seconds": round(ended - self.started), "full_text": self.full_text,
            "statements": sorted(stmts.values(), key=lambda s: -s["total_ms"]),
            "runs": runs_out, "seen": seen, "notes": notes, "trace_restore_error": restored,
            "runs_limited": len(events) >= MAX_RUNS,
        }


_current: _Capture | None = None


def start(name: str, seconds: int, full_text: bool = False) -> dict[str, Any]:
    global _current
    with _lock:
        if _current is not None and _current.state in ("starting", "capturing", "finishing"):
            raise RuntimeError("A test is already running")
        if full_text:
            problem = trace_guard.recover()
            pend = trace_guard.pending()
            if pend is not None and not pend["running"]:
                raise RuntimeError(f"Can't trace every query now: {problem}")
        cap = max(5, min(int(seconds), FULL_MAX_S if full_text else PLAIN_MAX_S))
        _current = _Capture((name or "").strip()[:80] or f"Test {datetime.datetime.now():%Y-%m-%d %H:%M}", cap, full_text)
        _current.thread.start()
        return _current.status()


def stop() -> dict[str, Any] | None:
    cur = _current
    if cur is None:
        return None
    cur.stop.set()
    return cur.status()


def status() -> dict[str, Any] | None:
    cur = _current
    return cur.status() if cur is not None else None


def recover() -> str | None:
    """At start: set the trace back if a run that changed it was cut off (``trace_guard.recover``: never a run still
    going, never on another cluster). None when nothing is left."""
    return trace_guard.recover()


def pending_restore() -> dict[str, Any] | None:
    """A change of the event trace not set back yet (``trace_guard.pending``)."""
    return trace_guard.pending()
