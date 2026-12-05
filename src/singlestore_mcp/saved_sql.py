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
import re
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

# The plan cache on the aggregators: counters only before and after (Zeus, 1,550 plans: 0.3 s; with the query text
# 2-4 s, which would hold up every captured SAS run), the text only of plans run in the period (~0.5 s).
_PLAN_SQL = (
    "SELECT p.NODE_ID, p.PLAN_ID, p.COMMITS + p.ROLLBACKS AS RUNS, p.ROLLBACKS, p.EXECUTION_TIME"
    " FROM information_schema.MV_PLANCACHE p"
    " JOIN information_schema.MV_NODES n ON n.ID = p.NODE_ID WHERE n.TYPE <> 'LEAF'"
)
_PLAN_TEXT_SQL = (
    "SELECT p.NODE_ID, p.PLAN_ID, p.DATABASE_NAME, p.QUERY_TEXT FROM information_schema.MV_PLANCACHE p"
    " JOIN information_schema.MV_NODES n ON n.ID = p.NODE_ID WHERE n.TYPE <> 'LEAF'"
    " AND p.LAST_EXECUTED >= %s - INTERVAL 2 SECOND"
)
_CLOCK_SQL = "SELECT NOW(6) AS now"
# SingleStore's own distributed parts of a query (e.g. of the plan cache read itself), and the capture's clock (the
# plan cache keeps the text without the marker comment): not statements anyone else sent.
_INTERNAL = ("SELECT SQL_NO_LOGGING", "SELECT WITH(binary_serialization", _CLOCK_SQL)
_PROC_SQL = (
    "SELECT ID, USER, DB, INFO FROM information_schema.MV_PROCESSLIST"
    " WHERE COMMAND <> 'Sleep' AND USER <> 'distributed' AND INFO IS NOT NULL"
)
_EVENTS_SQL = (
    # (Aliases quoted: SQL is a reserved word in SingleStore – "AS sql" is a syntax error.)
    "SELECT TIME, DETAILS::%%duration_ms AS `ms`, DETAILS::$user_name AS `user`, DETAILS::$context_database AS `db`,"
    " DETAILS::%%success AS `ok`, DETAILS::$error_code AS `error_code`, DETAILS::$query_text AS `sql`"
    " FROM information_schema.MV_TRACE_EVENTS WHERE EVENT_TYPE = 'Query_completion' AND TIME >= %s"
    " ORDER BY TIME LIMIT %s"
)


def _plans() -> dict[tuple[int, int], dict[str, Any]]:
    return {(int(r["NODE_ID"]), int(r["PLAN_ID"])): r for r in _q(_PLAN_SQL)}


def _plan_texts(since: Any) -> dict[tuple[int, int], dict[str, Any]]:
    return {(int(r["NODE_ID"]), int(r["PLAN_ID"])): r for r in _q(_PLAN_TEXT_SQL, (since,))}


