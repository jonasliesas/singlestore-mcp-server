"""trace_guard offline: the one note for the Studio's changes of the Query_completion event trace."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

import pytest

from singlestore_mcp import trace_guard


class FakeTrace:
    """The cluster's Query_completion trace: DROP / CREATE change it, the guard reads it back."""

    def __init__(self, config: dict[str, Any] | None = None, deny_create: bool = False) -> None:
        self.config = config  # None: no trace
        self.ddl: list[str] = []
        self.deny_create = deny_create
        self.cluster = "zeus:3306"

    def q(self, sql: str) -> list[dict[str, Any]]:
        self.ddl.append(sql)
        if sql.startswith("DROP EVENT TRACE"):
            if self.config is None:
                raise RuntimeError("Event trace Query_completion doesn't exist")
            self.config = None
        elif sql.startswith("CREATE EVENT TRACE"):
            if self.deny_create:
                raise RuntimeError("Access denied; you need (at least one of) the ALTER EVENT TRACE privilege(s)")
            m = re.search(r"WITH \((.*)\)", sql)
            self.config = dict(p.split(" = ") for p in m.group(1).split(", ")) if m else {}
        else:
            raise AssertionError(sql)
        return []

    def read(self) -> tuple[bool, dict[str, Any]]:
        return self.config is not None, dict(self.config or {})


@pytest.fixture
def trace(monkeypatch: pytest.MonkeyPatch, tmp_path) -> FakeTrace:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(trace_guard, "_mine", set())
    t = FakeTrace({"Query_text": "on", "Duration_threshold_ms": "1000"})
    monkeypatch.setattr(trace_guard, "_q", t.q)
    monkeypatch.setattr(trace_guard, "_config", t.read)
    monkeypatch.setattr(trace_guard, "_cluster", lambda: {"name": "Zeus", "cluster": t.cluster})
    return t


WAS = "CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 1000)"


def test_a_change_is_set_back_with_the_settings_it_had(trace: FakeTrace) -> None:
    c = trace_guard.begin("test capture", 60)
    assert c.changed and trace.config["Duration_threshold_ms"] == "0"
    assert trace_guard.pending()["running"]
    assert trace_guard.end(c) is None
    assert trace.ddl == ["DROP EVENT TRACE Query_completion", trace_guard.FULL_SQL, "DROP EVENT TRACE Query_completion", WAS]
    assert trace_guard.pending() is None


def test_a_second_run_while_the_trace_is_at_0_ms_leaves_it_and_the_first_sets_it_back(trace: FakeTrace) -> None:
    # A traced workload, then a full-text capture during it. Before the guard the capture noted "0 ms" as the
    # settings to put back, and left the cluster tracing every query for good.
    workload = trace_guard.begin("workload run", 600)
    capture = trace_guard.begin("test capture", 60)
    assert not capture.changed and "already traced" in capture.note and "workload run" in capture.note
    assert trace_guard.end(workload) is None  # the workload ends first
    assert trace_guard.end(capture) is None   # nothing to do
    assert trace.config == {"Query_text": "on", "Duration_threshold_ms": "1000"}


def test_the_trace_at_0_ms_before_anything_started_is_left_alone(trace: FakeTrace) -> None:
    trace.config = {"Query_text": "on", "Duration_threshold_ms": "0"}
    c = trace_guard.begin("test capture", 60)
    assert not c.changed and trace.ddl == [] and trace_guard.pending() is None


def test_another_process_run_is_never_set_back_while_it_runs(trace: FakeTrace) -> None:
    trace.config = {"Query_text": "on", "Duration_threshold_ms": "0"}
    note = {"id": "other", "owner": "test capture", "pid": os.getpid() + 1, "cluster": trace.cluster, "connection": "Zeus",
            "active": True, "config": {"Query_text": "on", "Duration_threshold_ms": 1000}, "until": time.time() + 60}
    (trace_guard._file()).write_text(json.dumps(note), encoding="utf-8")
    assert "another run" in trace_guard.recover()
    assert trace.ddl == []
    # A second run gets its full text from that run's trace (never a second change stacked on it).
    c = trace_guard.begin("workload run", 60)
    assert not c.changed and "already traced" in c.note and trace.ddl == []
    # Not at 0 ms any more, while that run's note says it's going: refused.
    trace.config = {"Query_text": "on", "Duration_threshold_ms": "1000"}
    c = trace_guard.begin("workload run", 60)
    assert not c.changed and c.note.startswith("Not tracing") and trace.ddl == []
    trace.config = {"Query_text": "on", "Duration_threshold_ms": "0"}
    # Its time is up (the process is gone): set back.
    note["until"] = time.time() - trace_guard.GRACE_S - 1
    trace_guard._file().write_text(json.dumps(note), encoding="utf-8")
    assert trace_guard.recover() is None and trace.config == {"Query_text": "on", "Duration_threshold_ms": "1000"}


