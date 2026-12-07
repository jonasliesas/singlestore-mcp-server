"""The Chat view's engine (singlestore_mcp/chat.py) with the fake CLI (tests/fake_claude.py), offline - never Claude:
a conversation is started, continued in the same process, read again from disk and resumed after a restart, stopped,
interrupted and restarted in a new session; one running turn; the policy per Studio tool (read / do / confirm / never,
an unknown tool, run_sql's read-only statements, never PROFILE on SAS EP); the confirm card (confirm, decline, a
timeout and a later confirmation); the limits from Settings; the whole way from the CLI's MCP server (chat_mcp.py)
through the bridge to a tool; the account (company env applied, never in files, never another account mid-way) and the
model choice; server mode. Ported from the migration app's app/tests/test_chat.py."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from singlestore_mcp import chat, server_mode, settings_store
from singlestore_mcp import claude_accounts as ca

FAKE = str(Path(__file__).with_name("fake_claude.py"))
CTX = {"view": "Schema Explorer", "connection": "lab", "database": "SASDP", "table": "orders",
       "view_context": "The user is looking at SASDP.orders in the Schema Explorer: BASE TABLE, password=hunter2"}
SECRET = "foundry-resource-xyz"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SINGLESTORE_MCP_CLAUDE", json.dumps([sys.executable, FAKE]))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "chat")
    monkeypatch.setenv("FAKE_CLAUDE_CTL", str(tmp_path / "ctl.json"))
    monkeypatch.setenv("FAKE_CLAUDE_STARTED", str(tmp_path / "started.txt"))
    monkeypatch.setenv("FAKE_CLAUDE_ARGS", str(tmp_path / "args.json"))
    monkeypatch.setenv("FAKE_CLAUDE_PROMPT", str(tmp_path / "prompt.txt"))
    monkeypatch.setenv("FAKE_CLAUDE_ENVFILE", str(tmp_path / "env.json"))
    monkeypatch.setenv("SINGLESTORE_MCP_CHAT_WARM", "0")
    for k in ("SINGLESTORE_MCP_CHAT_IDLE_MINUTES", "SINGLESTORE_MCP_CHAT_PROCESSES", "SINGLESTORE_MCP_CHAT_TOTAL_MINUTES",
              "SINGLESTORE_MCP_CHAT_TOTAL_TURNS", ca.COMPANY_ENV_VAR):
        monkeypatch.delenv(k, raising=False)
    for s in settings_store.SPECS:
        if s.env:
            monkeypatch.delenv(s.env, raising=False)
    settings_store._cache.update(path=None, mtime=None, values={})
    monkeypatch.setattr(server_mode, "assistant_enabled", lambda: True)
    monkeypatch.setattr(chat, "_active_connection", lambda: "lab")
    ran: list[tuple[str, dict]] = []

    def run_tool(name, args):                 # no cluster: every Studio tool answers here, and is recorded
        ran.append((name, args))
        if name == "cluster_monitor_kill" and args.get("fail"):
            return {"content": [{"type": "text", "text": "no such query"}], "isError": True}
        return {"content": [{"type": "text", "text": f"{name} ok"}], "structuredContent": {"tool": name, "args": args}}
    monkeypatch.setattr(chat, "run_tool", run_tool)

    def mode(m, call=None):
        (tmp_path / "ctl.json").write_text(json.dumps({"mode": m, "call": call}), encoding="utf-8")

    def started():
        f = tmp_path / "started.txt"
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.is_file() else []

    yield type("Env", (), {"args": lambda self=None: json.loads((tmp_path / "args.json").read_text(encoding="utf-8")),
                           "prompt": lambda self=None: (tmp_path / "prompt.txt").read_text(encoding="utf-8"),
                           "procenv": lambda self=None: json.loads((tmp_path / "env.json").read_text(encoding="utf-8")),
                           "tmp": tmp_path, "home": tmp_path / "home", "ran": ran,
                           "mode": staticmethod(mode), "started": staticmethod(started)})()
    chat.shutdown()
    chat._convs.clear()
    chat._turns.clear()


def _wait(cid, s=60):
    t0 = time.time()
    while time.time() - t0 < s:
        st = chat.status(cid)
        if not st["active"]:
            return st
        time.sleep(0.1)
    raise AssertionError(f"still {st['status']}")


def _conv(account="default"):
    """a conversation without a process (for the policy tests), as start() makes it"""
    cid = f"t-{time.time_ns()}"
    conv = {"id": cid, "title": "t", "account": account, "status": "idle", "messages": 1, "rev": 0,
            "entries": [], "actions": [], "_dir": str(chat._path(cid))}
    chat._path(cid).mkdir(parents=True, exist_ok=True)
    chat._convs[cid] = conv
    chat._save(conv)
    return conv


def _arg(a, flag):
    return a[a.index(flag) + 1]


# ---- a conversation ------------------------------------------------------------------------------------------------
def test_a_conversation_keeps_its_process_is_read_again_from_disk_and_resumed_after_a_restart(env):
    r = chat.start("which tables are biggest?", CTX)
    assert r["account"] == "default" and r["active"]
    st = _wait(r["id"])
    assert st["status"] == "idle" and st["session"] and st["cost_usd"] == 0.01 and st["messages"] == 1
    assert [e["k"] for e in st["entries"]] == ["user", "text"] and "**You said:** which tables are biggest?" in st["entries"][1]["x"]
    assert st["entries"][0]["ctx"] == {k: v for k, v in CTX.items() if k != "view_context"}
    assert st["model"] == "fake-sonnet" and st["model_choice"] == "sonnet"            # the Settings model, as the CLI reported it
    a = env.args()
    # no built-in tools, only Studio's bridge, dontAsk, no settings of the user's, the conversation's budget
    assert _arg(a, "--permission-mode") == "dontAsk" and _arg(a, "--tools") == "" and "--strict-mcp-config" in a
    assert a[a.index("--allowedTools") + 1:a.index("--setting-sources")] == list(chat.BRIDGE_TOOLS)
    assert _arg(a, "--input-format") == "stream-json" and _arg(a, "--max-budget-usd") == "30" and "--resume" not in a
    assert _arg(a, "--model") == "sonnet" and _arg(a, "--effort") == "medium"
    assert "SAS SpeedyStore Studio" in _arg(a, "--append-system-prompt")
    p = env.prompt()
    assert p.startswith("<studio-context>") and "- active SingleStore connection: lab" in p and "- database: SASDP" in p
    assert "- selected table: orders" in p and "- the user's view: Schema Explorer" in p
    assert "hunter2" not in p and p.rstrip().endswith("which tables are biggest?")       # the view's words, masked

    chat.send(r["id"], "and the smallest?", CTX)
    st = _wait(r["id"])
    assert len(env.started()) == 1 and "--resume" not in env.args()                     # the same process answered
    assert [e["k"] for e in st["entries"]] == ["user", "text", "user", "text"] and st["cost_usd"] == 0.02

    chat.shutdown()                                                                     # a restart: the processes end,
    chat._convs.clear()                                                                 # the conversation is read from disk
    again = chat.load(r["id"])
    assert [e["x"] for e in again["entries"]] == [e["x"] for e in st["entries"]] and again["status"] == "idle"
    assert [c["id"] for c in chat.listing()["chats"]] == [r["id"]]
    assert chat.status(r["id"], log_from=3)["entries"] == again["entries"][3:]
    chat.send(r["id"], "after the restart?", {})
    st = _wait(r["id"])
    a = env.args()
    assert _arg(a, "--resume") == "s-chat-1" and len(env.started()) == 2 and _arg(a, "--max-budget-usd") == "29.98"
    assert "<earlier-conversation>" not in env.prompt()
    chat.rename(r["id"], "Biggest tables")
    assert chat.listing()["chats"][0]["title"] == "Biggest tables"
    assert chat.delete(r["id"])["deleted"] and chat.listing()["chats"] == []
    with pytest.raises(LookupError):
        chat.load(r["id"])


def test_one_running_turn_and_stop(env):
    env.mode("chat_slow")
    r = chat.start("read everything")
    t0 = time.time()
    while not chat.status(r["id"])["turn_steps"] and time.time() - t0 < 30:
        time.sleep(0.1)
    with pytest.raises(RuntimeError, match="still answering"):
        chat.send(r["id"], "and more")
    with pytest.raises(RuntimeError, match="stop it first"):
        chat.delete(r["id"])
    assert chat.stop(r["id"])["stopped"]
    st = _wait(r["id"])
    assert st["status"] == "stopped" and st["entries"][-1]["k"] == "info" and st["entries"][-1]["x"] == "Stopped."
    assert any(e["k"] == "tool" and e["x"].startswith("studio · tools") for e in st["entries"])
    env.mode("chat")
    chat.send(r["id"], "go on")
    st = _wait(r["id"])
    assert st["status"] == "idle", st["error"]
    assert "--resume" in env.args() and st["entries"][-1]["k"] == "text"


def test_a_turn_whose_studio_is_gone_is_interrupted_and_can_go_on(env):
    r = chat.start("hello")
    _wait(r["id"])
    f = chat._path(r["id"]) / "state.json"
    state = json.loads(f.read_text(encoding="utf-8"))
    state.update(status="running", server_pid=2 ** 22 + 12345,
                 actions=[{"id": "a1", "tool": "cluster_monitor_kill", "status": "pending", "policy": "confirm"}])
    chat.shutdown()
    f.write_text(json.dumps(state), encoding="utf-8")
    chat._convs.clear()
    st = chat.load(r["id"])
    assert st["status"] == "interrupted" and "restart" in st["error"] and st["entries"][-1]["k"] == "info"
    assert st["actions"][0]["status"] == "expired"                    # a waiting card never runs late by surprise
    chat.send(r["id"], "go on")
    assert _wait(r["id"])["status"] == "idle" and "--resume" in env.args()


def test_a_lost_session_starts_a_new_one_with_the_conversations_text(env):
    r = chat.start("remember kiwi")
    _wait(r["id"])
    chat.shutdown()
    env.mode("chat_nosession")
    chat.send(r["id"], "which word?")
    st = _wait(r["id"])
    assert st["status"] == "idle", st["error"]
    assert "--resume" not in env.args()
    assert any(e["k"] == "info" and "no longer has this conversation's session" in e["x"] for e in st["entries"])
    assert "<earlier-conversation>" in env.prompt() and "remember kiwi" in env.prompt()


# ---- the policy ------------------------------------------------------------------------------------------------------
def test_every_studio_tool_has_a_policy_and_a_reason():
    rows = chat.policy_table()
    tools = set(chat.tool_specs())
    assert set(rows) == tools, (sorted(tools - set(rows)), sorted(set(rows) - tools))
    assert all(r["why"] for r in rows.values())
    must = {"cluster_monitor_kill": "confirm", "start_pipeline": "confirm", "stop_pipeline": "confirm",
            "create_pipeline": "confirm", "drop_pipeline": "confirm", "alter_pipeline": "confirm",
            "security_change_apply": "confirm", "workload_run": "confirm", "workload_start": "confirm",
            "sql_editor_execute": "confirm", "schema_explorer_analyze": "confirm", "run_sql": "confirm",
            "connection_save": "never", "connection_delete": "never", "use_connection": "never", "sas_viya_sign_in": "never",
            "settings_save": "never", "sql_editor_ask": "never", "restart_server": "never",
            "chat_start": "never", "chat_confirm": "never",
            "list_databases": "read", "schema_explorer_tables": "read", "cluster_monitor_data": "read", "security_users": "read"}
    assert {t: rows[t]["policy"] for t in must} == must
    assert chat.policy_of("run_sql", {"sql": "SELECT * FROM t"})[0] == "read"
    assert chat.policy_of("run_sql", {"sql": "WITH x AS (SELECT 1) SELECT * FROM x"})[0] == "read"
    for sql in ("SET GLOBAL x = 1", "ALTER TABLE t ADD c INT", "DELETE FROM t", "SELECT * INTO OUTFILE '/x' FROM t", ""):
        assert chat.policy_of("run_sql", {"sql": sql})[0] == "confirm", sql
    assert chat.policy_of("brand_new_tool")[0] == "confirm"           # unknown: asks first


def test_read_do_never_unknown_and_sas_ep(env, monkeypatch):
    conv = _conv()
    got = chat.tool_call(conv, "list_databases", {})                  # read: runs, no card
    assert not got["isError"] and '"tool": "list_databases"' in got["text"] and conv["actions"] == []
    got = chat.tool_call(conv, "run_sql", {"sql": "SELECT 1"})          # run_sql reading: runs
    assert not got["isError"] and conv["actions"] == []
    got = chat.tool_call(conv, "sql_editor_tab_new", {})                # do: runs and is listed
    a = conv["actions"][0]
    assert not got["isError"] and (a["tool"], a["policy"], a["status"], a["by"]) == ("sql_editor_tab_new", "do", "done", "claude")
    assert conv["entries"][-1]["k"] == "action"
    for name, args in (("connection_delete", {"name": "x"}), ("settings_save", {"changes": {}}), ("chat_send", {"chat_id": "x", "text": "y"})):
        got = chat.tool_call(conv, name, args)
        assert got["isError"] and "never run from the chat" in got["text"], name
    assert [n for n, _ in env.ran] == ["list_databases", "run_sql", "sql_editor_tab_new"]
    assert "No Studio tool" in chat.tool_call(conv, "no_such_tool", {})["text"]
    assert "bad arguments" in chat.tool_call(conv, "describe_table", {"nope": 1})["text"]
    # never PROFILE a SAS EP call, whatever tool carries it
    for sql in ("PROFILE SELECT * FROM sasepFunction('x')", "profile select * from t join EP.h0123456789ABCDEF0123456789ABCDEF_EP(a) e"):
        got = chat.tool_call(conv, "sql_editor_query", {"sql": sql})
        assert got["isError"] and "SAS Embedded Process" in got["text"], sql
    assert len(env.ran) == 3
    # the catalog: no never tool, the policy beside each
    cat = chat.catalog("pipeline")
    assert "start_pipeline(" in cat and "[confirm]" in cat and "connection_save" not in chat.catalog()
    assert "policy: confirm" in chat.tool_help("cluster_monitor_kill") and "never run" in chat.tool_help("connection_save")


def _in_thread(fn, *a):
    box = {}
    t = threading.Thread(target=lambda: box.update(got=fn(*a)), daemon=True)
    t.start()
    return t, box


def _pending(conv, s=10):
    t0 = time.time()
    while time.time() - t0 < s:
        p = [a for a in conv["actions"] if a["status"] == "pending"]
        if p and (conv["id"], p[0]["id"]) in chat._waiters:
            return p[0]
        time.sleep(0.02)
    raise AssertionError("no action waits")


def test_confirm_runs_only_when_the_user_confirms(env):
    conv = _conv()
    args = {"queries": [{"node_id": 1, "connection_id": 77}]}
    t, box = _in_thread(chat.tool_call, conv, "cluster_monitor_kill", args)
    a = _pending(conv)
    assert env.ran == [] and a["policy"] == "confirm" and "kills a query" in a["why"]
    assert "call_args" not in chat.status(conv["id"])["actions"][0]
    r = chat.confirm(conv["id"], a["id"], True)
    t.join(20)
    assert env.ran == [("cluster_monitor_kill", args)] and box["got"]["text"].startswith("The user confirmed.")
    assert (a["status"], a["by"]) == ("done", "user") and r["action"]["id"] == a["id"]
    with pytest.raises(ValueError, match="done already"):
        chat.confirm(conv["id"], a["id"], True)
    # declined: not run, and Claude is told not to try again
    t, box = _in_thread(chat.tool_call, conv, "drop_pipeline", {"pipeline_name": "p"})
    a = _pending(conv)
    chat.confirm(conv["id"], a["id"], False)
    t.join(20)
    assert len(env.ran) == 1 and box["got"]["isError"] and "declined" in box["got"]["text"] and a["status"] == "cancelled"
    # a write through run_sql is a card that shows the statement
    t, box = _in_thread(chat.tool_call, conv, "run_sql", {"sql": "ALTER TABLE t ADD c INT"})
    a = _pending(conv)
    assert a["sql"] == "ALTER TABLE t ADD c INT"
    chat.confirm(conv["id"], a["id"], True)
    t.join(20)
    assert env.ran[-1] == ("run_sql", {"sql": "ALTER TABLE t ADD c INT"})


def test_an_unanswered_card_times_out_waits_and_runs_when_confirmed_later(env):
    settings_store.set_many({"assistant.chat_confirm_s": 10})
    conv = _conv()
    t0 = time.time()
    t, box = _in_thread(chat.tool_call, conv, "brand_new_tool_x", {})          # not a tool: refused before a card
    t.join(5)
    assert "No Studio tool" in box["got"]["text"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(chat._specs["tools"], "brand_new_tool", {"description": "Makes a thing.", "inputSchema": {"properties": {"x": {}}}})
        mp.setattr(chat, "limits", lambda: {**_lim(), "confirm_seconds": 0.2})
        got = chat.tool_call(conv, "brand_new_tool", {"x": 5})                    # nobody classed it: a card
        assert got["isError"] and "has NOT run" in got["text"] and conv["actions"][0]["status"] == "pending"
        assert time.time() - t0 < 8
        chat.confirm(conv["id"], "a1", True)                                     # the turn waits no more: Studio runs it
        assert env.ran == [("brand_new_tool", {"x": 5})] and conv["actions"][0]["status"] == "done"
        block = chat.context_block(conv, {})
        assert "since your last answer the user confirmed, and Studio ran it (done): `brand_new_tool(x=5)`" in block
        assert "since your last answer" not in chat.context_block(conv, {})       # told once
        chat.tool_call(conv, "brand_new_tool", {"x": 6})
        chat._expire(conv, "not confirmed before the next message")
        assert conv["actions"][1]["status"] == "expired" and len(env.ran) == 1
        with pytest.raises(ValueError, match="expired"):
            chat.confirm(conv["id"], "a2", True)


_LIMITS = chat.limits


def _lim():
    return _LIMITS()


# ---- limits ----------------------------------------------------------------------------------------------------------
def test_limits_come_from_settings(env):
    assert chat.limits() == {"budget_usd": 3, "minutes": 15, "steps": 80, "total_usd": 30, "total_minutes": 240,
                             "total_steps": 1000, "confirm_seconds": 300, "idle_minutes": 20, "processes": 4}
    settings_store.set_many({"assistant.chat_budget_usd": 1, "assistant.chat_total_usd": 2})
    r = chat.start("one")
    st = _wait(r["id"])
    assert st["limits"]["budget_usd"] == 1 and _arg(env.args(), "--max-budget-usd") == "2"
    chat._convs[r["id"]]["cost_usd"] = 2.0                                       # the conversation has spent its budget
    chat._save(chat._convs[r["id"]])
    with pytest.raises(RuntimeError, match=r"budget of \$2 per conversation"):
        chat.send(r["id"], "two")
    chat._convs[r["id"]]["cost_usd"] = 0.01
    settings_store.set_many({"assistant.chat_total_usd": 30, "assistant.chat_max_turns": 5})
    env.mode("chat_slow")
    chat.send(r["id"], "read everything")
    st = _wait(r["id"])
    assert st["status"] == "stopped" and "limit of 5 steps per message" in st["error"]
    settings_store.set_many({"assistant.chat_max_turns": 80, "assistant.chat_minutes": 1})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(chat, "limits", lambda: {**_lim(), "minutes": 0.02})
        chat.send(r["id"], "read everything")
        st = _wait(r["id"])
    assert st["status"] == "stopped" and "time limit of 0.02 min per message" in st["error"]


def test_a_message_above_its_budget_is_pointed_out(env, monkeypatch):
    monkeypatch.setattr(chat, "limits", lambda: {**_lim(), "budget_usd": 0.005})
    r = chat.start("one")
    st = _wait(r["id"])
    assert st["entries"][-1]["k"] == "info" and "This message cost $0.01, above $0.005 per message" in st["entries"][-1]["x"]


# ---- from the CLI's MCP server through the bridge to a tool ------------------------------------------------------
def _post(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, None


def test_the_clis_mcp_server_reaches_studios_tools_behind_the_policy(env):
    env.mode("chat_tool", {"name": "list_databases", "arguments": {}})
    r = chat.start("which databases?")
    st = _wait(r["id"])
    a = env.args()
    cfg = json.loads(Path(_arg(a, "--mcp-config")).read_text(encoding="utf-8")) if Path(_arg(a, "--mcp-config")).exists() else None
    assert [e["k"] for e in st["entries"]] == ["user", "tool", "text"] and st["entries"][1]["x"] == "studio · list_databases()"
    assert "ok; tools: tools, help, call" in st["entries"][2]["x"] and "list_databases" in st["entries"][2]["x"]
    assert cfg is None or "SINGLESTORE_MCP_CHAT_BRIDGE" in json.dumps(cfg)
    # never: refused in Studio, shown as the step's error
    env.mode("chat_tool", {"name": "connection_delete", "arguments": {"name": "x"}})
    chat.send(r["id"], "delete the connection x")
    st = _wait(r["id"])
    assert [n for n, _ in env.ran] == ["list_databases"] and [e["k"] for e in st["entries"]][-3:] == ["tool", "err", "text"]
    assert "never run from the chat" in st["entries"][-2]["x"]
    # do: listed in the conversation
    env.mode("chat_tool", {"name": "sql_editor_tab_new", "arguments": {}})
    chat.send(r["id"], "open a new SQL tab")
    st = _wait(r["id"])
    assert [(x["tool"], x["status"]) for x in st["actions"]] == [("sql_editor_tab_new", "done")]
    assert [e["k"] for e in st["entries"]][-3:] == ["tool", "action", "text"]


def test_a_confirm_card_through_the_cli_waits_for_the_user(env):
    env.mode("chat_tool", {"name": "stop_pipeline", "arguments": {"pipeline_name": "orders_kafka"}})
    r = chat.start("stop the orders pipeline")
    conv = chat._convs[r["id"]]
    a = _pending(conv, 30)
    assert chat.status(r["id"])["waiting"] == 1 and env.ran == []
    chat.confirm(r["id"], a["id"], True)
    st = _wait(r["id"])
    assert env.ran == [("stop_pipeline", {"pipeline_name": "orders_kafka"})]
    assert st["actions"][0]["status"] == "done" and "The user confirmed." in st["entries"][-1]["x"]


def test_the_bridge_takes_no_page_and_no_other_token(env):
    port = chat._bridge_port()
    base = f"http://127.0.0.1:{port}"
    assert _post(f"{base}/chat-bridge/not-a-token", {"op": "tools"})[0] == 403
    conv = _conv()
    conv["status"] = "running"
    lp = {"conv": conv, "busy": False}
    chat._bridge["tok-1"] = lp
    try:
        assert _post(f"{base}/chat-bridge/tok-1", {"op": "tools"})[0] == 403          # no message is being answered
        lp["busy"] = True
        assert "start_pipeline" in _post(f"{base}/chat-bridge/tok-1", {"op": "tools", "filter": "pipeline"})[1]["text"]
        assert "policy: confirm" in _post(f"{base}/chat-bridge/tok-1", {"op": "help", "name": "drop_pipeline"})[1]["text"]
        assert _post(f"{base}/chat-bridge/tok-1", {"op": "tools"}, {"Origin": base})[0] == 403    # a browser page
        assert _post(f"{base}/other/tok-1", {"op": "tools"})[0] == 403
    finally:
        chat._bridge.pop("tok-1", None)


# ---- the account and the model ---------------------------------------------------------------------------------------
def test_the_company_account_gets_its_env_never_another_login_and_never_in_files(env, monkeypatch):
    settings_store.set_many({"assistant.account": "company"})
    with pytest.raises(RuntimeError, match="no company account"):
        chat.start("hello")
    assert chat.listing()["chats"] == []                                          # nothing made, nothing sent
    monkeypatch.setenv(ca.COMPANY_ENV_VAR, json.dumps({"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": SECRET}))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://another-account.example")
    monkeypatch.setenv("SINGLESTORE_PASSWORD", "cluster-pw")
    monkeypatch.setenv("MY_API_TOKEN", "tok")
    r = chat.start("hello")
    st = _wait(r["id"])
    got = env.procenv()
    assert st["account"] == "company" and got["ANTHROPIC_FOUNDRY_RESOURCE"] == SECRET and got["CLAUDE_CODE_USE_FOUNDRY"] == "1"
    assert "ANTHROPIC_BASE_URL" not in got and "SINGLESTORE_PASSWORD" not in got and "MY_API_TOKEN" not in got
    assert "the company's account" in env.prompt()
    for f in env.home.rglob("*"):                                                 # never written: state, entries, stream
        if f.is_file():
            assert SECRET not in f.read_text(encoding="utf-8", errors="replace"), f
    assert SECRET not in json.dumps(chat.info())
    # a conversation never changes account: Settings back to default, the conversation stays on company
    settings_store.set_many({"assistant.account": "default"})
    chat.send(r["id"], "again")
    _wait(r["id"])
    assert env.procenv().get("ANTHROPIC_FOUNDRY_RESOURCE") == SECRET and chat.load(r["id"])["account"] == "company"
    monkeypatch.delenv(ca.COMPANY_ENV_VAR)                                        # the account went away: refused
    chat.shutdown()
    with pytest.raises(RuntimeError, match="never changes account"):
        chat.send(r["id"], "and now?")


def test_the_company_env_from_the_accounts_file_and_an_unknown_account(env):
    env.home.mkdir(parents=True, exist_ok=True)
    (env.home / "claude_accounts.json").write_text(json.dumps(
        {"company": {"label": "Foundry", "env": {"ANTHROPIC_FOUNDRY_RESOURCE": SECRET}, "model": "haiku"},
         "gpu": {"endpoint": "http://localhost:11434", "models": ["qwen3:8b"], "kind": "open"}}), encoding="utf-8")
    assert ca.company_env() == {"ANTHROPIC_FOUNDRY_RESOURCE": SECRET} and ca.account_names() == ("default", "company", "gpu")
    rows = {r["account"]: r for r in ca.accounts_info()["accounts"]}
    assert rows["company"]["available"] and rows["company"]["label"] == "the company's account (Foundry)"
    assert rows["gpu"]["models"] == ["qwen3:8b"] and rows["gpu"]["kind"] == "open"
    assert SECRET not in json.dumps(ca.accounts_info())
    env_ = ca.account_env("gpu", {"ANTHROPIC_API_KEY": "k", "PATH": "x"})
    assert env_["ANTHROPIC_BASE_URL"] == "http://localhost:11434" and env_["ANTHROPIC_MODEL"] == "qwen3:8b" and env_["ANTHROPIC_API_KEY"] == ""
    assert ca.chat_actions("gpu") == "ask" and ca.effort_for("gpu") is None
    settings_store.set_many({"assistant.account": "nobody"})
    with pytest.raises(RuntimeError, match="no Claude account 'nobody'"):
        chat.start("hello")


def test_an_open_model_asks_first_for_every_action(env):
    env.home.mkdir(parents=True, exist_ok=True)
    (env.home / "claude_accounts.json").write_text(json.dumps(
        {"gpu": {"endpoint": "http://localhost:11434", "models": ["qwen3:8b"], "kind": "open"},
         "ro": {"endpoint": "http://localhost:11434", "models": ["m"], "may": {"chat_actions": "off"}}}), encoding="utf-8")
    conv = _conv("gpu")
    t, box = _in_thread(chat.tool_call, conv, "sql_editor_tab_new", {})          # do -> a card on an open model
    a = _pending(conv)
    assert a["policy"] == "confirm" and "asks you first" in a["why"]
    chat.confirm(conv["id"], a["id"], False)
    t.join(10)
    ro = _conv("ro")
    assert "may only read" in chat.tool_call(ro, "sql_editor_tab_new", {})["text"]
    assert not chat.tool_call(ro, "list_databases", {})["isError"]


def test_the_model_settings_the_account_default_and_a_conversations_pick(env):
    settings_store.set_many({"assistant.model": "opus", "assistant.effort": "high"})
    r = chat.start("hello")
    st = _wait(r["id"])
    assert _arg(env.args(), "--model") == "opus" and _arg(env.args(), "--effort") == "high" and st["model"] == "fake-opus"
    d = chat.set_model(r["id"], "haiku")                                          # the conversation's own pick
    assert d["model_pick"] == "haiku" and "haiku" in d["message"]
    chat.send(r["id"], "again")
    st = _wait(r["id"])
    assert _arg(env.args(), "--model") == "haiku" and st["model"] == "fake-haiku" and len(env.started()) == 2
    with pytest.raises(ValueError, match="model is default"):
        chat.set_model(r["id"], "gpt-9")
    # "Account default": the account's model in claude_accounts.json, else Claude Code's own (no --model)
    settings_store.set_many({"assistant.model": "default"})
    assert ca.model_for("default") == ""
    env.home.mkdir(parents=True, exist_ok=True)
    (env.home / "claude_accounts.json").write_text(json.dumps({"default": {"model": "haiku"}}), encoding="utf-8")
    assert ca.model_for("default") == "haiku" and ca.model_for("default", "opus") == "opus"
    r2 = chat.start("new one", model="")
    _wait(r2["id"])
    assert _arg(env.args(), "--model") == "haiku"


def test_the_in_view_assistants_use_the_same_account_and_model(env, monkeypatch):
    from singlestore_mcp import assistant

    monkeypatch.setattr(assistant, "find_claude", lambda: "claude-fake")
    settings_store.set_many({"assistant.model": "haiku"})
    assert assistant._profile("balanced") == ("haiku", "medium") and assistant._profile("thorough") == ("opus", "high")
    env.home.mkdir(parents=True, exist_ok=True)
    (env.home / "claude_accounts.json").write_text(json.dumps(
        {"gpu": {"endpoint": "http://localhost:11434", "models": ["qwen3:8b"]}}), encoding="utf-8")
    settings_store.set_many({"assistant.account": "gpu"})
    assert assistant._profile("thorough") == ("qwen3:8b", None) and assistant._signature("fast")[1] == "gpu"
    settings_store.set_many({"assistant.account": "company"})
    st = assistant.status()
    assert not st["available"] and "company account" in st["reason"]
    with pytest.raises(LookupError, match="company account"):
        assistant.ask("ed1", "q?", lambda *a: None)


def test_server_mode_with_assistants_off_starts_nothing(env, monkeypatch):
    monkeypatch.setattr(server_mode, "assistant_enabled", lambda: False)
    d = chat.info()
    assert not d["enabled"] and d["reason"] == server_mode.ASSISTANT_OFF
    with pytest.raises(server_mode.FeatureOff):
        chat.start("hello")
    assert chat.warm()["warm"] is False and env.started() == [] and chat.listing()["chats"] == []


def test_stream_lines_and_secrets(env):
    conv = _conv()
    chat.take_event(conv, {"type": "system", "subtype": "init", "model": "m", "session_id": "s9",
                           "mcp_servers": [{"name": "studio", "status": "failed"}]})
    chat.take_event(conv, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "The password=abc123 is in the log\n\n| a |\n|---|\n| 1 |"},
        {"type": "tool_use", "id": "t1", "name": "mcp__studio__call", "input": {"name": "describe_table", "arguments": {"table": "t", "database": "d"}}}]}})
    chat.take_event(conv, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                                                                  "content": [{"type": "text", "text": "not allowed"}]}]}})
    chat.take_event(conv, {"type": "result", "is_error": False, "total_cost_usd": 0.25, "num_turns": 4, "result": "x"})
    got = [(e["k"], e["x"]) for e in conv["entries"]]
    assert got[0][0] == "err" and "did not connect" in got[0][1]
    assert got[1][0] == "text" and "abc123" not in got[1][1] and "| a |" in got[1][1]
    assert got[2:] == [("tool", "studio · describe_table(table=t, database=d)"), ("err", "not allowed")]
    assert conv["session_id"] == "s9" and conv["cost_usd"] == 0.25 and conv["steps"] == 1


def test_the_real_tools_run_through_the_mcp_server(env, monkeypatch):
    monkeypatch.undo()                                     # the real run_tool (settings_data reads only local files)
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(env.home))
    conv = _conv()
    got = chat.tool_call(conv, "settings_data", {})
    assert not got["isError"] and "assistant.chat_minutes" in got["text"]
    assert os.environ.get("SINGLESTORE_MCP_HOME") == str(env.home)


def test_settings_offer_this_pcs_accounts_and_refuse_another(env, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from singlestore_mcp.apps import settings as view

    monkeypatch.setenv(ca.COMPANY_ENV_VAR, json.dumps({"ANTHROPIC_FOUNDRY_RESOURCE": SECRET}))
    d = view.collect()
    item = next(s for s in d["settings"] if s["key"] == "assistant.account")
    assert item["kind"] == "choice" and [c["value"] for c in item["choices"]] == ["default", "company"]
    assert "company account (set up" in d["notes"]["assistant"] and SECRET not in json.dumps(d)
    keys = {s["key"] for s in d["settings"]}
    assert {"assistant.chat_minutes", "assistant.chat_max_turns", "assistant.chat_budget_usd",
            "assistant.chat_total_usd", "assistant.chat_confirm_s"} <= keys
    view.settings_save({"assistant.account": "company"})
    assert ca.chosen_account() == "company"
    with pytest.raises((ValueError, ToolError)):
        view.settings_save({"assistant.account": "nobody"})
    assert ca.chosen_account() == "company"
    assert SECRET not in (env.home / "settings.json").read_text(encoding="utf-8")
