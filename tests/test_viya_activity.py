"""A SAS Viya user's activity during a test capture (viya_activity.py), offline: Viya's answers are stand-ins."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import unquote

import pytest

from singlestore_mcp import saved_sql, trace_guard, viya_activity


class FakeViya:
    """The CAS sessions list (alice's count goes up by 3 between reads; bob's other session) and the audit."""

    def __init__(self, others_visible: bool = True) -> None:
        self.reads = 0
        self.others_visible = others_visible
        self.paths: list[str] = []

    def get(self, path: str) -> tuple[int, Any]:
        self.paths.append(path)
        if path.endswith("/cas/sessions"):
            self.reads += 1
            rows = [{"uuid": "aaaaaaaa-1", "user": "alice", "actionCount": 10 + 3 * (self.reads - 1),
                     "activeAction": "simple.summary", "name": "Session:VA"}]
            if self.others_visible:
                rows.append({"uuid": "bbbbbbbb-2", "user": "bob", "actionCount": 99, "activeAction": "table.fetch"})
            return 200, rows
        if path.startswith("/audit/entries"):
            assert "eq(user,'alice')" in unquote(path)
            return 200, {"items": [
                {"timeStamp": "2026-12-05T10:00:01.5Z", "application": "SASLogon", "action": "login"},  # left out
                {"timeStamp": "2026-12-05T10:00:02.25Z", "application": "reportData", "action": "create",
                 "properties": {"referringApplication": "SASVisualAnalytics"},
                 "httpContext": {"queryString": "jobId=x&sequence=160&dataDefinitions=dd1"}},
                {"timeStamp": "2026-12-05T10:00:03Z", "application": "cas", "action": "create",
                 "properties": {"objectPath": "CASUSER(alice):VA__1_AGGREGATEDTEMPTABLE", "sessionId": "aaaaaaaa-1"}}]}
        raise AssertionError(path)


def test_a_users_cas_actions_and_audit_events_are_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    viya = FakeViya()
    monkeypatch.setattr(viya_activity, "_get", viya.get)
    monkeypatch.setattr(viya_activity, "_cas_server", lambda: "cas-shared-default")
    w = viya_activity.Watch("alice")
    w.poll()
    w.poll()
    got = w.finish(time.time() - 5, time.time())
    whats = [(e["source"], e["what"]) for e in got["events"]]
    assert ("CAS session", "simple.summary") in whats
    assert ("Audit", "reportData create") in whats and ("Audit", "cas create") in whats
    assert not any(w_ == "SASLogon login" for _, w_ in whats)
    (cas,) = [e for e in got["events"] if e["source"] == "CAS session"]
    assert cas["actions"] == 3 and cas["session"] == "aaaaaaaa"
    rd = next(e for e in got["events"] if e["what"] == "reportData create")
    assert rd["detail"] == "SASVisualAnalytics data query #160"
    assert got["notes"] == [] and got["errors"] == [] and all(p.startswith(("/cas-shared-default-http/", "/audit/")) for p in viya.paths)


def test_a_user_whose_sessions_cant_be_seen_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    viya = FakeViya(others_visible=False)
    monkeypatch.setattr(viya_activity, "_get", viya.get)
    monkeypatch.setattr(viya_activity, "_cas_server", lambda: "cas-shared-default")
    w = viya_activity.Watch("carol")
    w.poll()  # others' sessions are visible, carol has none: just said
    assert w.finish(time.time() - 5, time.time())["notes"] == ["No CAS session of carol was seen during the test."]
    w = viya_activity.Watch("carol")
    monkeypatch.setattr(viya_activity, "_get", lambda p: (403, {}) if p.startswith("/audit") else (200, []))
    w.poll()  # nobody's sessions but (none of) the account's own: it may not see others'
    got = w.finish(time.time() - 5, time.time())
    assert "may only see its own CAS sessions" in got["notes"][0]
    assert "may not read other users' audit entries" in got["errors"][0]


def test_a_capture_with_a_viya_user_puts_both_sides_on_one_clock(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from test_saved_sql import FakeCluster, _wire

    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(trace_guard, "_mine", set())
    monkeypatch.setattr(saved_sql, "SAMPLE_EVERY_S", 0.05)
    monkeypatch.setattr(saved_sql, "_current", None)
    monkeypatch.setattr(viya_activity, "POLL_S", 0.05)
    viya = FakeViya()
    monkeypatch.setattr(viya_activity, "_get", viya.get)
    monkeypatch.setattr(viya_activity, "_cas_server", lambda: "cas-shared-default")
    _wire(monkeypatch, FakeCluster())
    with pytest.raises(ValueError):
        saved_sql.start("x", 5, viya_user="alice') or (1")
    saved_sql.start("VA report", 5, viya_user="alice")
    time.sleep(0.4)
    saved_sql.stop()
    deadline = time.monotonic() + 10
    while saved_sql.status()["state"] not in ("done", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert saved_sql.status()["state"] == "done", saved_sql.status()
    (summary,) = saved_sql.tests()
    assert "timeline" not in summary and summary["viya"]["user"] == "alice"
    t = saved_sql.test(summary["id"])
    sides = {(e["side"], e["source"]) for e in t["timeline"]}
    assert {("viya", "CAS session"), ("viya", "Audit"), ("s2", "Trace"), ("s2", "Process list")} <= sides
    assert [e["at"] for e in t["timeline"]] == sorted(e["at"] for e in t["timeline"])
    # The trace's run finished 1 s after the capture's start on the cluster's clock: 1 s after it on this one.
    trace = next(e for e in t["timeline"] if e["source"] == "Trace")
    start = next(e for e in t["timeline"] if e["source"] == "Process list")["at"]
    assert abs(trace["at"] - (start + 1)) < 1.5
