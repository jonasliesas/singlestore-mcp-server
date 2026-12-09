"""Cluster Monitor → Queries, running queries: select (+ select all), Kill selected (asks first; Cancel does nothing;
per-row result), copy a row's full SQL, Copy selected, Show more / Expand all / Collapse all.
Offline: offline_studio.py with OFFLINE_MONITOR_KILL=1 serves the real page with fixed queries and a fake kill check."""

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
    env["OFFLINE_MONITOR_KILL"] = "1"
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


def _open(page: Any, studio: Any) -> Any:
    page.goto(studio("cluster_monitor", {"tab": "queries"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/END_OF_LONG_SQL/.test(document.body.innerText) && /north/.test(document.body.innerText)", 20), text(f)[:600]
    return f


ROW = "document.querySelector('.cm-q tr[data-key=\"{}\"]')"
PICKED = "[...document.querySelectorAll('.cm-q tbody td.pick input:checked')].length"


def test_select_all_and_kill_asks_first_then_reports_per_row(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    f = _open(page, studio)
    # The Studio's own read is listed (Show Studio's own queries) and can be selected (Copy, Save …), but never killed.
    f.get_by_text("Show Studio's own queries", exact=False).click()
    assert wait_js(f, f"!!{ROW.format('1:79')}", 10), text(f)[:800]
    assert not f.evaluate(f"{ROW.format('1:79')}.querySelector('td.pick input').disabled")

    # Select all: all three shown; Kill only counts the two user queries. The bar goes when nothing is selected.
    f.get_by_label("Select all running queries shown").check()
    assert wait_js(f, f"{PICKED} === 3", 5)
    bar = f.get_by_role("toolbar", name="Selected queries")
    assert "3 selected" in bar.inner_text()
    assert bar.get_by_role("button", name="Kill 2").is_enabled()
    f.get_by_label("Select all running queries shown").uncheck()
    assert wait_js(f, f"{PICKED} === 0", 5)
    assert bar.count() == 0
    f.get_by_label("Select connection 77 on", exact=False).check()
    assert wait_js(f, "document.querySelector('.cm-q th.pick input').indeterminate", 5)
    f.get_by_label("Select connection 78 on", exact=False).check()

    # The selection survives the 5 s auto-refresh.
    page.wait_for_timeout(6000)
    assert f.evaluate(PICKED) == 2

    # Kill asks first, listing what it kills; Cancel sends nothing and keeps the selection.
    bar.get_by_role("button", name="Kill 2").click()
    assert wait_js(f, "!!document.querySelector('.s2-danger-dlg')", 5)
    dlg = f.locator(".s2-danger-dlg").inner_text()
    assert "conn 77" in dlg and "conn 78" in dlg and "KILL QUERY 78 2" in dlg and "etl" in dlg, dlg
    f.locator(".s2-danger-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert "cluster_monitor_kill" not in [c.get("name") for c in calls]
    assert f.evaluate(PICKED) == 2

    # Confirm: both are killed (after the server's same-statement check), leave the list and are shown as killed.
    bar.get_by_role("button", name="Kill 2").click()
    f.locator(".s2-danger-dlg .s2-danger-ok").click()
    assert wait_js(f, "document.querySelectorAll('.cm-kill-res').length >= 2", 10), text(f)[:1200]
    kill = [c for c in calls if c.get("name") == "cluster_monitor_kill"]
    assert len(kill) == 1
    sent = {(q["node_id"], q["id"]) for q in kill[0]["arguments"]["queries"]}
    assert sent == {(1, 77), (2, 78)}
    assert any("END_OF_LONG_SQL" in q["sql"] for q in kill[0]["arguments"]["queries"])  # the full text, for the check
    assert wait_js(f, "[...document.querySelectorAll('.cm-kill-res')].every((b) => b.textContent === 'killed')", 5)
    assert wait_js(f, "[...document.querySelectorAll('.cm-q tr.finished')].length >= 2", 10)  # finished since the refresh
    assert f.evaluate(PICKED) == 0
    assert not errors.drain()


def test_copy_row_and_copy_selected_put_the_full_sql_on_the_clipboard(ui, studio) -> None:
    page, errors = ui
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    f = _open(page, studio)
    # The row's copy button: the full statement, not the one-line display; "Copied" for a moment.
    f.locator('.cm-q tr[data-key="2:78"] .cm-copy').click()
    assert wait_js(page, "navigator.clipboard.readText().then((t) => t.startsWith('SELECT region,') && t.includes('END_OF_LONG_SQL')"
                         " && t.split('\\n').length > 30)", 5)
    assert wait_js(f, "/Copied/.test(document.querySelector('.cm-q tr[data-key=\"2:78\"] .cm-copy').textContent)", 3)
    # The click didn't open the row.
    assert not f.evaluate("document.querySelector('.cm-q tr[data-key=\"2:78\"]').classList.contains('open')")

    f.get_by_label("Select all running queries shown").check()
    f.get_by_role("toolbar", name="Selected queries").get_by_role("button", name="Copy").click()
    assert wait_js(page, "navigator.clipboard.readText().then((t) => t.includes(\"region = 'north'\") && t.includes('END_OF_LONG_SQL')"
                         " && t.includes('conn 77') && t.includes('conn 78'))", 5)
    assert not errors.drain()


def test_long_sql_is_clamped_and_expand_collapse_all_survive_refresh(ui, studio) -> None:
    page, errors = ui
    f = _open(page, studio)
    long_row = ".cm-q tr[data-key=\"2:78\"]"
    # Open one row: the SQL shows clamped (a few lines), with Show more; Show more shows it all.
    f.locator(f"{long_row} td.sql").click()
    assert wait_js(f, f"document.querySelector('{long_row}').classList.contains('open')", 5)
    clamped = f.evaluate(f"document.querySelector('{long_row} .cm-sqltext').getBoundingClientRect().height")
    f.locator(f"{long_row} .cm-more").click()
    assert wait_js(f, f"document.querySelector('{long_row}').classList.contains('full')", 5)
    full = f.evaluate(f"document.querySelector('{long_row} .cm-sqltext').getBoundingClientRect().height")
    assert full > clamped * 3, (clamped, full)
    assert f.evaluate(f"document.querySelector('{long_row} .cm-more').textContent") == "Show less"
    # Click the row again: it collapses (one line).
    f.locator(f"{long_row} td:nth-child(2)").click()
    assert wait_js(f, f"!document.querySelector('{long_row}').classList.contains('open')", 5)

    # Expand all opens every row and stays so across the auto-refresh; one row can still be closed by hand.
    f.get_by_role("button", name="Expand all").click()
    assert wait_js(f, "[...document.querySelectorAll('.cm-q tbody tr[data-key]')].every((r) => r.classList.contains('open'))", 5)
    f.locator(".cm-q tr[data-key=\"1:77\"] td:nth-child(2)").click()
    page.wait_for_timeout(6000)
    assert f.evaluate("document.querySelector('.cm-q tr[data-key=\"2:78\"]').classList.contains('open')")
    assert not f.evaluate("document.querySelector('.cm-q tr[data-key=\"1:77\"]').classList.contains('open')")
    f.get_by_role("button", name="Collapse all").click()
    assert wait_js(f, "![...document.querySelectorAll('.cm-q tbody tr[data-key]')].some((r) => r.classList.contains('open'))", 5)
    page.wait_for_timeout(6000)
    assert not f.evaluate("[...document.querySelectorAll('.cm-q tbody tr[data-key]')].some((r) => r.classList.contains('open'))")
    assert not errors.drain()


def test_filters_like_query_history(ui, studio) -> None:
    page, errors = ui
    f = _open(page, studio)
    rows = "[...document.querySelectorAll('.cm-q:not(.recent) tbody tr[data-key]')].map((r) => r.dataset.key).join(',')"
    # User: only that user's queries; the plan-cache list (no user) is hidden with a note; Select all and the kill
    # button only take what is shown.
    f.get_by_label("Filter by user").select_option("etl")
    assert wait_js(f, f"{rows} === '2:78'", 5), text(f)[:800]
    assert "Running now (1 of 2)" in text(f)
    assert "the plan cache doesn't record who ran" in text(f)
    f.get_by_label("Select all running queries shown").check()
    bar = f.get_by_role("toolbar", name="Selected queries")
    assert "1 selected" in bar.inner_text() and bar.get_by_role("button", name="Kill 1").is_enabled()
    bar.get_by_role("button", name="Clear").click()

    # Clear filters; then the time filter (running ≥ 1 min) and the type / database / source choices.
    f.get_by_role("button", name="Clear filters").click()
    assert wait_js(f, f"{rows} === '1:77,2:78' || {rows} === '2:78,1:77'", 5), text(f)[:800]
    f.get_by_role("button", name="≥ 1 min").click()
    assert wait_js(f, f"{rows} === '2:78'", 5)
    assert "No user statements ran" in text(f)  # the recent statement's 0.4 ms average is under a minute
    f.get_by_role("button", name="Any").click()
    assert f.evaluate("[...document.querySelector('[aria-label=\"Filter by type\"]').options].map((o) => o.value).includes('SELECT')")
    f.get_by_label("Filter by database").select_option("SASDP")
    assert wait_js(f, "/No user statements ran/.test(document.body.innerText)", 5)  # the recent one has no database
    f.get_by_role("button", name="Clear filters").click()

    # Search: the SQL; the box keeps its focus and text across the 5 s auto-refresh.
    box = f.get_by_label("Search the queries")
    box.click()
    box.press_sequentially("north")
    assert wait_js(f, f"{rows} === '1:77'", 5)
    page.wait_for_timeout(6000)
    assert f.evaluate("document.activeElement?.classList.contains('cm-qf-search') && document.activeElement.value === 'north'")
    assert f.evaluate(rows) == "1:77"
    assert not errors.drain()
