"""LLM servers in Settings > Assistant (2026-12-09: "legg til støtte for bruk av LLM på egen pc og ekstern server på samme
måte som for Migration app'en"), and Ask Claude's hand-off to the Chat view when there is no host chat. Offline: a fake
model server on 127.0.0.1 (answers /v1/models, records the Authorization header), the fake Claude Code CLI
(tests/fake_claude.py) and an in-memory credential store - never the OS keyring, never Claude.

- saving: names, addresses (localhost for this PC, https for an external server, no user:password in a URL), models;
- the key goes to the credential store only: never in claude_accounts.json, settings.json, a tool result, the page's
  data or a log - the page sees "set" / "not set";
- Test connection: the server answers and has the model / lacks it / doesn't answer / refuses the key; the default
  account without Claude Code;
- the environment of a Chat process and an in-app answer on each choice (default, company, this PC, external);
- remove (key too; Settings back to the PC's login), server mode (no "this PC"), the in-app assistant refused when the
  server is down;
- the hand-off: refused with the reason when the Chat can't answer, kept once, taken by the Chat (studio_chat)."""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from singlestore_mcp import chat, connections, server_mode, settings_store
from singlestore_mcp import claude_accounts as ca

FAKE = str(Path(__file__).with_name("fake_claude.py"))
KEY = "sk-test-0123456789-SECRET"


class FakeLLM:
    """An Anthropic-compatible model server's model list: GET /v1/models; with ``key`` set, 401 without it."""

    def __init__(self, models=("qwen3:8b", "llama3.1:8b"), key: str | None = None):
        self.models, self.key, self.auth = list(models), key, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def do_GET(self):  # noqa: N802
                outer.auth.append(self.headers.get("Authorization"))
                if outer.key and self.headers.get("Authorization") != f"Bearer {outer.key}":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/v1/models":
                    body = json.dumps({"data": [{"id": m} for m in outer.models]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(home))
    monkeypatch.setenv("SINGLESTORE_MCP_CLAUDE", json.dumps([sys.executable, FAKE]))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "chat")
    monkeypatch.setenv("FAKE_CLAUDE_ENVFILE", str(tmp_path / "env.json"))
    monkeypatch.setenv("SINGLESTORE_MCP_CHAT_WARM", "0")
    monkeypatch.delenv(ca.COMPANY_ENV_VAR, raising=False)
    monkeypatch.delenv("SINGLESTORE_MCP_SERVER_MODE", raising=False)
    for s in settings_store.SPECS:
        if s.env:
            monkeypatch.delenv(s.env, raising=False)
    settings_store._cache.update(path=None, mtime=None, values={})
    monkeypatch.setattr(server_mode, "assistant_enabled", lambda: True)
    monkeypatch.setattr(chat, "_active_connection", lambda: "lab")
    store: dict[str, str] = {}                      # the credential store, in memory
    monkeypatch.setattr(connections, "get_password", lambda name: store.get(name))
    monkeypatch.setattr(connections, "set_password", lambda name, pw: store.__setitem__(name, pw))
    monkeypatch.setattr(connections, "delete_password", lambda name: store.pop(name, None))
    ca._ready.clear()
    servers: list[FakeLLM] = []

    def llm(**kw):
        s = FakeLLM(**kw)
        servers.append(s)
        return s

    yield type("Env", (), {"home": home, "store": store, "llm": staticmethod(llm),
                           "procenv": lambda self=None: json.loads((tmp_path / "env.json").read_text(encoding="utf-8"))})()
    for s in servers:
        s.close()
    chat.shutdown()
    chat._convs.clear()
    chat._turns.clear()
    chat._handoffs.clear()


def _files_text(home: Path) -> str:
    return "\n".join(f.read_text(encoding="utf-8", errors="replace") for f in home.rglob("*") if f.is_file())


def _wait(cid, s=60):
    t0 = time.time()
    while time.time() - t0 < s:
        st = chat.status(cid)
        if not st["active"]:
            return st
        time.sleep(0.1)
    raise AssertionError("still answering")


