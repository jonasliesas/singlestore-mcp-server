"""Chat view, offline: the real page in offline_studio.py with the fake Claude Code CLI (tests/fake_claude.py) - never
Claude. A message is sent, the streamed answer shows as Markdown; then the fake CLI calls a confirm tool through the
bridge, the card waits with Confirm / Decline, and Decline runs nothing. A reload shows the conversation again."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest
from support import remove_links, seed_home, server_env
from uihelpers import app_frame, text, wait_js

pytestmark = pytest.mark.ui

FAKE = str(Path(__file__).parent.parent / "fake_claude.py")
KILL = {"name": "cluster_monitor_kill", "arguments": {"queries": [{"node_id": 1, "connection_id": 77}]}}


@pytest.fixture
def studio(tmp_path, sql_dir):
    home = tmp_path / "s2home"
    home.mkdir()
    seed_home(home)
    ctl = tmp_path / "ctl.json"
    ctl.write_text(json.dumps({"mode": "chat"}), encoding="utf-8")
    env = server_env(home, sql_dir)
    env.update({"SINGLESTORE_MCP_CLAUDE": json.dumps([sys.executable, FAKE]), "FAKE_CLAUDE_CTL": str(ctl),
                "SINGLESTORE_MCP_CHAT_WARM": "0"})
    for k in ("SINGLESTORE_MCP_CLAUDE_ACCOUNT", "SINGLESTORE_MCP_CLAUDE_COMPANY_ENV"):
        env.pop(k, None)
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("offline_studio.py"))], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    base = proc.stdout.readline().strip()  # type: ignore[union-attr]
    assert base.startswith("http://127.0.0.1:"), base
    url = f"{base}?{urllib.parse.urlencode({'tool': 'studio_chat', 'args': '{}'})}"
    yield url, lambda mode, call=None: ctl.write_text(json.dumps({"mode": mode, "call": call}), encoding="utf-8")
    proc.kill()
    proc.wait(10)
    remove_links(home)


def _send(f, words: str) -> None:
    box = f.locator("#ch-input")
    box.fill(words)
    box.press("Enter")


def test_chat_streams_an_answer_and_a_confirm_card_waits_for_the_user(ui, studio) -> None:
    page, errors = ui
    url, mode = studio
    page.goto(url, wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "!!document.getElementById('ch-input')", 20), text(f)[:600]

    _send(f, "which tables are biggest?")
    assert wait_js(f, "/You said:/.test(document.getElementById('ch-log').innerText)", 60), text(f)[:1500]
    log = f.evaluate("document.getElementById('ch-log').innerText")
    assert "which tables are biggest?" in log and "orders" in log
    assert f.evaluate("!!document.querySelector('#ch-log table')")            # the answer's Markdown table
    assert wait_js(f, "/fake-/.test(document.body.innerText)", 20)            # the model the CLI reported

    mode("chat_tool", KILL)
    _send(f, "kill connection 77")
    assert wait_js(f, "!!document.querySelector('.ch-card.pending')", 60), text(f)[:1500]
    card = f.locator(".ch-card.pending")
    assert "cluster_monitor_kill" in card.inner_text()
    assert card.get_by_role("button", name="Confirm").is_visible()
    card.get_by_role("button", name="Decline").click()
    assert wait_js(f, "!!document.querySelector('.ch-card.cancelled')", 30), text(f)[:1500]
    assert wait_js(f, "/declined/i.test(document.getElementById('ch-log').innerText)", 60), text(f)[:1500]

    page.reload(wait_until="domcontentloaded")                                  # kept on disk: shown again
    f = app_frame(page, 30)
    assert wait_js(f, "/which tables are biggest/.test(document.body.innerText)", 30), text(f)[:1500]
    assert not errors.drain()
