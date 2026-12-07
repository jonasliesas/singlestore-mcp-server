"""Query History → Compare 2: tick two rows (a run and a grouped statement), the tray, Compare 2 → the SQL diff, the
measured figures and both plans with the differing operators outlined; Run both asks first and Cancel sends nothing.
Offline: offline_studio.py with OFFLINE_COMPARE=1 (fixed runs, their full SQL, a fake EXPLAIN, stored runs)."""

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


def test_pick_two_compare_and_run_both_asks_first(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    page.goto(studio("query_history", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/customers WHERE id = 42/.test(document.body.innerText) && /ORDER BY name/.test(document.body.innerText)", 20), text(f)[:600]

    # Tick the single run and the grouped statement: the tray shows A and B, Compare 2 is enabled.
    assert f.get_by_role("button", name="Compare 2").count() == 0, "no tray before anything is picked"
    f.locator(".qh-table tbody tr", has_text="id = 42").locator("td.pick input").check()
    assert wait_js(f, "/Tick one more row/.test(document.body.innerText)", 5)
    assert f.get_by_role("button", name="Compare 2").is_disabled()
    f.locator(".qh-table tbody tr.qh-group td.pick input").check()
    assert wait_js(f, f"{PICKED} === 2", 5)
    assert f.get_by_role("button", name="Compare 2").is_enabled()

    # The picks survive a refresh; with two picked, the other rows can't be ticked (the group's runs, opened).
    f.get_by_role("button", name="Refresh", exact=True).click()
    page.wait_for_timeout(800)
    assert f.evaluate(PICKED) == 2
    f.locator(".qh-table tr.qh-group td.sql").click()
    assert wait_js(f, "document.querySelectorAll('.qh-table tr.qh-child').length === 2", 5)
    assert f.evaluate("[...document.querySelectorAll('.qh-table tr.qh-child td.pick input')].every((i) => i.disabled)")

    # Compare 2: the SQL diff, the figures and both plans.
    f.get_by_role("button", name="Compare 2").click()
    assert wait_js(f, "!!document.querySelector('.qh-pair .qh-pair-stats')", 15), text(f)[:1500]
    marks_b = f.evaluate("[...document.querySelectorAll('.qh-pair mark.ins')].map((m) => m.textContent).join(' ')")
    marks_a = f.evaluate("[...document.querySelectorAll('.qh-pair mark.del')].map((m) => m.textContent).join(' ')")
    assert "city" in marks_b and "ORDER" in marks_b and "42" in marks_a and "name" not in marks_a, (marks_a, marks_b)
    stats = f.locator(".qh-pair table[aria-label='Figures of A and B']").inner_text()
    assert "Runs (stored history)" in stats and "Average\t2.50 s\t1.25 s\t-50%" in stats, stats
    plans = f.locator(".qh-pair section[aria-label='Plans']").inner_text()
    assert "Only in A: Project" in plans and "Only in B: Sort" in plans, plans
    assert f.evaluate("document.querySelectorAll('.qh-pair .qh-op.diff').length") == 2
    assert [c for c in calls if c.get("name") == "query_history_compare_two"], [c.get("name") for c in calls]

    # Run both asks first, showing both statements; Cancel sends nothing.
    f.get_by_role("button", name="Run both (6 runs)").click()
    assert wait_js(f, "!!document.querySelector('.s2-danger-dlg')", 5)
    dlg = f.locator(".s2-danger-dlg").inner_text()
    assert "-- A" in dlg and "-- B" in dlg and "ORDER BY name" in dlg and "id = 42" in dlg, dlg
    f.locator(".s2-danger-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert "query_history_compare_two_start" not in [c.get("name") for c in calls]

    # The tray and the comparison stay in the Saved tab too (picks can be combined with saved statements).
    f.get_by_role("tab", name="★ Saved", exact=False).click()
    assert wait_js(f, "!!document.querySelector('.qh-pair') && !!document.querySelector('.qh-tray')", 10)
    f.get_by_role("button", name="Close the comparison").click()
    assert wait_js(f, "!document.querySelector('.qh-pair')", 5)
    assert not errors.drain()