# ---- saving ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("args", "match"), [
    ({"account": "default", "endpoint": "http://localhost:11434", "model": "m"}, "name"),
    ({"account": "Bad Name", "endpoint": "http://localhost:11434", "model": "m"}, "name"),
    ({"account": "x", "endpoint": "ftp://localhost:11434", "model": "m"}, "URL"),
    ({"account": "x", "endpoint": "http://user:pw@localhost:11434", "model": "m"}, "URL"),
    ({"account": "x", "endpoint": "https://llm.example.com", "model": "m", "reach": "pc"}, "localhost"),
    ({"account": "x", "endpoint": "http://llm.example.com", "model": "m", "reach": "network"}, "https"),
    ({"account": "x", "endpoint": "http://localhost:11434", "model": ""}, "Name the model"),
    ({"account": "x", "endpoint": "http://localhost:11434", "model": "bad model;"}, "model name"),
    ({"account": "x", "endpoint": "http://localhost:11434", "model": "m", "reach": "moon"}, "Where"),
])
def test_save_refuses_bad_names_addresses_and_models(env, args, match):
    a = dict(args)
    with pytest.raises(ValueError, match=match):
        ca.endpoint_save(a.pop("account"), a.pop("endpoint"), a.pop("model"), **a)
    assert not ca.accounts_file().exists()


