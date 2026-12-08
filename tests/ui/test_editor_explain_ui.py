"""SQL Editor → Explain: type a SELECT, Explain → a Plan tab next to the results with the plan tree (the same as Query
History's) and the findings; Text / JSON views switch; Profile asks first (the SQL shown), Cancel sends nothing, Profile it
shows the measured tree; Ask Claude answers in the panel (the in-app Claude, faked); Ctrl+E explains too; running a
statement goes back to Results; ✕ closes the plan.
Offline: offline_studio.py with OFFLINE_EDITOR=1 (a fake database, EXPLAIN, PROFILE and Claude)."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from support import remove_links, seed_home, server_env
from uihelpers import find_frame, text, wait_js

pytestmark = pytest.mark.ui

SQL = "SELECT o.id, c.name FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.day > '2026-01-01'"


@pytest.fixture
def studio(tmp_path, sql_dir):
    home = tmp_path / "s2home"
    home.mkdir()
    seed_home(home)
    env = server_env(home, sql_dir)
    env["OFFLINE_EDITOR"] = "1"
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("offline_studio.py"))], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    base = proc.stdout.readline().strip()  # type: ignore[union-attr]
    assert base.startswith("http://127.0.0.1:"), base
    yield lambda tool, args=None: f"{base}?{urllib.parse.urlencode({'tool': tool, 'args': json.dumps(args or {})})}"
    proc.kill()
    proc.wait(10)
    remove_links(home)


def _calls(page: Any) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def on_request(req: Any) -> None:
        if req.method == "POST" and req.url.endswith("/call"):
            try:
                seen.append(json.loads(req.post_data or "{}"))
            except ValueError:
                pass
    page.on("request", on_request)
    return seen


def test_explain_plan_profile_and_ask(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    names = lambda: [c.get("name") for c in calls]  # noqa: E731
    page.goto(studio("sql_editor", {"database": "SASDP", "view": "sql"}), wait_until="domcontentloaded")
    sql = find_frame(page, "SQL Editor", 30)
    assert wait_js(sql, "!!document.querySelector('.sq-runas') && !!document.querySelector('.cm-content')", 30), text(sql)[-600:]
    sql.evaluate("(s) => window.dispatchEvent(new CustomEvent('s2:set-sql', {detail: {sql: s, database: 'SASDP'}}))", SQL)
    assert wait_js(sql, "document.querySelector('.cm-content').innerText.includes('JOIN customers')", 10)

    # Explain: the Plan tab with the tree (as in Query History) and the findings.
    sql.get_by_role("button", name="Explain", exact=True).click()
    assert wait_js(sql, "!!document.querySelector('.sq-planview .qh-ptree')", 20), text(sql)[-1500:]
    plan = sql.locator(".sq-planview")
    ptext = plan.inner_text()
    assert "Broadcast" in ptext and "SASDP.customers" in ptext and "HashJoin" in ptext, ptext
    assert "A table is broadcast to every leaf" in ptext and "Findings" in ptext, ptext
    assert sql.evaluate("document.querySelectorAll('.sq-planview .qh-op.warn').length") >= 1
    assert sql.get_by_role("tab", name="Plan").get_attribute("aria-selected") == "true"
    ex = [c for c in calls if c.get("name") == "sql_editor_explain"]
    assert ex and ex[0]["arguments"] == {"sql": SQL, "database": "SASDP"}, ex

    # Text and JSON views.
    plan.get_by_role("button", name="Text", exact=True).click()
    assert wait_js(sql, "/Gather partitions:all/.test(document.querySelector('.sq-planview pre.raw')?.innerText ?? '')", 5)
    plan.get_by_role("button", name="JSON", exact=True).click()
    assert wait_js(sql, "/\"explain\"/.test(document.querySelector('.sq-planview pre.raw')?.innerText ?? '')", 10), plan.inner_text()[:800]
    assert "sql_editor_plan_text" in names()
    plan.get_by_role("button", name="Tree", exact=True).click()
    assert wait_js(sql, "!!document.querySelector('.sq-planview .qh-ptree')", 5)

    # Profile asks first with the SQL; Cancel sends nothing; Profile it shows the measured tree.
    plan.get_by_role("button", name="Profile (runs it)").click()
    assert wait_js(sql, "!!document.querySelector('.s2-danger-dlg')", 5)
    assert "JOIN customers" in sql.locator(".s2-danger-dlg").inner_text()
    sql.locator(".s2-danger-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert "sql_editor_profile" not in names()
    plan.get_by_role("button", name="Profile (runs it)").click()
    sql.locator(".s2-danger-dlg").get_by_role("button", name="Profile it").click()
    assert wait_js(sql, "/Profiled run: 42 ms/.test(document.querySelector('.sq-planview').innerText)", 15), plan.inner_text()[:1500]
    assert "5,000 rows" in plan.inner_text() and plan.get_by_role("button", name="Profile", exact=True).get_attribute("aria-pressed") == "true"

    # Ask Claude answers in the panel (the server builds the question).
    plan.locator(".s2-ask").click()
    assert wait_js(sql, "/Fake analysis/.test(document.querySelector('.sq-planview .qh-claude')?.innerText ?? '')", 15), plan.inner_text()[:1500]
    ask = [c for c in calls if c.get("name") == "sql_editor_explain_ask"]
    assert ask and ask[0]["arguments"]["sql"] == SQL and ask[0]["arguments"]["database"] == "SASDP", ask
    assert "query_history_answer" in names()
    assert plan.locator(".qh-claude pre").inner_text().strip() == "SELECT 1"

    # Results tab, and Ctrl+E explains again from the editor.
    sql.get_by_role("tab", name="Results").click()
    assert sql.evaluate("document.querySelector('.sq-planview').hidden && !document.querySelector('.sq-resultview').hidden")
    n = len([c for c in calls if c.get("name") == "sql_editor_explain"])
    sql.locator(".cm-content").click()
    page.keyboard.press("Control+e")
    assert wait_js(sql, "!document.querySelector('.sq-planview').hidden", 10)
    page.wait_for_timeout(500)
    assert len([c for c in calls if c.get("name") == "sql_editor_explain"]) == n + 1

    # ✕ closes the plan: only the results are left.
    sql.get_by_role("button", name="Close the plan").click()
    assert wait_js(sql, "document.querySelector('.sq-panetabs').hidden && document.querySelector('.sq-planview').hidden", 5)
    errors.drain()  # the workspace's other views reach for a cluster this test doesn't have
