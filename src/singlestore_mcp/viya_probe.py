"""SAS Viya probe: does SAS Viya answer real work? A background check next to the cluster alerts.

Every interval (Settings → Monitoring, default 5 minutes, off until turned on) it does a small piece of work with
the active SAS Viya connection's sign-in and checks the answer:

- ``auth``     a valid access token (refreshed when needed);
- ``compute``  its own Compute session: a DATA step and PROC SQL, the computed sum found in the log (steps: start
               session, session ready = the first submit call, which waits for the new session, run code, check log);
- ``cas``      the CAS server's state, its own CAS session, ``serverStatus``, a 1000-row session table counted;
- ``report``   one Visual Analytics report object rendered as SVG and its data read (only with a report id set).

The probe uses sessions of its own (named ``viya-probe``, deleted when it is done, also after a failure), never the
SQL Editor's kept sessions. Each result is a status (``ok`` / ``fail`` / ``skipped``), the seconds it took, a message
and the seconds per step. Results are kept in ``probe.db`` (SQLite, the Studio's data folder) for the statistics per
day, week and month in the Alerts view; a failing probe is an alert (kind ``viya_probe``) that ends when it passes.

The server version: the probe runs in each user's Studio with that user's sign-in, so it stops with the Studio's
idle stop. The collector has no SAS Viya identity of its own.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.parse
from typing import Any

from . import sas_rest, sas_viya
from .paths import data_dir
from .sqlite_files import connect as _open_sqlite

PROBES = ("compute", "cas", "report")
OK, FAIL, SKIPPED = "ok", "fail", "skipped"
KEEP_DAYS = 400
RECENT_RUNS = 20
RANGES = (("24h", "Last day", 86400), ("7d", "Last week", 7 * 86400), ("30d", "Last month", 30 * 86400),
          ("90d", "Last 3 months", 90 * 86400))
# The charts' time buckets per period: 15 minutes for a day, 2 hours for a week, 8 hours for a month, a day for 3 months.
BUCKET_S = {"24h": 900, "7d": 7200, "30d": 28800, "90d": 86400}
FAILURES_SHOWN = 50
LIMITS_S = {"compute": 180.0, "cas": 60.0, "report": 90.0}
HTTP_TIMEOUT_S = 30.0
REPORT_MIN_BYTES = 500

# The marker in the log is the *resolved* value, so the echo of the source line can never be mistaken for it.
COMPUTE_CODE = [
    "data work.probe; do i = 1 to 1000; output; end; run;",
    "proc sql noprint; select sum(i) into :probe_total trimmed from work.probe; quit;",
    "%put PROBE_RESULT=&probe_total;",
]
COMPUTE_MARKER = "PROBE_RESULT=500500"
CAS_TABLE = "_viya_probe"
CAS_ROWS = 1000

_lock = threading.Lock()
_run_lock = threading.Lock()
_schema_ready: set[str] = set()
_status: dict[str, Any] = {"running": False, "last_run": None, "last_error": None, "runs": 0}
_thread: threading.Thread | None = None
_stop = threading.Event()
_wake = threading.Event()


class ProbeError(Exception):
    """A probe step failed; the message says which and why (never a secret)."""


# ------------------------------------------------------------------ settings

def config() -> dict[str, Any]:
    """The probe's settings (Settings → Monitoring) and the active SAS Viya connection it runs against."""
    from . import settings_store

    try:
        viya = sas_viya.settings()
    except Exception:  # noqa: BLE001 - an unreadable sas.json: not set up
        viya = {}
    url = str(viya.get("url") or "")
    return {
        "enabled": bool(settings_store.get("monitoring.viya_probe_enabled")),
        "interval_s": int(settings_store.get("monitoring.viya_probe_interval_s")),
        "report_id": str(settings_store.get("monitoring.viya_probe_report_id") or "").strip(),
        "report_object": str(settings_store.get("monitoring.viya_probe_report_object") or "").strip(),
        "url": url,
        "source": urllib.parse.urlsplit(url).netloc or "",
        "compute_context": viya.get("compute_context") or "SAS Studio compute context",
        "cas_server": viya.get("cas_server") or "cas-shared-default",
    }


# ------------------------------------------------------------------ the probes