def test_an_llm_on_this_pc_is_saved_tested_and_used_by_chat_and_ask_claude(env):
    llm = env.llm()
    row = ca.endpoint_save("local", llm.url, "qwen3:8b", reach="pc", label="Ollama here", models="llama3.1:8b")
    assert row["reach"] == "pc" and row["models"] == ["qwen3:8b", "llama3.1:8b"] and not row["needs_key"] and row["available"]
    saved = json.loads(ca.accounts_file().read_text(encoding="utf-8"))["local"]
    assert saved["endpoint"] == llm.url and saved["credential"] == "none" and saved["kind"] == "open"
    assert ca.account_names() == ("default", "company", "local")

    t = ca.check_account("local")                                   # Test connection: answers, has the model
    assert t["ok"] and "qwen3:8b" in t["server_models"] and "answers" in t["message"]
    llm.models = ["other:1b"]
    ca._ready.clear()
    t = ca.check_account("local")
    assert not t["ok"] and "has no model qwen3:8b" in t["message"] and "other:1b" in t["message"]
    llm.models = ["qwen3:8b"]

    settings_store.set_many({"assistant.account": "local"})
    r = chat.start("which tables?")                                 # the Chat: Claude Code pointed at the server
    _wait(r["id"])
    got = env.procenv()
    assert got["ANTHROPIC_BASE_URL"] == llm.url and got["ANTHROPIC_MODEL"] == "qwen3:8b"
    assert got["ANTHROPIC_AUTH_TOKEN"] == "none" and got["ANTHROPIC_API_KEY"] == ""
    assert chat.load(r["id"])["account"] == "local"

    from singlestore_mcp import assistant

    # every in-app answer (Query History, Compare, SQL Editor Plan, the chat panels): the same account and model
    _, account, model, effort = assistant._signature("balanced")
    assert (account, model, effort) == ("local", "qwen3:8b", None)
    built = ca.account_env(account, {"PATH": "x", "ANTHROPIC_BASE_URL": "https://elsewhere"}, model)
    assert built["ANTHROPIC_BASE_URL"] == llm.url and built["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "qwen3:8b"
    assistant._endpoint_ready("fast")                               # the server answers: no refusal


def test_an_address_ending_in_v1_is_kept_without_it(env):
    """OpenAI-style http://host:11434/v1 would make Claude Code and the model check ask /v1/v1/... (404)"""
    llm = env.llm()
    row = ca.endpoint_save("local", llm.url + "/v1/", "qwen3:8b", reach="pc")
    assert row["endpoint"] == llm.url
    assert json.loads(ca.accounts_file().read_text(encoding="utf-8"))["local"]["endpoint"] == llm.url
    data = json.loads(ca.accounts_file().read_text(encoding="utf-8"))   # saved by an older version, with /v1
    data["local"]["endpoint"] = llm.url + "/V1"
    ca.accounts_file().write_text(json.dumps(data), encoding="utf-8")
    ca._ready.clear()
    assert ca.endpoint_accounts()["local"]["endpoint"] == llm.url
    assert "qwen3:8b" in ca.endpoint_models("local")


def test_an_external_servers_key_is_kept_only_in_the_credential_store(env, caplog):
    from singlestore_mcp.apps import settings as view

    caplog.set_level(logging.DEBUG)
    llm = env.llm(key=KEY)
    res = view.settings_llm_save("gpu", llm.url, "qwen3:8b", reach="network", label="Team GPU", needs_key=True, key=KEY,
                                 use=True)
    page = json.dumps(res.structured_content) + " ".join(c.text for c in res.content)
    assert KEY not in page and "API key set" in page
    assert env.store == {"claude-account:gpu": KEY}
    assert KEY not in _files_text(env.home)                          # not in claude_accounts.json nor settings.json
    assert ca.chosen_account() == "gpu"
    row = next(s for s in view.collect()["llm"]["servers"] if s["account"] == "gpu")
    assert row["needs_key"] and row["has_key"] and row["reach"] == "network" and KEY not in json.dumps(view.collect())

    t = view.settings_llm_test("gpu")                                # the key goes to the server as a Bearer token
    assert t.structured_content["ok"] and llm.auth[-1] == f"Bearer {KEY}" and KEY not in json.dumps(t.structured_content)
    env_ = ca.process_env("gpu", "qwen3:8b")
    assert env_["ANTHROPIC_AUTH_TOKEN"] == KEY and env_["ANTHROPIC_BASE_URL"] == llm.url

    # editing without a key keeps the stored one; a wrong key: refused by the server, said plainly, never echoed
    view.settings_llm_save("gpu", llm.url, "qwen3:8b", reach="network", label="Team GPU", needs_key=True, key="")
    assert env.store["claude-account:gpu"] == KEY
    view.settings_llm_key("gpu", "wrong-key")
    ca._ready.clear()
    t = view.settings_llm_test("gpu").structured_content
    assert not t["ok"] and "does not answer" in t["message"] and "wrong-key" not in json.dumps(t)
    view.settings_llm_key("gpu", "")                                 # forgotten: not usable, and the page says why
    assert "claude-account:gpu" not in env.store
    row = next(s for s in view.collect()["llm"]["servers"] if s["account"] == "gpu")
    assert not row["has_key"] and not row["available"] and "API key" in row["why"]
    assert not view.settings_llm_test("gpu").structured_content["ok"]
    assert KEY not in caplog.text and "wrong-key" not in caplog.text


def test_a_server_that_does_not_answer_refuses_the_chat_and_ask_claude(env):
    from singlestore_mcp import assistant

    llm = env.llm()
    ca.endpoint_save("local", llm.url, "qwen3:8b")
    llm.close()
    settings_store.set_many({"assistant.account": "local"})
    t = ca.check_account()
    assert not t["ok"] and "does not answer" in t["message"] and "ollama serve" in t["message"]
    with pytest.raises(RuntimeError, match="does not answer"):
        chat.handoff_put("explain this table")
    with pytest.raises(RuntimeError, match="does not answer"):
        chat.start("hello")
    with pytest.raises(LookupError, match="does not answer"):
        assistant.ask("ed1", "q?", lambda *a: None)
    assert chat.listing()["chats"] == []


def test_remove_a_server_forgets_its_key_and_settings_go_back_to_the_pcs_login(env):
    from singlestore_mcp.apps import settings as view

    llm = env.llm()
    view.settings_llm_save("gpu", llm.url, "qwen3:8b", reach="network", needs_key=True, key=KEY, use=True)
    res = view.settings_llm_delete("gpu")
    assert "back on this PC's Claude login" in res.content[0].text
    assert ca.chosen_account() == "default" and env.store == {} and "gpu" not in ca.account_names()
    with pytest.raises(ValueError, match="No LLM server"):
        ca.endpoint_delete("gpu")


def test_the_default_and_company_accounts_test_without_a_model_call(env, monkeypatch):
    from singlestore_mcp import assistant

    assert ca.check_account("default")["ok"]                         # the fake CLI is "installed"
    t = ca.check_account("company")
    assert not t["ok"] and "no company account" in t["message"]
    monkeypatch.setenv(ca.COMPANY_ENV_VAR, json.dumps({"CLAUDE_CODE_USE_FOUNDRY": "1"}))
    assert ca.check_account("company")["ok"]
    monkeypatch.setattr(assistant, "find_claude", lambda: None)
    t = ca.check_account("default")
    assert not t["ok"] and "isn't installed" in t["message"]


def test_server_mode_offers_no_llm_on_this_pc(env, monkeypatch):
    from singlestore_mcp.apps import settings as view

    llm = env.llm()
    ca.endpoint_save("local", llm.url, "qwen3:8b", reach="pc")
    monkeypatch.setenv("SINGLESTORE_MCP_SERVER_MODE", "1")
    with pytest.raises(ValueError, match="server"):
        ca.endpoint_save("local2", llm.url, "qwen3:8b", reach="pc")
    ok, why = ca.available("local")
    assert not ok and "localhost there is the server" in why
    d = view.collect()["llm"]
    assert [r["value"] for r in d["reaches"]] == ["network"] and d["pc_note"] and "encrypted" in d["key_store"]
    # an external server's key: the Studio's secrets store (connections.set_password - the hub's key in server mode)
    ca.endpoint_save("gpu", llm.url, "qwen3:8b", reach="network", needs_key=True, key=KEY)
    assert env.store["claude-account:gpu"] == KEY and KEY not in _files_text(env.home)


def test_settings_tools_are_refused_when_the_assistants_are_off(env, monkeypatch):
    from singlestore_mcp.apps import settings as view

    monkeypatch.setattr(server_mode, "assistant_enabled", lambda: False)
    assert view.collect()["llm"]["enabled"] is False
    with pytest.raises(PermissionError):
        view.settings_llm_save("local", "http://localhost:11434", "m")


# ---- Ask Claude without a host chat: the hand-off to the Chat view ----------------------------------------------------
def test_handoff_is_kept_once_and_taken_by_the_chat_view(env):
    from singlestore_mcp.apps import chat as view

    res = view.chat_handoff("Tell me about the SingleStore table SASDP.customers")
    hid = res.structured_content["id"]
    opened = view.studio_chat(handoff=hid).structured_content      # the browser view: the Chat opens with the id
    assert opened["prompt"] == "Tell me about the SingleStore table SASDP.customers" and not opened["handoff_gone"]
    again = view.studio_chat(handoff=hid).structured_content       # a reload never sends it twice
    assert again["prompt"] == "" and again["handoff_gone"]
    hid2 = view.chat_handoff("second").structured_content["id"]   # the Workspace: the Chat takes it by id
    assert view.chat_handoff_take(hid2).structured_content["prompt"] == "second"
    assert view.chat_handoff_take(hid2).structured_content["prompt"] == ""


def test_handoff_is_refused_with_the_reason_when_the_chat_cannot_answer(env, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from singlestore_mcp.apps import chat as view

    settings_store.set_many({"assistant.account": "company"})
    with pytest.raises(ToolError, match="Settings > Assistant > Claude account.*no company account"):
        view.chat_handoff("hello")
    settings_store.set_many({"assistant.account": "default"})
    monkeypatch.delenv("SINGLESTORE_MCP_CLAUDE")
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(ToolError, match="isn't installed"):
        view.chat_handoff("hello")
    assert chat._handoffs == {}
