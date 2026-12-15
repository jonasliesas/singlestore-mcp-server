"""The SAS Viya probe offline: its probes against a stand-in Viya, its statistics per period, and its alerts."""

from __future__ import annotations

import json
import re
import time
from typing import Any

import pytest
from fake_viya import FakeViya

from singlestore_mcp import alerts, history_store, sas_viya, settings_store, viya_probe

SVG = "<svg xmlns='http://www.w3.org/2000/svg'>" + "<rect/>" * 100 + "</svg>"


class ProbeViya(FakeViya):
    """FakeViya plus what the probe asks for: the marker in the job log, the CAS server's state, action results,
    and a report that renders. ``broken`` names what fails: ``job``, ``cas_state``, ``rows``, ``blank``, ``nodata``."""

    def __init__(self) -> None:
        super().__init__()
        self.broken: set[str] = set()
        self.actions: list[tuple[str, dict[str, Any]]] = []

    def route_full(self, method: str, path: str, query: str, body: bytes, headers: object) -> tuple:
        js = "application/json"
        if re.fullmatch(r"/compute/sessions/[^/]+/jobs/[^/]+/state", path):
            return 200, "error" if "job" in self.broken else "completed", "text/plain"
        if re.fullmatch(r"/compute/sessions/[^/]+/jobs/[^/]+/log", path):
            return 200, {"items": [{"line": "1    %put PROBE_RESULT=&probe_total;"}, {"line": "PROBE_RESULT=500500"}]}, js
        if path == "/casManagement/servers/cas-shared-default/state":
            return 200, "stopped" if "cas_state" in self.broken else "running", "text/plain"
        m = re.fullmatch(r"/cas-shared-default-http/cas/sessions/([^/]+)/actions/(.+)", path)
        if m and method == "POST" and m.group(1) in self.cas:
            self.actions.append((m.group(2), json.loads(body or b"{}")))
            results: dict[str, Any] = {}
            if m.group(2) == "builtins.serverStatus":
                results = {"nodestatus": {"rows": [["controller", "controller", 1.0, 0, 0]]}}
            if m.group(2) == "simple.numRows":
                results = {"numrows": 8000 if "rows" in self.broken else 1000}
            return 200, {"results": results, "disposition": {"severity": "Normal", "statusCode": 0}}, js
        m = re.fullmatch(r"/cas-shared-default-http/cas/sessions/([^/]+)", path)
        if m and method == "DELETE":
            self.cas.discard(m.group(1))
            return 200, {"session": m.group(1)}, js
        if path == "/visualAnalytics/reports/rep1/svg":
            return 200, "<svg></svg>" if "blank" in self.broken else SVG, "image/svg+xml"
        if path == "/visualAnalytics/reports/rep1/csv":
            return 200, "group,Frequency\n" + ("" if "nodata" in self.broken else "a,1\nb,2\n"), "text/csv"
        return super().route_full(method, path, query, body, headers)


@pytest.fixture
def viya(monkeypatch: pytest.MonkeyPatch, tmp_path):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    fake = ProbeViya()
    s = {"name": "fake", "url": f"http://127.0.0.1:{fake.port}", "compute_context": "SAS Studio compute context",
         "ssl_verify": False, "cas_server": "cas-shared-default"}
    monkeypatch.setattr(sas_viya, "settings", lambda name=None: dict(s))
    monkeypatch.setattr(sas_viya, "token", lambda min_valid=300, name=None: "tok")
    monkeypatch.setattr(alerts, "_state", {})
    monkeypatch.setattr(alerts, "_mtime", None)
    monkeypatch.setattr(history_store, "source_id", lambda: "zeus:3306")
    monkeypatch.setattr(viya_probe, "_schema_ready", set())
    monkeypatch.setattr(viya_probe, "_status", {"running": False, "last_run": None, "last_error": None, "runs": 0})
    yield fake
    fake.close()


def _by_name(results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["name"]: r for r in results}


# ------------------------------------------------------------------ the probes

def test_compute_and_cas_pass_and_delete_their_sessions(viya: ProbeViya) -> None:
    r = _by_name(viya_probe.run_probes())
    assert list(r) == ["auth", "compute", "cas"], "no report id: no report probe"
    assert {x["status"] for x in r.values()} == {"ok"}, r
    assert list(r["compute"]["steps"]) == ["find_context", "start_session", "session_ready", "run_code", "check_log", "delete_session"]
    assert list(r["cas"]["steps"]) == ["server_state", "start_session", "server_status", "run_data_step", "delete_session"]
    assert viya.created == 1 and not viya.compute and not viya.cas, "the probe's own sessions are gone afterwards"
    # one thread, or the DATA step makes 1000 rows per thread
    assert ("dataStep.runCode", {"code": "data _viya_probe; do i = 1 to 1000; output; end; run;", "single": "yes"}) in viya.actions


