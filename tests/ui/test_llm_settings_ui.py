"""Settings > Assistant > LLM servers (2026-12-09): add an LLM on this PC and an external server with an API key, Test
connection against a fake model server, use one, remove it. The key is typed into a password box, kept in the
credential store (the test server's own file store, keyring off) and never comes back to the page - it shows "API key
set". Offline: offline_studio.py with a fake model server on 127.0.0.1 - never a real model, never the OS keyring."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest
from support import remove_links, seed_home, server_env
from uihelpers import app_frame, text, wait_js

sys.path.insert(0, str(Path(__file__).parent.parent))
from test_llm_servers import FakeLLM  # noqa: E402

pytestmark = pytest.mark.ui

FAKE = str(Path(__file__).parent.parent / "fake_claude.py")
KEY = "sk-ui-test-SECRET-4711"


@pytest.fixture
def studio(tmp_path, sql_dir):
    home = tmp_path / "s2home"
    home.mkdir()
    seed_home(home)
    env = server_env(home, sql_dir)
    env.update({"SINGLESTORE_MCP_CLAUDE": json.dumps([sys.executable, FAKE]), "SINGLESTORE_MCP_CHAT_WARM": "0",
                "SINGLESTORE_MCP_KEYRING": "0"})            # the file store in this test's home, never the OS keyring
    for k in ("SINGLESTORE_MCP_CLAUDE_ACCOUNT", "SINGLESTORE_MCP_CLAUDE_COMPANY_ENV", "SINGLESTORE_MCP_ASSISTANT_MODEL"):
        env.pop(k, None)
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("offline_studio.py"))], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    base = proc.stdout.readline().strip()  # type: ignore[union-attr]
    assert base.startswith("http://127.0.0.1:"), base
    llm = FakeLLM(key=KEY)
    yield f"{base}?{urllib.parse.urlencode({'tool': 'studio_settings', 'args': '{}'})}", home, llm
    llm.close()
    proc.kill()
    proc.wait(10)
    remove_links(home)


def test_llm_servers_add_test_use_and_remove(ui, studio) -> None:
    page, errors = ui
    url, home, llm = studio
    page.goto(url, wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "!!document.getElementById('st-llm')", 30), text(f)[-800:]
    block = f.locator("#st-llm")
    assert "No LLM servers yet" in block.inner_text()

    # Test connection of the account in use (this PC's login): Claude Code is "installed" (the fake CLI), no model call
    block.get_by_role("button", name="Test connection (account in use)").click()
    assert wait_js(f, "document.querySelector('.st-test.ok')?.innerText.includes('Claude Code is installed')", 15), text(f)[-800:]

    # an external server with a key (the fake server is on 127.0.0.1, which may be http)
    block.get_by_role("button", name="+ LLM on an external server").click()
    form = f.locator(".st-llm-form")
    form.get_by_label("Name", exact=True).fill("teamgpu")
    form.get_by_label("Label", exact=True).fill("Team GPU")
    form.get_by_label("Address (URL)").fill(llm.url)
    form.get_by_label("Model", exact=True).fill("qwen3:8b")
    assert form.get_by_label("The server needs an API key / token").is_checked()
    form.get_by_label("Key", exact=True).fill(KEY)
    form.get_by_role("button", name="Save server").click()
    row = f.locator(".st-llm[data-account='teamgpu']")
    assert wait_js(f, "!!document.querySelector(\".st-llm[data-account='teamgpu']\")", 15), text(f)[-800:]
    assert "API key set" in row.inner_text() and "in use" in row.inner_text()
    # saved and tested at once: the server got the key and has the model
    assert wait_js(f, "document.querySelector(\".st-test[data-account='teamgpu']\")?.classList.contains('ok')", 20), text(f)[-800:]
    assert llm.auth[-1] == f"Bearer {KEY}"
    assert KEY not in f.evaluate("document.body.innerHTML")                          # never back on the page
    accounts = json.loads((home / "claude_accounts.json").read_text(encoding="utf-8"))
    assert accounts["teamgpu"]["endpoint"] == llm.url and accounts["teamgpu"]["credential"] == "keyring"
    for p in home.rglob("*"):                                                         # not in any file in clear text
        if p.is_file() and p.suffix in (".json", ".log", ".txt", ".csv", ".jsonl"):   # (a lock or pipe would block)
            assert KEY.encode() not in p.read_bytes(), p
    assert f.get_by_label("Claude account", exact=True).evaluate("s => s.selectedOptions[0].textContent") == "Team GPU"

    # an LLM on this PC whose server doesn't answer: saved, the test says why
    block.get_by_role("button", name="+ LLM on this PC").click()
    form = f.locator(".st-llm-form")
    assert form.get_by_label("Address (URL)").input_value() == "http://localhost:11434"
    form.get_by_label("Address (URL)").fill("http://127.0.0.1:9")
    form.get_by_label("Model", exact=True).fill("llama3.1")
    form.get_by_label("Make it the Claude account (Chat and every Ask Claude)").uncheck()
    form.get_by_role("button", name="Save server").click()
    assert wait_js(f, "document.querySelector(\".st-test[data-account='local']\")?.classList.contains('err')", 30), text(f)[-800:]
    assert "does not answer" in f.locator(".st-test[data-account='local']").inner_text()
    assert "in use" in f.locator(".st-llm[data-account='teamgpu']").inner_text()

    # a refused address is said in the form, nothing saved
    block.get_by_role("button", name="+ LLM on an external server").click()
    form = f.locator(".st-llm-form")
    form.get_by_label("Address (URL)").fill("http://llm.example.com")
    form.get_by_label("Model", exact=True).fill("m")
    form.get_by_label("Key", exact=True).fill("x")
    form.get_by_role("button", name="Save server").click()
    assert wait_js(f, "document.querySelector('.st-llm-form .s2-error')?.innerText.includes('https')", 15), text(f)[-800:]
    form.get_by_role("button", name="Cancel").click()

    # remove the one in use: its key goes, and the assistant is back on this PC's login
    f.locator(".st-llm[data-account='teamgpu']").get_by_role("button", name="Remove").click()
    f.locator(".st-llm[data-account='teamgpu'] .s2-confirm .danger").click()
    assert wait_js(f, "!document.querySelector(\".st-llm[data-account='teamgpu']\")", 15), text(f)[-800:]
    accounts = json.loads((home / "claude_accounts.json").read_text(encoding="utf-8"))
    assert "teamgpu" not in accounts and "local" in accounts
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8")) if (home / "settings.json").is_file() else {}
    assert (settings.get("values") or {}).get("assistant.account", "default") == "default"
    assert not errors.drain()