class Window:
    """What ran on the cluster between ``begin`` and ``end``: the plan cache before and after, the process list
    sampled in between (its own thread, or the caller's ``sample`` calls), the trace's runs from ``begin`` on.
    A test capture uses one; so does a SAS run in the SQL Editor (``sas_query`` with ``capture``)."""

    def __init__(self) -> None:
        self.seen: dict[str, dict[str, Any]] = {}
        self.t0: Any = None
        self.before: dict[tuple[int, int], dict[str, Any]] = {}
        self.started = time.time()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def begin(self, sample_in_background: bool = False) -> None:
        # The clock and the plan cache at the same moment (two round trips at once over a ~120 ms link).
        from .db import db

        now, self.before = db.parallel(lambda: _q(_CLOCK_SQL)[0]["now"], _plans)
        self.t0 = now
        self.started = time.time()
        if sample_in_background:
            self._thread = threading.Thread(target=self._sampler, name="s2-capture-sample", daemon=True)
            self._thread.start()

    def _sampler(self) -> None:
        while not self._stop.wait(SAMPLE_EVERY_S):
            self.sample()

    def sample(self) -> None:
        try:
            rows = _q(_PROC_SQL)
        except Exception as exc:  # noqa: BLE001 - one missed sample doesn't end the capture
            log.info("capture: a process list sample failed: %s", exc)
            return
        for r in rows:
            sql = r["INFO"] or ""
            if MARKER in sql:
                continue
            k = f"{r['DB'] or ''}\n{sql[:2000]}"
            s = self.seen.get(k)
            if s is None:
                self.seen[k] = {"sql": sql[:MAX_SQL], "database": r["DB"] or None, "user": r["USER"], "times": 1}
            else:
                s["times"] += 1

    def end(self) -> dict[str, Any]:
        """Stop sampling; read the plan cache and the trace's runs; return statements, runs and what was seen."""
        from .db import db

        self._stop.set()
        if self._thread is not None:
            self._thread.join(SAMPLE_EVERY_S + 30)
        ended = time.time()
        after, texts, events = db.parallel(_plans, lambda: _plan_texts(self.t0),
                                           lambda: _q(_EVENTS_SQL, (self.t0, MAX_RUNS)))
        ran = [k for k, r in after.items() if int(r["RUNS"] or 0) > int((self.before.get(k) or {}).get("RUNS") or 0)]
        if any(k not in texts for k in ran):  # ran while the text was read (it was read alongside): once more
            texts.update(_plan_texts(self.t0))
        for k, r in after.items():
            t = texts.get(k)
            if t is not None:
                r.update(DATABASE_NAME=t["DATABASE_NAME"], QUERY_TEXT=t["QUERY_TEXT"])
        return {**summarize(self.before, after, events, list(self.seen.values())),
                "seconds": round(ended - self.started, 1), "runs_limited": len(events) >= MAX_RUNS}


def summarize(before: dict, after: dict, events: list[dict[str, Any]], seen_list: list[dict[str, Any]]) -> dict[str, Any]:
    """Statements (plan cache runs after minus before, per aggregator, summed by statement; a plan compiled meanwhile
    counts all its runs; the trace's and the process list's full text added), the trace's runs and what was seen."""
    stmts: dict[str, dict[str, Any]] = {}
    for k, r in after.items():
        b = before.get(k)
        runs = int(r["RUNS"] or 0) - (int(b["RUNS"] or 0) if b else 0)
        if runs <= 0:
            continue
        ms = float(r["EXECUTION_TIME"] or 0) - (float(b["EXECUTION_TIME"] or 0) if b else 0)
        failed = int(r["ROLLBACKS"] or 0) - (int(b["ROLLBACKS"] or 0) if b else 0)
        if "QUERY_TEXT" not in r:  # ran, but its text wasn't read (evicted, or re-planned meanwhile)
            r = {**r, "QUERY_TEXT": f"(plan {r['PLAN_ID']} on node {r['NODE_ID']}: its text is no longer in the plan cache)",
                 "DATABASE_NAME": None}
        sql, database = r["QUERY_TEXT"] or "", r["DATABASE_NAME"] or None
        if MARKER in sql or sql.startswith(_INTERNAL):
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
    for s in seen_list:
        s = dict(s)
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
    return {"statements": sorted(stmts.values(), key=lambda s: -s["total_ms"]), "runs": runs_out, "seen": seen}


# Captures of SAS runs (the SQL Editor's SingleStore tab), kept a while so "Save as test" can store one.
_windows: dict[str, dict[str, Any]] = {}
_MAX_WINDOWS = 20


def keep_window(result: dict[str, Any], name: str, source: str) -> str:
    """Keep a SAS run's capture for "Save as test"; returns its id."""
    wid = uuid.uuid4().hex[:12]
    with _lock:
        _windows[wid] = {**result, "name": name[:80], "source": source,
                         "started": datetime.datetime.fromtimestamp(time.time() - float(result.get("seconds") or 0))
                         .astimezone().isoformat(timespec="seconds")}
        while len(_windows) > _MAX_WINDOWS:
            _windows.pop(next(iter(_windows)))
    return wid


def store_window(wid: str, name: str = "") -> dict[str, Any]:
    """Store a kept capture as a test (Query History → Saved). Returns its summary."""
    with _lock:
        w = _windows.get(wid)
    if w is None:
        raise ValueError("That capture is no longer kept (the Studio restarted, or 20 newer runs since): run it again")
    t = {"id": uuid.uuid4().hex[:12], "name": (name or w["name"]).strip()[:80] or "SAS run", "started": w["started"],
         "seconds": round(float(w.get("seconds") or 0)), "full_text": False, "statements": w["statements"],
         "runs": w["runs"], "seen": w["seen"], "runs_limited": w.get("runs_limited", False), "trace_restore_error": None,
         "notes": [f"Captured around a SAS run in the SQL Editor ({w['source']}): every statement the cluster ran "
                   "meanwhile, also other sessions'."]}
    _store_test(t)
    return _summary(t)