class _Clock:
    """Times the steps of one probe and enforces the probe's overall time limit."""

    def __init__(self, limit: float) -> None:
        self.start = time.monotonic()
        self.limit = limit
        self.steps: dict[str, float] = {}

    def elapsed(self) -> float:
        return time.monotonic() - self.start

    def left(self) -> float:
        return self.limit - self.elapsed()

    def step(self, name: str, fn: Any) -> Any:
        if self.left() <= 0:
            raise ProbeError(f"time limit of {self.limit:.0f} s reached before step '{name}'")
        t0 = time.monotonic()
        try:
            return fn()
        finally:
            self.steps[name] = round(time.monotonic() - t0, 3)


def _short(text: Any, limit: int = 240) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _call(cfg: dict[str, Any], clock: _Clock | None, method: str, path: str, what: str, *, params: dict[str, Any] | None = None,
          expected: tuple[int, ...] = (200, 201), timeout: float = HTTP_TIMEOUT_S, **kw: Any) -> Any:
    """One request to Viya with the probe's time limits; the parsed body, or ProbeError naming the step."""
    url = cfg["url"] + path + ("?" + urllib.parse.urlencode(params) if params else "")
    if clock is not None:
        timeout = max(1.0, min(timeout, clock.left()))
    status, body, _ = sas_rest.request(method, url, timeout=timeout, **kw)
    if status not in expected:
        msg = body.get("message") if isinstance(body, dict) else body
        raise ProbeError(f"{what}: HTTP {status} {_short(msg or '', 200)}".rstrip())
    return body


