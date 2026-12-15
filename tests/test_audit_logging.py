"""Audit logging of user actions (server version): Studio's events (audit_events) and the hub's levels, SQL modes,
repeat filter, settings and daily files (hub/audit.py). The hub with real Studios: tests/test_hub_e2e.py."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from singlestore_mcp import audit_events, server_mode
from singlestore_mcp.hub.audit import Audit


# ---- Studio side ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("name", "args", "kind"), [
    ("sql_editor_execute", {"sql": "SELECT 1"}, "read"),
    ("sql_editor_execute", {"sql": "INSERT INTO t VALUES (1)"}, "change"),
    ("sql_editor_execute", {"sql": "SELECT 1;\nDROP TABLE t;"}, "change"),
    ("sql_editor_query", {"sql": "WITH a AS (SELECT 1) SELECT * FROM a"}, "read"),
    ("run_sql", {"sql": "-- note\nshow tables"}, "read"),
    ("run_sql", {"sql": "create table x (a int)"}, "change"),
    ("security_change_apply", {}, "security"),
    ("connection_save", {}, "security"),
    ("chat_send", {"text": "why?"}, "ask"),
    ("sas_execute", {"sql": "data x; run;"}, "run"),
    ("saved_sql_save", {"sql": "DROP TABLE t"}, "change"),       # saving a statement doesn't run it
    ("sas_query", {"sql": "select * from sashelp.cars"}, "read"),
    ("notebook_run", {"source": "print(1)"}, "run"),
    ("list_tables", {}, "read"),
    ("drop_pipeline", {}, "delete"),
    ("start_pipeline", {}, "change"),
])
def test_actions_are_classified(name, args, kind):
    assert audit_events.kind_of(name, args) == kind


def test_every_tool_has_a_kind():
    import asyncio

    from singlestore_mcp.server_impl import mcp

    names = [t.name for t in asyncio.run(mcp.list_tools())]
    kinds = {n: audit_events.kind_of(n, {}, mcp) for n in names}
    assert set(kinds.values()) <= set(audit_events.KINDS)
    for listed in (audit_events.IGNORE, audit_events.SECURITY, audit_events.ASK, audit_events.RUN, audit_events.RUNS_SQL):
        assert listed <= set(names), sorted(listed - set(names))   # a renamed tool would fall out of its list


def test_an_event_keeps_text_whole_drops_secrets_and_skips_plumbing():
    ev = audit_events.event("workspace", "connection_save", {"name": "Zeus", "password": "pw1", "api_key": "k1",
                                                              "sql": "select 'x'", "options": {"a": 1}}, True, 12)
    assert ev["kind"] == "security" and ev["args"] == {"name": "Zeus", "options": "{a}"} and ev["ms"] == 12
    assert ev["text"] == "select 'x'" and ev["text_field"] == "sql" and len(ev["text_fp"]) == 16
    assert "pw1" not in json.dumps(ev) and "k1" not in json.dumps(ev)
    assert audit_events.event("workspace", "sql_editor_save_draft", {"sql": "x"}, True, 1) is None
    assert audit_events.fingerprint("SELECT * FROM t WHERE id = 42 AND n = 'Ann'") == \
        audit_events.fingerprint("select *  from t where id = 7 and n = 'Bob'")


def test_studio_sends_events_only_in_server_mode(monkeypatch, capsys):
    monkeypatch.setattr(server_mode, "enabled", lambda: False)
    audit_events.record("workspace", "run_sql", {"sql": "drop table t"}, True, 5)
    assert capsys.readouterr().out == ""
    monkeypatch.setattr(server_mode, "enabled", lambda: True)
    audit_events.record("chat", "run_sql", {"sql": "drop table t"}, False, 5, "denied")
    out = capsys.readouterr().out.strip()
    assert out.startswith(audit_events.PREFIX)
    ev = json.loads(out[len(audit_events.PREFIX):])
    assert ev["source"] == "chat" and ev["kind"] == "change" and ev["ok"] is False and ev["error"] == "denied"


# ---- hub side --------------------------------------------------------------------------------------------------------
def _audit(tmp_path: Path, **kw) -> Audit:
    return Audit(tmp_path / "audit.jsonl", echo=False, **kw)


def _ev(kind="change", text="UPDATE t SET name = 'Ann Smith' WHERE id = 42", **kw):
    return {"source": "workspace", "tool": "sql_editor_execute", "kind": kind, "ok": True, "ms": 30, "text": text,
            "text_fp": audit_events.fingerprint(text), "text_field": "sql", **kw}


def test_the_level_decides_what_is_logged(tmp_path):
    a = _audit(tmp_path)                                          # default: changes
    assert a.studio_event("alice", _ev("change"))["event"] == "action"
    assert a.studio_event("alice", _ev("read", "select 1")) is None
    assert a.studio_event("alice", _ev("ask", "why?")) is None
    a.change("security", "truncated", by="admin")
    assert a.studio_event("alice", _ev("change")) is None
    assert a.studio_event("alice", _ev("security", "", tool="connection_save")) is not None
    a.change("everything", "truncated", by="admin")
    assert a.studio_event("alice", _ev("read", "select 1")) is not None


def test_the_hub_sets_who_and_when_and_the_sql_mode(tmp_path):
    a = _audit(tmp_path, sql="full")
    e = a.studio_event("alice", _ev(user="mallory", ts="1999-01-01T00:00:00Z", event="login"))
    assert e["user"] == "alice" and e["event"] == "action" and e["ts"] != "1999-01-01T00:00:00Z"
    assert e["text"].endswith("WHERE id = 42") and e["text_fp"]
    long = "SELECT " + ", ".join(f"c{i}" for i in range(200)) + " FROM t"
    a.change("changes", "truncated", by="admin")
    e = a.studio_event("alice", _ev(text=long))
    assert len(e["text"]) == 201 and e["text_length"] == len(long)
    a.change("changes", "fingerprint", by="admin")
    e = a.studio_event("alice", _ev())
    assert "text" not in e and e["text_fp"] and "Ann Smith" not in json.dumps(e)


def test_a_repeated_read_is_logged_once_a_minute(tmp_path):
    a = _audit(tmp_path, level="everything")
    r = _ev("read", "select 1", tool="cluster_monitor_data", args={"view": "overview"})
    assert a.studio_event("alice", r) is not None
    assert a.studio_event("alice", r) is None                        # the view refreshing itself
    assert a.studio_event("bob", r) is not None                      # another user
    assert a.studio_event("alice", _ev("change")) is not None        # changes are never folded
    assert a.studio_event("alice", _ev("change")) is not None


def test_admin_settings_are_logged_and_kept(tmp_path):
    a = _audit(tmp_path)
    assert a.change("everything", "fingerprint", by="alice") is True
    assert a.change("everything", "fingerprint", by="alice") is False
    with pytest.raises(ValueError):
        a.change("verbose", "full", by="alice")
    e = a.tail(1)[0]
    assert e["event"] == "audit_settings_changed" and e["by"] == "alice" and e["level_before"] == "changes"
    b = _audit(tmp_path, level="security", sql="full")                  # a restart: the admin's choice stays
    assert b.settings()["level"] == "everything" and b.settings()["sql"] == "fingerprint"
    assert b.settings()["defaults"]["level"] == "security" and b.settings()["changed_by"] == "alice"


def _age(path: Path, days: float) -> None:
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def test_a_new_file_each_period_and_only_the_newest_are_kept(tmp_path):
    a = _audit(tmp_path, keep=2)
    a.record("login", user="alice")
    _age(a.path, 1)                                                   # written yesterday
    for i, days in enumerate((5, 4, 3)):                              # three older rotated files
        f = tmp_path / f"audit-2001-01-0{i + 1}.jsonl"
        f.write_text("{}\n")
        _age(f, days)
    a._period = ""
    a.record("login", user="bob")
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
    assert (tmp_path / f"audit-{day}.jsonl").read_text().count("alice") == 1
    assert "bob" in a.path.read_text() and "alice" not in a.path.read_text()
    left = sorted(p.name for p in a.old_files())
    assert left == sorted([f"audit-{day}.jsonl", "audit-2001-01-03.jsonl"])   # the newest 2 old files
    assert a.settings()["old_files"] == 2


def test_rotation_and_files_kept_can_be_changed(tmp_path):
    import datetime

    from singlestore_mcp.hub.audit import _period

    at = datetime.datetime(2026, 12, 15, 9, 0, tzinfo=datetime.UTC)
    assert (_period(at, "daily"), _period(at, "weekly"), _period(at, "monthly")) == ("2026-12-15", "2026-W51", "2026-12")
    a = _audit(tmp_path, rotate="weekly", keep=10)
    for i in range(5):
        f = tmp_path / f"audit-2026-W0{i + 1}.jsonl"
        f.write_text("{}\n")
        _age(f, 40 - i * 7)
    assert a.change("changes", "truncated", by="alice", rotate="monthly", keep="3") is True
    assert a.settings()["rotate"] == "monthly" and a.settings()["keep"] == 3
    assert len(a.old_files()) == 3                                    # fewer kept: the oldest go at once
    e = a.tail(1)[0]
    assert e["rotate"] == "monthly" and e["rotate_before"] == "weekly" and e["keep_before"] == 10
    assert "level_before" not in e                                    # only what changed
    for bad in ({"rotate": "hourly"}, {"keep": "0"}, {"keep": "x"}, {"keep": 99999}):
        with pytest.raises(ValueError):
            a.change("changes", "truncated", by="alice", **bad)
    b = _audit(tmp_path)                                              # kept across a restart
    assert (b.rotate, b.keep) == ("monthly", 3)