_PLACEHOLDER = re.compile(r"(?<![\w'\"`])[@^](?![\w'\"`])")


def workload_statements(test_id: str) -> dict[str, Any]:
    """A test as workload statements: each read the cluster ran during it, at the rate it ran (runs per minute over
    the test's length), with full text (values) where the test saw one. Left out, with the reason: the Studio's own
    statements, writes (a workload that writes is set up in the Workload view) and statements only known by the
    plan cache's text (^ / @ instead of values: nothing to run)."""
    from . import compare

    t = test(test_id)
    if t is None:
        raise ValueError("No such test")
    seconds = max(1.0, float(t.get("seconds") or 0))
    out, skipped = [], []
    for s in t.get("statements") or []:
        sql = (s.get("example") or s.get("sql") or "").strip()
        why = ("the Studio's own query" if s.get("own")
               else "only the plan cache's text (^ / @ for the values): no run of it was seen with its values"
               if _PLACEHOLDER.search(history_store.strip_comments(sql))
               else "it writes: add it in the Workload view with Allow writes" if not compare.read_only(sql) else None)
        if why:
            skipped.append({"sql": sql[:300], "reason": why})
            continue
        per_minute = round(max(0.1, int(s.get("runs") or 1) * 60 / seconds), 2)
        name = re.sub(r"\s+", " ", history_store.strip_comments(sql))[:40]
        out.append({"name": f"{len(out) + 1}. {name}", "sql": sql, "per_minute": per_minute, "database": s.get("database"),
                    "enabled": True})
    return {"statements": out, "skipped": skipped, "name": f"Test {t['name']}"[:60]}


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
        self.window = Window()
        self.thread = threading.Thread(target=self._run, name="s2-capture", daemon=True)

    @property
    def seen(self) -> dict[str, dict[str, Any]]:
        return self.window.seen

    def status(self) -> dict[str, Any]:
        left = max(0, round(self.seconds - (time.time() - self.started)))
        return {"id": self.id, "name": self.name, "state": self.state, "seconds": self.seconds, "left_s": left,
                "full_text": self.full_text, "seen": len(self.seen), "error": self.error}

    def _run(self) -> None:
        change: trace_guard.Change | None = None
        try:
            if self.full_text:
                change = trace_guard.begin("test capture", self.seconds + 30)
                if not change.changed and change.note.startswith("Not tracing"):
                    raise RuntimeError(change.note)
            self.window.begin()
            self.state = "capturing"
            self.started = time.time()
            log.info("capture %s: started (%d s, full text %s)", self.id, self.seconds, self.full_text)
            while not self.stop.wait(SAMPLE_EVERY_S) and time.time() - self.started < self.seconds:
                self.window.sample()
            self.state = "finishing"
            got = self.window.end()  # the trace's runs are read before it's set back
            restored = trace_guard.end(change)
            change, done = None, change
            _store_test(self._result(got, done, restored))
            self.state = "done"
        except Exception as exc:  # noqa: BLE001 - shown in the app
            self.error = str(exc)[:500]
            self.state = "failed"
            log.error("capture %s failed: %s", self.id, exc)
            restored = trace_guard.end(change)
            if restored:
                self.error += f" (the event trace wasn't set back: {restored})"

    def _result(self, got: dict[str, Any], change: trace_guard.Change | None, restored: str | None) -> dict[str, Any]:
        notes = []
        if change is not None and change.changed:
            notes.append("Full text: the event trace traced every run during the test"
                         + (" and was set back afterwards." if not restored else f", but couldn't be set back: {restored}"))
        elif change is not None:
            notes.append(f"Full text: {change.note}")
        return {
            "id": self.id, "name": self.name, "started": datetime.datetime.fromtimestamp(self.started).astimezone().isoformat(timespec="seconds"),
            "seconds": round(got["seconds"]), "full_text": self.full_text,
            "statements": got["statements"], "runs": got["runs"], "seen": got["seen"], "notes": notes,
            "trace_restore_error": restored, "runs_limited": got["runs_limited"],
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
