"""Settings (settings_store + the Settings view's tools), offline: defaults, validation and clamping, environment
overrides, a corrupt file, the statement timeout of SQL Editor results and the Security "SQL script only" switch."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest

from singlestore_mcp import result_stream, settings_store
from singlestore_mcp import security_admin as adm


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    for s in settings_store.SPECS:
        if s.env:
            monkeypatch.delenv(s.env, raising=False)
    settings_store._cache.update(path=None, mtime=None, values={})
    return tmp_path


def test_defaults_without_a_file(home) -> None:
    assert not (home / "settings.json").exists()
    for s in settings_store.SPECS:
        assert settings_store.get(s.key) == s.default
    assert settings_store.statement_timeout_s() == 3600
    assert settings_store.editor_prefs()["capture"] is True
    assert settings_store.security_prefs()["change_mode"] == "confirm"


def test_set_clamps_validates_and_persists(home) -> None:
    out = settings_store.set_many({"sql.statement_timeout_min": 50000, "sql.max_rows": 10, "sas.capture": False,
                                   "security.flags": ["unused", "super", "unused"], "security.unused_days": "180"})
    assert out["sql.statement_timeout_min"] == 10080 and out["sql.max_rows"] == 1000
    assert out["security.flags"] == ["super", "unused"] and out["security.unused_days"] == 180
    stored = json.loads((home / "settings.json").read_text(encoding="utf-8"))["values"]
    assert stored["sas.capture"] is False and "sql.default_database" not in stored  # only what was changed
    # A value equal to the default is stored as "not set".
    settings_store.set("sas.capture", True)
    assert "sas.capture" not in json.loads((home / "settings.json").read_text(encoding="utf-8"))["values"]
    for bad in ({"nope": 1}, {"general.theme": "purple"}, {"sql.continue_on_error": "maybe"},
                {"security.flags": ["root"]}, {"sql.default_database": "x\ny"}, {"sql.max_rows": "lots"}):
        with pytest.raises(settings_store.SettingError):
            settings_store.set_many(bad)
    # All or none: one bad value stores nothing.
    with pytest.raises(settings_store.SettingError):
        settings_store.set_many({"general.theme": "dark", "sql.max_rows": "lots"})
    assert settings_store.get("general.theme") == "host"


def test_zero_means_no_limit(home) -> None:
    settings_store.set("sql.statement_timeout_min", 0)
    assert settings_store.statement_timeout_s() is None


def test_environment_wins_and_refuses_changes(home, monkeypatch) -> None:
    monkeypatch.setenv("SINGLESTORE_MCP_EDITOR_MAX_ROWS", "250000")
    monkeypatch.setenv("SINGLESTORE_MCP_ALERTS", "0")
    monkeypatch.setenv("SINGLESTORE_MCP_ASSISTANT_MODEL", "claude-custom")
    assert settings_store.get("sql.max_rows") == 250000
    assert settings_store.get("monitoring.alerts_enabled") is False
    assert settings_store.get("assistant.model") == "claude-custom"
    assert settings_store.overridden("sql.max_rows") == "SINGLESTORE_MCP_EDITOR_MAX_ROWS"
    with pytest.raises(settings_store.SettingError, match="SINGLESTORE_MCP_EDITOR_MAX_ROWS"):
        settings_store.set("sql.max_rows", 5000)
    d = {s["key"]: s for s in settings_store.describe()["settings"]}
    assert d["sql.max_rows"]["env_set"] == "SINGLESTORE_MCP_EDITOR_MAX_ROWS" and d["sql.max_rows"]["value"] == 250000
    assert d["sql.statement_timeout_min"]["env_set"] is None
    # An empty variable counts as not set.
    monkeypatch.setenv("SINGLESTORE_MCP_EDITOR_MAX_ROWS", " ")
    assert settings_store.get("sql.max_rows") == 100_000


def test_corrupt_or_odd_file_means_defaults(home) -> None:
    path = home / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    assert settings_store.get("sql.statement_timeout_min") == 60
    path.write_text(json.dumps({"values": {"sql.statement_timeout_min": "abc", "general.theme": "dark", "unknown.key": 1,
                                           "sql.max_rows": 10**9}}), encoding="utf-8")
    assert settings_store.get("sql.statement_timeout_min") == 60   # unusable: the default
    assert settings_store.get("general.theme") == "dark"            # the valid one is kept
    assert settings_store.get("sql.max_rows") == 1_000_000          # clamped
    path.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert settings_store.get("general.theme") == "host"
    # Saving over a corrupt file works and leaves valid JSON.
    settings_store.set("general.theme", "light")
    assert json.loads(path.read_text(encoding="utf-8"))["values"] == {"general.theme": "light"}


def test_reset(home) -> None:
    settings_store.set_many({"general.theme": "dark", "sql.max_rows": 5000})
    settings_store.reset(["general.theme"])
    assert settings_store.get("general.theme") == "host" and settings_store.get("sql.max_rows") == 5000
    settings_store.reset()
    assert settings_store.get("sql.max_rows") == 100_000


def test_callers_read_the_settings(home) -> None:
    from singlestore_mcp import assistant, cas_loads, metrics_store, sas_rest

    settings_store.set_many({"sas.job_timeout_min": 0, "sas.cas_load_confirm_mb": 5, "assistant.effort": "high",
                             "monitoring.metrics_interval_s": 120, "sql.max_rows": 2000})
    assert sas_rest.job_timeout() is None
    assert cas_loads.confirm_bytes() == 5_000_000
    assert assistant._profile("balanced") == ("sonnet", "high")
    assert metrics_store.settings()["interval_s"] == 120
    assert result_stream.row_limit() == 2000


# ----------------------------------------------------------------------------- statement timeout

class _SlowDb:
    """db.stream stand-in: a statement that returns nothing until it is killed (KILL QUERY -> stop)."""

    def __init__(self) -> None:
        self.killed = threading.Event()

    def stream(self, sql: str, database: Any = None, max_rows: Any = None, chunk: int = 1000, on_connection: Any = None,
               **kw: Any):
        if on_connection:
            on_connection(4242)
        while not self.killed.wait(0.02):
            pass
        raise RuntimeError("Query execution was interrupted")
        yield  # pragma: no cover - a generator


def test_statement_timeout_stops_the_stream(home, monkeypatch) -> None:
    import singlestore_mcp.apps._core  # noqa: F401 - the stream's first import of the apps package takes seconds

    fake = _SlowDb()
    monkeypatch.setattr(result_stream, "db", fake)
    kills: list[int] = []
    monkeypatch.setattr(result_stream, "_kill", lambda conn_id, sql: (kills.append(conn_id), fake.killed.set()))
    s = result_stream.start("SELECT SLEEP(100)", None, timeout_s=0.3)
    assert s.finished.wait(10)
    st = s.status()
    assert st["timed_out"] and st["stopped"] and kills == [4242]
    assert isinstance(s.error, result_stream.StatementTimeout) and "Statement timeout" in str(s.error)

    # No limit (0 in Settings): it keeps running until stopped.
    settings_store.set("sql.statement_timeout_min", 0)
    fake2 = _SlowDb()
    monkeypatch.setattr(result_stream, "db", fake2)
    monkeypatch.setattr(result_stream, "_kill", lambda conn_id, sql: fake2.killed.set())
    s2 = result_stream.start("SELECT SLEEP(100)", None)
    assert s2.timeout_s is None
    time.sleep(0.5)
    assert not s2.done
    s2.stop()
    assert s2.finished.wait(10) and not s2.timed_out and s2.error is None

    # Timed out before the statement was even sent: it is never sent.
    sent: list[str] = []

    class _Late:
        def stream(self, sql: str, database: Any = None, max_rows: Any = None, chunk: int = 1000, on_connection: Any = None, **kw: Any):
            time.sleep(0.4)
            on_connection(7)
            sent.append(sql)
            yield [], []

    monkeypatch.setattr(result_stream, "db", _Late())
    s3 = result_stream.start("SELECT 3", None, timeout_s=0.1)
    assert s3.finished.wait(10) and s3.timed_out and not sent
    assert isinstance(s3.error, result_stream.StatementTimeout)


def test_editor_answers_pending_then_waits(home, monkeypatch) -> None:
    """A statement silent past the first wait answers ``pending`` (well within an app call's 60 s); sql_editor_wait
    then gives its first rows."""
    from singlestore_mcp.apps import sql_editor

    release = threading.Event()

    class _LateDb:
        def stream(self, sql: str, database: Any = None, max_rows: Any = None, chunk: int = 1000, on_connection: Any = None, **kw: Any):
            release.wait(10)
            yield ["n"], []
            yield ["n"], [{"n": 1}]

    monkeypatch.setattr(result_stream, "db", _LateDb())
    monkeypatch.setattr(sql_editor.editor_state, "add_history", lambda *a, **k: None)
    monkeypatch.setattr(sql_editor, "FIRST_WAIT_S", 0.2)
    first = sql_editor.sql_editor_query("SELECT 1 AS n", stream_id="pendingtest1")
    data = first.structured_content
    assert data["pending"] is True and data["done"] is False and data["rows"] == []
    release.set()
    later = sql_editor.sql_editor_wait("pendingtest1").structured_content
    assert later["pending"] is False and later["rows"] == [{"n": 1}] and later["columns"] == ["n"]


# ----------------------------------------------------------------------------- Security: SQL script only

def _ctx(grants: list[str]) -> dict[str, Any]:
    me = {"user": "admin", "host": "%"}
    return {"my_grants": grants, "me": me, "global": {}, "grantable": {}, "my_roles": [], "role_privs": {},
            "cpu_mode": None, "transfer_mode": None, "users": {}, "roles": set(), "groups": set(), "pools": {},
            "databases": [], "my_tls": None, "ssl": set()}


def test_script_only_is_stricter_never_looser(home, monkeypatch) -> None:
    monkeypatch.setattr(adm, "admins", lambda ctx: set())
    full = _ctx(["GRANT ALL PRIVILEGES ON *.* TO 'admin'@'%' WITH GRANT OPTION"])
    caps = adm.capabilities(full)
    assert caps["change_mode"] == "confirm" and caps["users"]["ok"] and caps["grants"]["ok"]
    settings_store.set("security.change_mode", "script")
    caps = adm.capabilities(full)
    assert caps["change_mode"] == "script"
    assert not any(v["ok"] for v in caps.values() if isinstance(v, dict) and "ok" in v)
    assert "SQL script only" in caps["users"]["reason"]
    # Even your own password change (which needs no privilege) is refused from the view.
    monkeypatch.setattr(adm, "_own_password", lambda ctx, action: True)
    assert adm._allowed(full, {"action": "change_password", "user": "admin", "host": "%"})["ok"] is False
    with pytest.raises(adm.ChangeError, match="SQL script only"):
        adm._check_allowed(full, {"action": "create_user", "user": "x"})
    # Back to "Run after confirm": a user without privileges still can't (the setting never loosens).
    settings_store.set("security.change_mode", "confirm")
    none = _ctx(["GRANT USAGE ON *.* TO 'admin'@'%'"])
    assert adm.capabilities(none)["users"]["ok"] is False


# ----------------------------------------------------------------------------- the view's tools

def test_settings_tools(home, monkeypatch) -> None:
    from singlestore_mcp import alerts
    from singlestore_mcp.apps import settings as app

    monkeypatch.setattr(alerts, "start", lambda: True)
    monkeypatch.setattr(alerts, "stop", lambda timeout=5.0: None)
    d = app.settings_data().structured_content
    keys = [s["key"] for s in d["settings"]]
    assert "sql.statement_timeout_min" in keys and app.ALERTS_INTERVAL in keys
    assert {s["key"] for s in d["sections"]} == set(settings_store.SECTIONS)
    out = app.settings_save({"sql.statement_timeout_min": 120, "monitoring.alerts_enabled": False, app.ALERTS_INTERVAL: 300}).structured_content
    vals = {s["key"]: s["value"] for s in out["settings"]}
    assert vals["sql.statement_timeout_min"] == 120 and vals[app.ALERTS_INTERVAL] == 300
    assert out["applied"] == ["alert checks stopped"]
    with pytest.raises(settings_store.SettingError):
        app.settings_save({"general.theme": "neon"})
    out = app.settings_reset().structured_content
    vals = {s["key"]: s["value"] for s in out["settings"]}
    assert vals["sql.statement_timeout_min"] == 60 and vals[app.ALERTS_INTERVAL] == alerts.DEFAULT_SETTINGS["interval_s"]
    text = app.studio_settings().content[0].text
    assert "Statement timeout: 60 min" in text


def test_names_on_screen(home) -> None:
    assert settings_store.names_prefs() == {"user": "presenter", "host": "presenter", "connection": "presenter",
                                            "viya": "presenter", "presenter_zoom": True}
    settings_store.set_many({"names.user": "never", "names.host": "always", "names.presenter_zoom": False})
    p = settings_store.names_prefs()
    assert p["user"] == "never" and p["host"] == "always" and p["connection"] == "presenter" and p["presenter_zoom"] is False
    with pytest.raises(ValueError):
        settings_store.set_many({"names.user": "sometimes"})
    from singlestore_mcp.apps.presenter import presenter_labels
    r = presenter_labels(config_only=True).structured_content
    assert r["labels"] == [] and r["names"]["user"] == "never"