def test_report_probe_renders_one_object_and_reads_its_data(viya: ProbeViya) -> None:
    settings_store.set_many({"monitoring.viya_probe_report_id": "rep1", "monitoring.viya_probe_report_object": "ve22"})
    r = _by_name(viya_probe.run_probes())["report"]
    assert r["status"] == "ok" and "object ve22 returned 2 data rows" in r["message"]
    assert list(r["steps"]) == ["render_svg", "read_object_data"]


@pytest.mark.parametrize(("broken", "probe", "says"), [
    ("job", "compute", "SAS code ended in state 'error'"),
    ("cas_state", "cas", "is 'stopped', not running"),
    ("rows", "cas", "CAS table has 8000 rows, expected 1000"),
    ("blank", "report", "is only 11 bytes"),
    ("nodata", "report", "returned no data rows"),
])
def test_a_failure_names_the_step_and_still_deletes_the_session(viya: ProbeViya, broken: str, probe: str, says: str) -> None:
    settings_store.set_many({"monitoring.viya_probe_report_id": "rep1", "monitoring.viya_probe_report_object": "ve22"})
    viya.broken.add(broken)
    r = _by_name(viya_probe.run_probes())
    assert r[probe]["status"] == "fail" and says in r[probe]["message"], r[probe]
    assert all(x["status"] == "ok" for n, x in r.items() if n != probe), "the other probes still ran"
    assert not viya.compute and not viya.cas


def test_a_missing_compute_context_fails_before_any_session(viya: ProbeViya, monkeypatch: pytest.MonkeyPatch) -> None:
    s = sas_viya.settings()
    monkeypatch.setattr(sas_viya, "settings", lambda name=None: {**s, "compute_context": "No such context"})
    r = _by_name(viya_probe.run_probes())["compute"]
    assert r["status"] == "fail" and r["message"] == "compute context not found: No such context"
    assert viya.created == 0