def _delete(cfg: dict[str, Any], clock: _Clock, path: str) -> None:
    t0 = time.monotonic()
    try:
        sas_rest.request("DELETE", cfg["url"] + path, timeout=HTTP_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - never fails the probe; Viya's idle timeout ends the session
        pass
    clock.steps["delete_session"] = round(time.monotonic() - t0, 3)


def probe_compute(cfg: dict[str, Any], clock: _Clock) -> str:
    name = cfg["compute_context"]

    def find_context() -> str:
        quoted = name.replace("\\", "\\\\").replace('"', '\\"')
        body = _call(cfg, clock, "GET", "/compute/contexts", "list compute contexts", params={"filter": f'eq(name,"{quoted}")'})
        ids = [i["id"] for i in (body or {}).get("items", []) if i.get("name") == name]
        if not ids:
            raise ProbeError(f"compute context not found: {name}")
        return ids[0]

    context_id = clock.step("find_context", find_context)
    sid = None
    try:
        sid = clock.step("start_session", lambda: _call(
            cfg, clock, "POST", f"/compute/contexts/{context_id}/sessions", "start compute session",
            body={"name": "viya-probe", "description": "Probe test, safe to delete"}, timeout=LIMITS_S["compute"])["id"])

        # The submit call of the first job in a new session waits until the session takes work (about 5 s on a
        # session that "start session" returned a moment ago; 0.2 s for a second job), so it is a step of its own:
        # "run_code" is then the SAS code alone.
        job = clock.step("session_ready", lambda: _call(
            cfg, clock, "POST", f"/compute/sessions/{sid}/jobs", "submit SAS code", body={"code": COMPUTE_CODE})["id"])

        def run_code() -> str:
            state = "pending"
            while state in ("pending", "running", ""):
                if clock.left() <= 0:
                    raise ProbeError(f"SAS code still {state} after {clock.limit:.0f} s")
                state = str(_call(cfg, clock, "GET", f"/compute/sessions/{sid}/jobs/{job}/state", "read job state",
                                  params={"wait": 5}, accept="text/plain")).strip().lower()
                if state in ("pending", "running", ""):
                    time.sleep(0.5)
            if state not in ("completed", "warning"):
                raise ProbeError(f"SAS code ended in state '{state}'")
            return job

        job_id = clock.step("run_code", run_code)

        def check_log() -> None:
            body = _call(cfg, clock, "GET", f"/compute/sessions/{sid}/jobs/{job_id}/log", "read job log", params={"limit": 1000})
            lines = [str(i.get("line", "")) for i in (body or {}).get("items", [])]
            if not any(COMPUTE_MARKER in line for line in lines):
                errors = [ln for ln in lines if ln.startswith("ERROR")]
                raise ProbeError(f"'{COMPUTE_MARKER}' not found in the SAS log"
                                 + (f"; first error: {_short(errors[0], 150)}" if errors else ""))

        clock.step("check_log", check_log)
    finally:
        if sid:
            _delete(cfg, clock, f"/compute/sessions/{sid}")
    return f"SAS code ran in context '{name}'"


def _cas_action(cfg: dict[str, Any], clock: _Clock, root: str, sid: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
    body = _call(cfg, clock, "POST", f"{root}/cas/sessions/{sid}/actions/{action}", f"CAS action {action}", body=params)
    body = body if isinstance(body, dict) else {}
    d = body.get("disposition") or {}
    if d.get("statusCode", 0) != 0 or str(d.get("severity", "Normal")).lower() == "error":
        logs = "; ".join(str(e.get("message", "")) for e in body.get("logEntries") or [] if e.get("level") == "error")
        raise ProbeError(_short(f"CAS action {action} failed: {d.get('formattedStatus') or d.get('reason') or ''} {logs}"))
    return body.get("results") or {}


def probe_cas(cfg: dict[str, Any], clock: _Clock) -> str:
    server = urllib.parse.quote(cfg["cas_server"], safe="")
    root = f"/{server}-http"

    def server_state() -> None:
        state = str(_call(cfg, clock, "GET", f"/casManagement/servers/{server}/state", "read CAS server state",
                          accept="text/plain")).strip().strip('"').lower()
        if state != "running":
            raise ProbeError(f"CAS server {cfg['cas_server']} is '{state}', not running")

    clock.step("server_state", server_state)
    sid = None
    try:
        def start_session() -> str:
            body = _call(cfg, clock, "POST", f"{root}/cas/sessions", "start CAS session", body={})
            if not isinstance(body, dict) or not body.get("session"):
                raise ProbeError("start CAS session: no session id came back")
            return body["session"]

        sid = clock.step("start_session", start_session)

        def server_status() -> int:
            nodes = (_cas_action(cfg, clock, root, sid, "builtins.serverStatus", {}).get("nodestatus") or {}).get("rows") or []
            if not nodes:
                raise ProbeError("serverStatus listed no CAS nodes")
            return len(nodes)

        nodes = clock.step("server_status", server_status)

        def data_step() -> None:
            code = f"data {CAS_TABLE}; do i = 1 to {CAS_ROWS}; output; end; run;"
            _cas_action(cfg, clock, root, sid, "dataStep.runCode", {"code": code, "single": "yes"})
            n = _cas_action(cfg, clock, root, sid, "simple.numRows", {"table": {"name": CAS_TABLE}}).get("numrows")
            if n != CAS_ROWS:
                raise ProbeError(f"CAS table has {n} rows, expected {CAS_ROWS}")

        clock.step("run_data_step", data_step)
    finally:
        if sid:
            _delete(cfg, clock, f"{root}/cas/sessions/{sid}")
    return f"CAS server {cfg['cas_server']} answered ({nodes} node{'s' if nodes != 1 else ''}) and ran a DATA step"


def probe_report(cfg: dict[str, Any], clock: _Clock) -> str:
    report = urllib.parse.quote(cfg["report_id"], safe="")
    obj = cfg["report_object"]

    def render() -> int:
        params = {"size": "800px,600px", **({"reportObject": obj} if obj else {})}
        body = _call(cfg, clock, "GET", f"/visualAnalytics/reports/{report}/svg", "render report", params=params,
                     accept="image/svg+xml", timeout=LIMITS_S["report"], raw=True)
        data = body if isinstance(body, bytes) else str(body).encode()
        if b"<svg" not in data[:2000]:
            raise ProbeError("the report did not come back as an SVG image")
        if len(data) < REPORT_MIN_BYTES:
            raise ProbeError(f"the rendered report is only {len(data)} bytes (expected at least {REPORT_MIN_BYTES})")
        return len(data)

    size = clock.step("render_svg", render)
    message = f"report rendered ({size:,} bytes)"
    if obj:
        def read_data() -> int:
            text = _call(cfg, clock, "GET", f"/visualAnalytics/reports/{report}/csv", f"read data of object {obj}",
                         params={"reportObject": obj}, accept="text/csv", timeout=LIMITS_S["report"])
            lines = [ln for ln in str(text).splitlines() if ln.strip()]
            if len(lines) < 2:
                raise ProbeError(f"object {obj} returned no data rows")
            return len(lines) - 1

        message += f", object {obj} returned {clock.step('read_object_data', read_data)} data rows"
    return message


_FN = {"compute": probe_compute, "cas": probe_cas, "report": probe_report}


def _describe(exc: BaseException) -> str:
    if isinstance(exc, sas_viya.NeedsSignIn):
        return f"not signed in to SAS Viya: {_short(exc, 200)}"
    return _short(exc) if isinstance(exc, (ProbeError, sas_rest.SasError)) else f"{type(exc).__name__}: {_short(exc, 200)}"


def run_probes(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The sign-in and every probe once: a list of results, ``auth`` first. Never raises. The report probe is
    left out when no report id is set."""
    cfg = cfg or config()
    names = [p for p in PROBES if p != "report" or cfg["report_id"]]
    t0 = time.monotonic()
    try:
        if not cfg["url"]:
            raise sas_viya.NeedsSignIn("no SAS Viya connection is set up (Connections window)")
        sas_viya.token(120)
    except Exception as exc:  # noqa: BLE001 - every failure is a result
        return [{"name": "auth", "status": FAIL, "seconds": round(time.monotonic() - t0, 3), "message": _describe(exc), "steps": {}},
                *({"name": n, "status": SKIPPED, "seconds": 0.0, "message": "not run: the sign-in failed", "steps": {}} for n in names)]
    out = [{"name": "auth", "status": OK, "seconds": round(time.monotonic() - t0, 3),
            "message": "signed in to SAS Viya (token valid or refreshed)", "steps": {}}]
    for name in names:
        clock = _Clock(LIMITS_S[name])
        try:
            message, status = _FN[name](cfg, clock), OK
        except Exception as exc:  # noqa: BLE001
            message, status = _describe(exc), FAIL
        out.append({"name": name, "status": status, "seconds": round(clock.elapsed(), 3), "message": message, "steps": clock.steps})
    return out


# ------------------------------------------------------------------ the history (probe.db)

def _path() -> str:
    return str(data_dir() / "probe.db")


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or _path()
    conn = _open_sqlite(path)  # WAL + busy timeout: several processes share the file
    conn.row_factory = sqlite3.Row
    with _lock:
        ready = path in _schema_ready
    if not ready:
        conn.execute("CREATE TABLE IF NOT EXISTS probe_runs ("
                     " source TEXT NOT NULL, t REAL NOT NULL, probe TEXT NOT NULL, status TEXT NOT NULL,"
                     " seconds REAL, message TEXT, steps TEXT, PRIMARY KEY (source, t, probe))")
        conn.commit()
        with _lock:
            _schema_ready.add(path)
    return conn


def write(conn: sqlite3.Connection, source: str, t: float, results: list[dict[str, Any]]) -> int:
    conn.executemany(
        "INSERT OR REPLACE INTO probe_runs (source, t, probe, status, seconds, message, steps) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(source, t, r["name"], r["status"], r.get("seconds"), r.get("message"), json.dumps(r.get("steps") or {})) for r in results])
    conn.commit()
    return len(results)


def prune(conn: sqlite3.Connection, now: float, keep_days: int = KEEP_DAYS) -> int:
    n = conn.execute("DELETE FROM probe_runs WHERE t < ?", (now - keep_days * 86400,)).rowcount
    conn.commit()
    return n


def last_run_at(conn: sqlite3.Connection, source: str) -> float | None:
    row = conn.execute("SELECT MAX(t) AS t FROM probe_runs WHERE source = ?", (source,)).fetchone()
    return row["t"] if row else None


def stats(conn: sqlite3.Connection, source: str, now: float) -> dict[str, Any]:
    """Per period and probe: runs, failed runs, availability % and the average / slowest seconds. A skipped probe
    is not a run (the failed sign-in counts once, on ``auth``). Also the average seconds per step of the last day,
    and the latest runs."""
    ranges = []
    for key, label, seconds in RANGES:
        probes: dict[str, Any] = {}
        for r in conn.execute(
                "SELECT probe, COUNT(*) AS runs, SUM(status = 'fail') AS failures, AVG(seconds) AS avg_s, MAX(seconds) AS max_s,"
                " MIN(t) AS first_t FROM probe_runs WHERE source = ? AND t >= ? AND status <> 'skipped' GROUP BY probe",
                (source, now - seconds)):
            runs, failures = int(r["runs"]), int(r["failures"] or 0)
            probes[r["probe"]] = {"runs": runs, "failures": failures, "availability": round(100.0 * (runs - failures) / runs, 3),
                                  "avg_s": round(r["avg_s"] or 0.0, 3), "max_s": round(r["max_s"] or 0.0, 3), "first_t": r["first_t"]}
        ranges.append({"key": key, "label": label, "seconds": seconds, "probes": probes})
    sums: dict[str, dict[str, list[float]]] = {}
    for r in conn.execute("SELECT probe, steps FROM probe_runs WHERE source = ? AND t >= ? AND status = 'ok'", (source, now - 86400)):
        try:
            steps = json.loads(r["steps"] or "{}")
        except ValueError:
            continue
        for step, s in steps.items() if isinstance(steps, dict) else ():
            if isinstance(s, (int, float)):
                acc = sums.setdefault(r["probe"], {}).setdefault(step, [0.0, 0])
                acc[0] += s
                acc[1] += 1
    steps_avg = {p: {k: round(v[0] / v[1], 3) for k, v in d.items()} for p, d in sums.items()}
    recent: list[dict[str, Any]] = []
    for r in conn.execute("SELECT t, probe, status, seconds, message, steps FROM probe_runs WHERE source = ? AND t IN"
                          " (SELECT DISTINCT t FROM probe_runs WHERE source = ? ORDER BY t DESC LIMIT ?) ORDER BY t DESC",
                          (source, source, RECENT_RUNS)):
        if not recent or recent[-1]["t"] != r["t"]:
            recent.append({"t": r["t"], "results": []})
        try:
            steps = json.loads(r["steps"] or "{}")
        except ValueError:
            steps = {}
        recent[-1]["results"].append({"name": r["probe"], "status": r["status"], "seconds": r["seconds"],
                                      "message": r["message"], "steps": steps})
    order = {n: i for i, n in enumerate(("auth", *PROBES))}
    for run in recent:
        run["results"].sort(key=lambda x: order.get(x["name"], 9))
    return {"ranges": ranges, "steps": steps_avg, "recent": recent}


def _percentile(sorted_values: list[float], q: float) -> float | None:
    if not sorted_values:
        return None
    return sorted_values[min(len(sorted_values) - 1, max(0, int(-(-q * len(sorted_values) // 1)) - 1))]  # nearest rank


def report(conn: sqlite3.Connection, source: str, now: float, range_key: str = "24h") -> dict[str, Any]:
    """One period for the charts. Per probe: the runs in equal time buckets (runs, failed runs, average and slowest
    seconds; a bucket with no run says so with ``runs`` 0, which is how the time the probe didn't run shows), the
    median / 95th percentile / slowest seconds, the average seconds per step of the passed runs, and the latest
    failed runs with their message. Skipped probes are not runs."""
    seconds = dict((k, s) for k, _, s in RANGES).get(range_key)
    if seconds is None:
        raise ValueError(f"no such period: {range_key} (one of {', '.join(k for k, _, _ in RANGES)})")
    step = BUCKET_S[range_key]
    t1 = (int(now // step) + 1) * step  # buckets on round clock times, the last one holds now
    n = -(-seconds // step)
    t0 = t1 - n * step
    probes: dict[str, dict[str, Any]] = {}
    failures: list[dict[str, Any]] = []
    for r in conn.execute("SELECT t, probe, status, seconds, message, steps FROM probe_runs"
                          " WHERE source = ? AND t >= ? AND t < ? AND status <> 'skipped' ORDER BY t", (source, t0, t1)):
        p = probes.setdefault(r["probe"], {"buckets": [[0, 0, 0.0, 0.0] for _ in range(n)], "secs": [], "steps": {}})
        s = float(r["seconds"] or 0.0)
        b = p["buckets"][min(n - 1, int((r["t"] - t0) // step))]
        b[0] += 1
        b[2] += s
        b[3] = max(b[3], s)
        p["secs"].append(s)
        if r["status"] == FAIL:
            b[1] += 1
            failures.append({"t": r["t"], "probe": r["probe"], "seconds": r["seconds"], "message": r["message"]})
            continue
        try:
            steps = json.loads(r["steps"] or "{}")
        except ValueError:
            continue
        for name, v in steps.items() if isinstance(steps, dict) else ():
            if isinstance(v, (int, float)):
                acc = p["steps"].setdefault(name, [0.0, 0])
                acc[0] += v
                acc[1] += 1
    out: dict[str, Any] = {}
    for name, p in probes.items():
        secs = sorted(p["secs"])
        runs, failed = len(secs), sum(b[1] for b in p["buckets"])
        out[name] = {
            "runs": runs, "failures": failed, "availability": round(100.0 * (runs - failed) / runs, 3),
            "avg_s": round(sum(secs) / runs, 3), "p50_s": _percentile(secs, 0.5), "p95_s": _percentile(secs, 0.95), "max_s": secs[-1],
            # [runs, failed, average seconds, slowest seconds] per bucket; null seconds where nothing ran
            "buckets": [[b[0], b[1], round(b[2] / b[0], 3) if b[0] else None, round(b[3], 3) if b[0] else None] for b in p["buckets"]],
            "steps": {k: round(v[0] / v[1], 3) for k, v in p["steps"].items()},
        }
    return {"key": range_key, "t0": t0, "t1": t1, "bucket_s": step, "buckets": n, "probes": out,
            "failures": failures[::-1][:FAILURES_SHOWN], "failures_total": len(failures)}


# ------------------------------------------------------------------ one run, and the view's data

def _findings(results: list[dict[str, Any]], source: str) -> list[dict[str, Any]]:
    return [{"key": f"viya-probe-{r['name']}", "kind": "viya_probe", "severity": "critical", "continuing": True,
             "title": f"SAS Viya probe failed: {r['name']}", "detail": f"{source}: {r['message']}"}
            for r in results if r["status"] == FAIL]


def run_once() -> dict[str, Any]:
    """Run the probes now, keep the results and raise / end the alerts. Never raises. One run at a time: a second
    caller waits for the first and then runs its own."""
    with _run_lock:
        cfg = config()
        if not cfg["url"]:
            return {"skipped": "no SAS Viya connection is set up"}
        now = round(time.time(), 3)
        results = run_probes(cfg)
        errors: list[str] = []
        try:
            conn = connect()
            try:
                write(conn, cfg["source"], now, results)
                if _status["runs"] % 50 == 0:
                    prune(conn, now)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - a result that isn't kept is still shown and alerted
            errors.append(f"probe.db: {_short(exc, 200)}")
        try:
            from . import alerts

            alerts.record_external(_findings(results, cfg["source"]), {"viya_probe"})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"alerts: {_short(exc, 200)}")
        _status.update(last_run=now, last_error="; ".join(errors) or None, runs=_status["runs"] + 1)
        return {"t": now, "source": cfg["source"], "results": results, "errors": errors}


def data(range_key: str = "24h") -> dict[str, Any]:
    """Settings, status, statistics per period, the latest runs and the charts' data of one period (``report``) for
    the Alerts view (SQLite only, no Viya call)."""
    if range_key not in BUCKET_S:
        range_key = "24h"
    cfg = config()
    out: dict[str, Any] = {"config": {k: cfg[k] for k in ("enabled", "interval_s", "report_id", "report_object", "source")},
                           "status": dict(_status), "ranges": [], "steps": {}, "recent": []}
    if not cfg["source"]:
        return out
    try:
        conn = connect()
        try:
            now = time.time()
            out.update(stats(conn, cfg["source"], now))
            out["report"] = report(conn, cfg["source"], now, range_key)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = _short(exc, 200)
    return out


# ------------------------------------------------------------------ the background thread

def _ran_lately(cfg: dict[str, Any]) -> bool:
    """Another process with the same data folder (the desktop Studio next to each Claude session's server) probed
    less than ~an interval ago: this one skips its turn."""
    try:
        conn = connect()
        try:
            at = last_run_at(conn, cfg["source"])
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return False
    return at is not None and 0 <= time.time() - at < cfg["interval_s"] * 0.8


def _loop() -> None:
    if _stop.wait(float(os.environ.get("SINGLESTORE_MCP_VIYA_PROBE_DELAY", "30"))):  # let the server start first
        _status["running"] = False
        return
    forced = False
    while not _stop.is_set():
        interval = 300
        try:
            cfg = config()
            interval = cfg["interval_s"]
            if cfg["enabled"] and cfg["url"] and (forced or not _ran_lately(cfg)):
                run_once()
        except Exception as exc:  # noqa: BLE001 - the checker must never take the server down
            _status["last_error"] = f"probe: {_short(exc, 200)}"
        _wake.clear()
        forced = _wake.wait(interval)
    _status["running"] = False


def start() -> bool:
    """Start the background probe (once per process) when Settings → Monitoring → SAS Viya probe is on."""
    global _thread
    from . import settings_store

    if not settings_store.get("monitoring.viya_probe_enabled"):
        return False
    with _lock:
        if _thread and _thread.is_alive():
            return True
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="s2-viya-probe", daemon=True)
        _status["running"] = True
        _thread.start()
    return True


def stop(timeout: float = 5.0) -> None:
    _stop.set()
    _wake.set()
    if _thread:
        _thread.join(timeout)
