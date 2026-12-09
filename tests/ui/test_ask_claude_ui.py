"""Ask Claude without a host chat (2026-12-09: a colleague got "Error: Couldn't send the message to the chat" from Ask
Claude in the Schema Explorer and the Pipeline Monitor): in the browser view and in the Workspace the question goes to
Studio's own Chat view, is sent there as the user's message and gets an answer. When the Chat can't answer, the reason
shows with a way to Settings and nothing is sent. Offline: offline_studio.py (OFFLINE_ASK: fixed schema and pipeline
data) with the fake Claude Code CLI (tests/fake_claude.py) - never Claude, never a cluster."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from support import remove_links, seed_home, server_env
from uihelpers import app_frame, find_frame, text, wait_js

pytestmark = pytest.mark.ui

FAKE = str(Path(__file__).parent.parent / "fake_claude.py")


@pytest.fixture
def studio(tmp_path, sql_dir):
    home = tmp_path / "s2home"
    home.mkdir()
    seed_home(home)
    ctl = tmp_path / "ctl.json"
    ctl.write_text(json.dumps({"mode": "chat"}), encoding="utf-8")
    env = server_env(home, sql_dir)
    env.update({"SINGLESTORE_MCP_CLAUDE": json.dumps([sys.executable, FAKE]), "FAKE_CLAUDE_CTL": str(ctl),
                "SINGLESTORE_MCP_CHAT_WARM": "0", "OFFLINE_ASK": "1"})
    for k in ("SINGLESTORE_MCP_CLAUDE_ACCOUNT", "SINGLESTORE_MCP_CLAUDE_COMPANY_ENV"):
        env.pop(k, None)
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("offline_studio.py"))], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    base = proc.stdout.readline().strip()  # type: ignore[union-attr]
    assert base.startswith("http://127.0.0.1:"), base
    yield lambda tool, args: f"{base}?{urllib.parse.urlencode({'tool': tool, 'args': json.dumps(args)})}", home
    proc.kill()
    proc.wait(10)
    remove_links(home)


def _chat_answered(f: Any, words: str) -> None:
    js = f"(() => {{ const l = document.getElementById('ch-log'); return !!l && /You said:/.test(l.innerText) && l.innerText.includes({json.dumps(words)}); }})()"
    assert wait_js(f, js, 60), text(f)[:1500]
    log = f.evaluate("document.getElementById('ch-log').innerText")
    assert "orders" in log                                           # the fake answer's Markdown table
    assert f.evaluate("!!document.querySelector('#ch-log .ch-user')")  # shown as the user's own message


def _ask_in_browser_view(page: Any, url: str, ready: str, click: Any, words: str) -> None:
    page.goto(url, wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, ready, 30), text(f)[:800]
    with page.context.expect_page(timeout=30000) as opened:
        click(f)
    chat_page = opened.value
    chat_page.wait_for_load_state("domcontentloaded")
    c = app_frame(chat_page, 30)
    _chat_answered(c, words)
    chat_page.close()


def test_ask_claude_in_the_schema_explorer_goes_to_the_chat_in_the_browser_view(ui, studio) -> None:
    page, errors = ui
    url, _ = studio
    _ask_in_browser_view(page, url("schema_explorer", {"database": "SASDP", "table": "customers"}),
                         "!!document.querySelector('button.s2-ask')",
                         lambda f: f.locator("button.s2-ask", has_text="Ask Claude").first.click(),
                         "SASDP")
    assert "Couldn't send the message" not in text(app_frame(page, 5))
    assert not [e for e in errors.drain() if "offline" not in e]


def test_ask_claude_in_the_pipeline_monitor_goes_to_the_chat_in_the_browser_view(ui, studio) -> None:
    page, errors = ui
    url, _ = studio
    _ask_in_browser_view(page, url("pipeline_monitor", {}), "document.body.innerText.includes('orders_feed')",
                         lambda f: f.locator(".pm-err button.s2-ask").click(),
                         "orders_feed")
    assert not [e for e in errors.drain() if "offline" not in e]


def test_ask_claude_in_the_workspace_switches_to_the_chat(ui, studio) -> None:
    page, errors = ui
    url, _ = studio

    def route(r: Any) -> None:                 # the Workspace's opening result, without a cluster: on Pipelines
        try:
            name = json.loads(r.request.post_data or "{}").get("name")
        except ValueError:
            name = ""
        if name == "sql_editor":
            data = {"databases": ["SASDP"], "database": "SASDP", "sql": None, "view": "pipelines", "table": None,
                    "connection_error": None, "features": {}, "prefs": {"theme": "host"}}
            r.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"content": [{"type": "text", "text": "ok"}], "structuredContent": data}))
        else:
            r.continue_()

    page.route("**/call", route)
    page.goto(url("sql_editor", {"view": "pipelines"}), wait_until="domcontentloaded")
    pm = find_frame(page, "Pipeline Monitor", 40)
    assert wait_js(pm, "document.body.innerText.includes('orders_feed')", 30), text(pm)[:800]
    pm.locator(".pm-err button.s2-ask").click()
    c = find_frame(page, "Chat", 40)
    _chat_answered(c, "orders_feed")
    ws = find_frame(page, "SAS SpeedyStore Studio · Workspace", 10)              # the Chat is the view in front
    shown = ws.evaluate("[...document.querySelectorAll('iframe')].filter((f) => !f.hidden).map((f) => f.title).join('|')")
    assert shown == "Chat with Claude", shown
    # the context chips: the view the question came from
    assert wait_js(c, "document.querySelector('#ch-log .ch-user')?.innerText.includes('Pipeline Monitor')", 10), text(c)[:800]
    errors.drain()  # the Workspace's other offline reads (SQL Editor state, SAS) aren't this test's subject


def test_ask_claude_says_why_when_the_chat_cannot_answer(ui, studio) -> None:
    page, errors = ui
    url, home = studio
    path = home / "settings.json"
    stored = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"version": 1, "values": {}}
    stored.setdefault("values", {})["assistant.account"] = "company"   # this PC has no company account
    path.write_text(json.dumps(stored), encoding="utf-8")
    page.goto(url("pipeline_monitor", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "document.body.innerText.includes('orders_feed')", 30), text(f)[:800]
    before = len(page.context.pages)
    f.locator(".pm-err button.s2-ask").click()
    assert wait_js(f, "document.querySelector('.s2-toast.err')?.innerText.includes(\"isn't available\")", 15), text(f)[-800:]
    toast = f.locator(".s2-toast.err")
    assert "company account" in toast.inner_text() and toast.get_by_role("button", name="Open Settings").is_visible()
    assert len(page.context.pages) == before                         # nothing opened, nothing sent
    assert not [e for e in errors.drain() if "offline" not in e and "company" not in e]