def test_a_note_is_set_back_only_on_its_own_cluster(trace: FakeTrace) -> None:
    c = trace_guard.begin("test capture", 60)
    trace_guard._mine.clear()  # the Studio stopped mid-test
    trace.cluster = "other:3306"  # and the user switched connection
    problem = trace_guard.recover()
    assert "switch back" in problem and trace_guard.pending() is not None
    assert trace.ddl[-1] == trace_guard.FULL_SQL  # nothing ran on the other cluster
    trace.cluster = "zeus:3306"
    assert trace_guard.recover() is None and trace_guard.pending() is None
    assert c.changed and trace.ddl[-1] == WAS


def test_a_trace_changed_meanwhile_by_someone_else_is_theirs(trace: FakeTrace) -> None:
    c = trace_guard.begin("test capture", 60)
    trace.config = {"Query_text": "on", "Duration_threshold_ms": "250"}  # an admin set it during the test
    n = len(trace.ddl)
    assert trace_guard.end(c) is None
    assert len(trace.ddl) == n and trace.config["Duration_threshold_ms"] == "250" and trace_guard.pending() is None


def test_without_the_privilege_nothing_is_left_changed(trace: FakeTrace) -> None:
    trace.deny_create = True
    with pytest.raises(RuntimeError, match="ALTER EVENT TRACE"):
        trace_guard.begin("test capture", 60)
    trace.deny_create = False
    # DROP went through, CREATE was refused: the guard tried to put it back – refused too, so the note stays and
    # the next recover sets it back.
    if trace_guard.pending() is not None:
        assert trace_guard.recover() is None
    assert trace.config == {"Query_text": "on", "Duration_threshold_ms": "1000"} and trace_guard.pending() is None


def test_a_setting_the_guard_cant_write_back_isnt_changed(trace: FakeTrace) -> None:
    trace.config = {"Query_text": "on", "Duration_threshold_ms": "1000", "Some_new_option": "x"}
    c = trace_guard.begin("workload run", 60)
    assert not c.changed and "doesn't know" in c.note and trace.ddl == []


def test_the_workloads_note_from_before_the_guard_is_set_back(trace: FakeTrace) -> None:
    trace.config = {"Query_text": "on", "Duration_threshold_ms": "0"}
    legacy = trace_guard._legacy_files()[0]
    legacy.write_text(json.dumps({"existed": True, "configuration": json.dumps({"Query_text": "ON", "Duration_threshold_ms": 500}),
                                  "saved": time.time()}), encoding="utf-8")
    assert trace_guard.recover() is None
    assert not legacy.exists() and trace.config == {"Query_text": "on", "Duration_threshold_ms": "500"}


@pytest.mark.parametrize(("config", "full"), [
    ({"Query_text": "on", "Duration_threshold_ms": 0}, True),
    ({"Query_text": "ON", "Duration_threshold_ms": "0"}, True),
    ({"Query_text": "off", "Duration_threshold_ms": 0}, False),
    ({"Query_text": "on", "Duration_threshold_ms": 1000}, False),
    ({"Query_text": "on"}, False),
])
def test_is_full(config: dict[str, Any], full: bool) -> None:
    assert trace_guard.is_full(True, config) is full
    assert trace_guard.is_full(False, config) is False


def test_the_trace_is_created_again_only_from_known_options_and_plain_values() -> None:
    cfg = {"Query_text": "on", "Duration_threshold_ms": 1000, "Trace_all_failed_executions": True,
           "Enhanced_stats_collection": "LITE"}
    assert trace_guard.create_sql(cfg) == ("CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 1000,"
                                           " Trace_all_failed_executions = on, Enhanced_stats_collection = lite)")
    assert trace_guard.create_sql({"Query_text": "on); DROP DATABASE x; --"}) == "CREATE EVENT TRACE Query_completion"
    # As MV_TRACE_EVENTS_STATUS reports it on Zeus (9.0): switches as 1 / 0.
    zeus = {"Duration_threshold_ms": 1000, "Enhanced_stats_collection": "OFF", "Query_text": 1, "Trace_all_failed_executions": 1}
    assert trace_guard._restorable(zeus) is None and not trace_guard.is_full(True, zeus)
    assert trace_guard.create_sql(zeus) == ("CREATE EVENT TRACE Query_completion WITH (Query_text = on, Duration_threshold_ms = 1000,"
                                            " Trace_all_failed_executions = on, Enhanced_stats_collection = off)")
    assert trace_guard.is_full(True, {**zeus, "Duration_threshold_ms": 0})