def test_without_a_sign_in_the_probes_are_skipped(viya: ProbeViya, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_token(min_valid: int = 300, name: str | None = None) -> str:
        raise sas_viya.NeedsSignIn("sign in again in the Connections window")

    monkeypatch.setattr(sas_viya, "token", no_token)
    r = _by_name(viya_probe.run_probes())
    assert r["auth"]["status"] == "fail" and "not signed in" in r["auth"]["message"]
    assert r["compute"]["status"] == r["cas"]["status"] == "skipped"
    assert not viya.requests, "nothing was asked of Viya"


# ------------------------------------------------------------------ the history and its statistics

def _result(name: str, status: str = "ok", seconds: float = 1.0, steps: dict[str, float] | None = None) -> dict[str, Any]:
    return {"name": name, "status": status, "seconds": seconds, "message": status, "steps": steps or {}}


def test_statistics_per_period(viya: ProbeViya) -> None:
    now = time.time()
    conn = viya_probe.connect()
    for i in range(10):  # the last day: 10 runs, one failed
        viya_probe.write(conn, "v", now - 600 * i, [_result("compute", "fail" if i == 3 else "ok", 2.0 + (8.0 if i == 3 else 0),
                                                            {"start_session": 0.5 + i})])
    viya_probe.write(conn, "v", now - 3 * 86400, [_result("compute", "fail", 30.0)])           # last week only
    viya_probe.write(conn, "v", now - 100, [_result("auth", "fail"), _result("cas", "skipped", 0.0)])  # a failed sign-in
    viya_probe.write(conn, "other", now - 50, [_result("compute", "fail")])                    # another Viya
    st = viya_probe.stats(conn, "v", now)
    conn.close()
    by = {r["key"]: r["probes"] for r in st["ranges"]}
    assert by["24h"]["compute"] == {"runs": 10, "failures": 1, "availability": 90.0, "avg_s": 2.8, "max_s": 10.0,
                                    "first_t": pytest.approx(now - 5400)}
    assert (by["7d"]["compute"]["runs"], by["7d"]["compute"]["failures"], by["7d"]["compute"]["max_s"]) == (11, 2, 30.0)
    assert "cas" not in by["24h"], "a skipped probe is not a run"
    assert by["24h"]["auth"]["failures"] == 1, "the failed sign-in counts once, on auth"
    assert st["steps"]["compute"]["start_session"] == pytest.approx(5.167, abs=0.001), "average of the passed runs' steps"
    assert [r["name"] for r in st["recent"][1]["results"]] == ["auth", "cas"], "latest first, auth first in a run"
    assert st["recent"][0]["t"] == pytest.approx(now) and len(st["recent"]) == 12


def test_report_of_a_period_for_the_charts(viya: ProbeViya) -> None:
    step = viya_probe.BUCKET_S["24h"]
    now = (int(time.time() // step) + 0.5) * step  # the middle of a bucket
    conn = viya_probe.connect()
    for i in range(20):  # the last bucket: 20 runs of 1..20 s, the slowest failed
        viya_probe.write(conn, "v", now - i, [_result("compute", "fail" if i == 19 else "ok", float(i + 1), {"run_code": float(i)})])
    viya_probe.write(conn, "v", now - 3 * step, [_result("compute", "ok", 4.0, {"run_code": 1.0}), _result("cas", "skipped", 0.0)])
    viya_probe.write(conn, "v", now - 2 * 86400, [_result("compute", "fail", 99.0)])  # outside the day
    rep = viya_probe.report(conn, "v", now, "24h")
    week = viya_probe.report(conn, "v", now, "7d")
    with pytest.raises(ValueError, match="no such period"):
        viya_probe.report(conn, "v", now, "1y")
    conn.close()
    assert (rep["buckets"], rep["bucket_s"], rep["t1"] - rep["t0"]) == (96, 900, 86400) and rep["t0"] <= now < rep["t1"]
    c = rep["probes"]["compute"]
    assert list(rep["probes"]) == ["compute"], "a skipped probe is not a run"
    assert (c["runs"], c["failures"], c["availability"]) == (21, 1, pytest.approx(95.238))
    assert (c["p50_s"], c["p95_s"], c["max_s"]) == (10.0, 19.0, 20.0)
    assert c["buckets"][-1] == [20, 1, 10.5, 20.0] and c["buckets"][-4] == [1, 0, 4.0, 4.0]
    assert c["buckets"][-2] == [0, 0, None, None], "a bucket with no run is empty, not zero seconds"
    assert c["steps"] == {"run_code": pytest.approx(8.6)}, "the passed runs only"
    assert [(f["probe"], f["seconds"]) for f in rep["failures"]] == [("compute", 20.0)] and rep["failures_total"] == 1
    assert week["probes"]["compute"]["failures"] == 2 and week["failures"][0]["seconds"] == 20.0, "latest failure first"
    assert viya_probe.data("nonsense")["report"]["key"] == "24h"


def test_old_runs_are_pruned(viya: ProbeViya) -> None:
    now = time.time()
    conn = viya_probe.connect()
    viya_probe.write(conn, "v", now - 401 * 86400, [_result("compute")])
    viya_probe.write(conn, "v", now, [_result("compute")])
    assert viya_probe.prune(conn, now) == 1 and viya_probe.last_run_at(conn, "v") == pytest.approx(now)
    conn.close()


# ------------------------------------------------------------------ a run: kept, and an alert while it fails

def test_a_failing_probe_is_one_alert_until_it_passes(viya: ProbeViya) -> None:
    viya.broken.add("cas_state")
    run = viya_probe.run_once()
    assert not run["errors"]
    open_ = [a for a in alerts.state()["alerts"] if a["kind"] == "viya_probe"]
    assert [(a["key"], a["active"], a["severity"]) for a in open_] == [("viya-probe-cas", True, "critical")]
    assert "is 'stopped', not running" in open_[0]["detail"]
    alerts.acknowledge()
    viya_probe.run_once()  # still failing: the same alert, still acknowledged
    a = next(a for a in alerts.state()["alerts"] if a["key"] == "viya-probe-cas")
    assert a["count"] == 1 and a["acked"] and a["active"]
    viya.broken.clear()
    viya_probe.run_once()
    a = next(a for a in alerts.state()["alerts"] if a["key"] == "viya-probe-cas")
    assert not a["active"] and a["ended"]
    d = viya_probe.data()
    assert d["ranges"][0]["probes"]["cas"] == {**d["ranges"][0]["probes"]["cas"], "runs": 3, "failures": 2}
    assert d["recent"][0]["results"][0]["name"] == "auth" and d["config"]["source"].startswith("127.0.0.1:")


def test_another_process_that_probed_this_interval_is_enough(viya: ProbeViya) -> None:
    cfg = viya_probe.config()
    assert cfg["enabled"] is False and cfg["interval_s"] == 300, "off until turned on"
    assert not viya_probe._ran_lately(cfg)
    viya_probe.run_once()
    assert viya_probe._ran_lately(cfg)


def test_the_cluster_check_leaves_the_probes_alert_alone(viya: ProbeViya) -> None:
    viya.broken.add("job")
    viya_probe.run_once()
    with alerts._lock:  # a cluster check that found nothing, as check_once records it
        alerts._load()
        alerts._record([], "zeus:3306", {"long_running", "check_error"})
        alerts._save()
    a = next(a for a in alerts.state()["alerts"] if a["key"] == "viya-probe-compute")
    assert a["active"] and not a.get("unwatched")
