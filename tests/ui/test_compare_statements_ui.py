"""Query History → Compare N: tick three rows (a run, a grouped statement, another run), the tray, Compare 3 → the SQL in
three columns with the differences against A, the figures of all three with the change against A and three plans with
the operators not in all plans outlined; Run all asks first and Cancel sends nothing; Ask Claude answers in the card
(the in-app Claude, faked) and Stop works; Save comparison → Saved comparisons → Open shows the snapshot → Delete asks
first; a fifth can be ticked, and then Compare says it takes 2 to 4.
Offline: offline_studio.py with OFFLINE_COMPARE=1 (fixed runs, their full SQL, a fake EXPLAIN, stored runs, fake Claude)."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from support import remove_links, seed_home, server_env
from uihelpers import app_frame, text, wait_js

pytestmark = pytest.mark.ui


@pytest.fixture
def studio(tmp_path, sql_dir):
    home = tmp_path / "s2home"
    home.mkdir()
    seed_home(home)
    env = server_env(home, sql_dir)
    env["OFFLINE_COMPARE"] = "1"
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


PICKED = "[...document.querySelectorAll('.qh-table td.pick input:checked')].length"


def _row(f: Any, has_text: str) -> Any:
    return f.locator(".qh-table tbody tr", has_text=has_text).first.locator("td.pick input")


def test_pick_three_compare_run_ask_and_save(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    names = lambda: [c.get("name") for c in calls]  # noqa: E731
    page.goto(studio("query_history", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/customers WHERE id = 42/.test(document.body.innerText) && /JOIN cities/.test(document.body.innerText)", 20), text(f)[:600]

    # Tick the single run, the grouped statement and the join: the tray shows A, B and C, Compare 3 is enabled.
    assert f.get_by_role("button", name="Compare 2").count() == 0, "no tray before anything is picked"
    _row(f, "id = 42").check()
    assert wait_js(f, "/tick one more row/.test(document.body.innerText)", 5)
    assert f.get_by_role("button", name="Compare 2").is_disabled()
    f.locator(".qh-table tbody tr.qh-group td.pick input").check()
    _row(f, "JOIN cities").check()
    assert wait_js(f, f"{PICKED} === 3", 5)
    tray = f.locator(".qh-tray").inner_text()
    assert "A: SELECT name FROM customers WHERE id = 42" in tray and "C: SELECT c.name" in tray, tray
    assert f.get_by_role("button", name="Compare 3").is_enabled()

    # The picks survive a refresh.
    f.get_by_role("button", name="Refresh", exact=True).click()
    page.wait_for_timeout(800)
    assert f.evaluate(PICKED) == 3

    # Compare 3: three SQL columns, the figures of all three (change against A), three plans.
    f.get_by_role("button", name="Compare 3").click()
    assert wait_js(f, "!!document.querySelector('.qh-pair .qh-pair-stats')", 15), text(f)[:1500]
    assert f.evaluate("document.querySelectorAll('.qh-pair .qh-pair-grid.n3 > .qh-pair-side').length") == 3
    marks_b = f.evaluate("[...document.querySelectorAll('.qh-pair .qh-pair-side:nth-child(2) mark.ins')].map((m) => m.textContent).join(' ')")
    marks_c = f.evaluate("[...document.querySelectorAll('.qh-pair .qh-pair-side:nth-child(3) mark.ins')].map((m) => m.textContent).join(' ')")
    assert "city" in marks_b and "ORDER" in marks_b and "JOIN" in marks_c and "cities" in marks_c, (marks_b, marks_c)
    stats = f.locator(".qh-pair table[aria-label='Figures of the statements']")
    head = stats.locator("thead").inner_text()
    assert head.split() == ["A", "B", "B", "vs", "A", "C", "C", "vs", "A"], head
    body = stats.locator("tbody").inner_text()
    assert "Average\t2.50 s\t1.25 s\t-50%\t5.00 s\t+100%" in body, body
    plans = f.locator(".qh-pair section[aria-label='Plans']")
    assert plans.locator(".qh-pair-plans.n3 > .qh-pair-side").count() == 3
    ptext = plans.inner_text()
    assert "A: Project." in ptext and "B: Sort." in ptext and "Broadcast" in ptext and "ColumnStoreScan SASDP.cities" in ptext, ptext
    assert f.evaluate("document.querySelectorAll('.qh-pair .qh-op.diff').length") == 5
    assert [c for c in calls if c.get("name") == "query_history_compare_statements" and len(c["arguments"]["refs"]) == 3], names()

    # Run all asks first, showing all three statements; Cancel sends nothing.
    f.get_by_role("button", name="Run all (9 runs)").click()
    assert wait_js(f, "!!document.querySelector('.s2-danger-dlg')", 5)
    dlg = f.locator(".s2-danger-dlg").inner_text()
    assert "-- A" in dlg and "-- B" in dlg and "-- C" in dlg and "ORDER BY name" in dlg and "JOIN cities" in dlg, dlg
    f.locator(".s2-danger-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert "query_history_compare_statements_start" not in names()

    # Ask Claude answers in the card (the in-app Claude; the server builds the prompt from the picks).
    f.locator(".qh-pair .qh-pair-head .s2-ask").click()
    assert wait_js(f, "/Fake analysis of 3 statements; plans differ: yes/.test(document.querySelector('.qh-pair').innerText)", 15), text(f)[:2000]
    ask = [c for c in calls if c.get("name") == "query_history_ask_compare"]
    assert ask and len(ask[0]["arguments"]["refs"]) == 3 and "question" in ask[0]["arguments"], ask
    assert f.locator(".qh-pair .qh-claude pre").inner_text().strip() == "SELECT 1"

    # An own question that runs long: progress with Stop, and Stop ends it.
    f.get_by_label("Question for Claude about the comparison").fill("Explain it slowly")
    f.locator(".qh-pair .qh-pair-head .s2-ask").click()
    assert wait_js(f, "!!document.querySelector('.qh-pair .qh-claude .s2-spinner')", 10)
    f.locator(".qh-pair .qh-claude").get_by_role("button", name="Stop").click()
    assert wait_js(f, "/Stopped\\./.test(document.querySelector('.qh-pair .qh-claude')?.innerText ?? '')", 10)
    for _ in range(50):
        if "query_history_ask_cancel" in names():
            break
        page.wait_for_timeout(100)
    assert "query_history_ask_cancel" in names()
    q = [c for c in calls if c.get("name") == "query_history_ask_compare"][-1]["arguments"]
    assert q["question"] == "Explain it slowly"

    # Compare N opened the Compare tab. Save comparison asks for a name (a default), then it's in Compare → Saved comparisons.
    f.get_by_role("button", name="Save comparison").click()
    name = f.get_by_label("Name of the saved comparison")
    assert name.input_value().startswith("A vs B vs C · "), name.input_value()
    name.fill("Three ways")
    f.locator(".qh-pair").get_by_role("button", name="Save", exact=True).click()
    assert wait_js(f, "!document.querySelector('[aria-label=\"Save the comparison\"]')", 10)
    assert "query_history_comparison_save" in names()
    f.get_by_role("button", name="Close the comparison").click()
    assert f.get_by_role("tab", name="Compare", exact=False).get_attribute("aria-selected") == "true"
    assert wait_js(f, "!!document.querySelector('table[aria-label=\"Saved comparisons\"]')", 10), text(f)[:1500]
    row = f.locator("table[aria-label='Saved comparisons'] tbody tr", has_text="Three ways")
    assert "3" in row.inner_text() and "Claude's answer" in row.inner_text(), row.inner_text()

    # Open shows the snapshot: marked saved, no Run all / Ask, Compare again instead.
    row.get_by_role("button", name="Open").click()
    assert wait_js(f, "!!document.querySelector('.qh-pair .qh-pair-stats')", 10)
    card = f.locator(".qh-pair")
    assert "saved " in card.locator(".qh-pair-head").inner_text() and card.get_by_role("button", name="Compare again").count() == 1
    assert card.get_by_role("button", name="Run all (9 runs)").count() == 0 and card.locator(".s2-ask").count() == 0
    assert "Average\t2.50 s\t1.25 s\t-50%\t5.00 s\t+100%" in card.locator("table[aria-label='Figures of the statements']").inner_text()
    assert "query_history_comparison" in names()

    # Compare again: fresh figures and plans from the saved statements (the history isn't needed), Run all is back.
    card.get_by_role("button", name="Compare again").click()
    assert wait_js(f, "!!document.querySelector('.qh-pair .qh-pair-stats') && !/saved /.test(document.querySelector('.qh-pair-head').innerText)", 10)
    assert card.get_by_role("button", name="Run all (9 runs)").count() == 1
    refs = [c for c in calls if c.get("name") == "query_history_compare_statements"][-1]["arguments"]["refs"]
    assert [r.get("n") for r in refs] == [0, 1, 2] and all(r.get("comparison") for r in refs), refs
    assert "Saved run" not in card.locator("section[aria-label='Run all']").inner_text(), "it wasn't run before it was saved"

    # Delete asks first: Cancel keeps it, Delete removes it.
    row.get_by_role("button", name="Delete «Three ways»").click()
    assert wait_js(f, "!!document.querySelector('.s2-danger-dlg')", 5)
    f.locator(".s2-danger-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert "query_history_comparison_delete" not in names() and row.count() == 1
    row.get_by_role("button", name="Delete «Three ways»").click()
    f.locator(".s2-danger-dlg").get_by_role("button", name="Delete").click()
    assert wait_js(f, "/No saved comparisons yet/.test(document.body.innerText)", 10)
    f.get_by_role("button", name="Close the comparison").click()

    # Four picked: the bar shows D and Compare 4; a fifth can be ticked (Save, Copy, → Workload take any number), but
    # then Compare says it takes 2 to 4.
    f.get_by_role("tab", name="Queries").click()
    f.get_by_role("button", name="Clear", exact=True).click()
    assert wait_js(f, "!!document.querySelector('.qh-table tbody tr.qh-group')", 10)
    _row(f, "id = 42").check()
    f.locator(".qh-table tbody tr.qh-group td.pick input").check()
    _row(f, "JOIN cities").check()
    _row(f, "region = 'north'").check()
    assert wait_js(f, f"{PICKED} === 4", 5)
    assert "D: SELECT COUNT(*) FROM orders" in f.locator(".qh-tray").inner_text()
    assert f.get_by_role("button", name="Compare 4").is_enabled()
    f.locator(".qh-table tr.qh-group td.sql").click()
    assert wait_js(f, "document.querySelectorAll('.qh-table tr.qh-child').length === 2", 5)
    assert f.evaluate("[...document.querySelectorAll('.qh-table td.pick input:not(:checked)')].every((i) => !i.disabled)")
    f.locator(".qh-table tr.qh-child td.pick input").first.check()
    assert wait_js(f, f"{PICKED} === 5", 5)
    assert f.locator(".qh-tray").get_by_role("button", name="Compare", exact=True).is_disabled()
    assert "Compare takes 2 to 4 statements." in f.locator(".qh-tray").inner_text()
    assert not errors.drain()
