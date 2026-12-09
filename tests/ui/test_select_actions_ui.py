"""The same selection in Query History → Queries and the Cluster Monitor's Queries tab: a checkbox column, an action bar
while anything is selected (Compare 2-4 · ☆ Save · Copy · → Workload · Clear, + Kill in the Monitor), and tests in
Query History → Tests deleted from their row (one, or several ticked), always after a confirm.
Offline: offline_studio.py (OFFLINE_MONITOR_KILL: fixed running queries and a plan cache row; OFFLINE_COMPARE: fixed
runs, their full SQL, a fake EXPLAIN)."""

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


def _start(tmp_path: Path, sql_dir: Path, flags: dict[str, str], tests: list[dict[str, Any]] | None = None) -> Any:
    home = tmp_path / "s2home"
    home.mkdir()
    seed_home(home)
    if tests is not None:
        (home / "saved_sql.json").write_text(json.dumps({"items": [], "tests": tests}), encoding="utf-8")
    env = server_env(home, sql_dir)
    env.update(flags)
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("offline_studio.py"))], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    base = proc.stdout.readline().strip()  # type: ignore[union-attr]
    assert base.startswith("http://127.0.0.1:"), base
    return proc, home, lambda tool, args=None: f"{base}?{urllib.parse.urlencode({'tool': tool, 'args': json.dumps(args or {})})}"


@pytest.fixture
def studio(tmp_path, sql_dir, request):
    param = getattr(request, "param", {})
    proc, home, url = _start(tmp_path, sql_dir, param.get("flags", {}), param.get("tests"))
    yield url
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


def _toast(f: Any, pattern: str, timeout: float = 10) -> bool:
    return wait_js(f, f"[...document.querySelectorAll('.s2-toast')].some((t) => /{pattern}/.test(t.innerText))", timeout)


MONITOR = {"OFFLINE_MONITOR_KILL": "1", "OFFLINE_COMPARE": "1"}


def _monitor(page: Any, studio: Any) -> Any:
    page.goto(studio("cluster_monitor", {"tab": "queries"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/END_OF_LONG_SQL/.test(document.body.innerText) && /SASDP.prices/.test(document.body.innerText)", 20), text(f)[:600]
    return f


def _bar(f: Any, name: str) -> Any:
    return f.get_by_role("toolbar", name=name)


@pytest.mark.parametrize("studio", [{"flags": MONITOR}], indirect=True)
def test_monitor_select_two_and_compare_opens_query_history_compare(ui, studio) -> None:
    page, errors = ui
    f = _monitor(page, studio)
    assert f.get_by_role("toolbar", name="Selected queries").count() == 0, "no action bar before anything is selected"
    f.get_by_label("Select connection 77 on", exact=False).check()
    bar = _bar(f, "Selected queries")
    assert wait_js(f, "/1 selected/.test(document.querySelector('.s2-selbar')?.innerText ?? '')", 5)
    assert bar.get_by_role("button", name="Compare 2").is_disabled()
    assert "Compare: select one more." in bar.inner_text()
    f.get_by_label("Select connection 78 on", exact=False).check()
    assert bar.get_by_role("button", name="Compare 2").is_enabled()
    assert bar.get_by_role("button", name="Kill 2").is_enabled()
    with page.context.expect_page() as popup:
        bar.get_by_role("button", name="Compare 2").click()
    qh = popup.value
    qh.wait_for_load_state("domcontentloaded")
    calls = _calls(qh)
    g = app_frame(qh, 30)
    assert wait_js(g, "!!document.querySelector('.qh-pair .qh-pair-stats')", 20), text(g)[:1500]
    assert g.get_by_role("tab", name="Compare", exact=False).get_attribute("aria-selected") == "true"
    card = g.locator(".qh-pair").inner_text()
    assert "region = 'north'" in card and "END_OF_LONG_SQL" in card, card[:1500]
    assert "Cluster Monitor (running" in card, card[:1500]
    # The selection in Query History is the two statements (their text from the server, shown in the bar's chips).
    assert wait_js(g, "/A: SELECT COUNT/.test(document.querySelector('.qh-tray')?.innerText ?? '')", 5)
    if calls:  # (the first compare call may have gone before the listener was attached)
        refs = [c for c in calls if c.get("name") == "query_history_compare_statements"]
        assert all(set(r) <= {"monitor"} for c in refs for r in c["arguments"]["refs"])
    assert not errors.drain()


@pytest.mark.parametrize("studio", [{"flags": MONITOR}], indirect=True)
def test_monitor_save_copy_and_workload_of_the_selection(ui, studio) -> None:
    page, errors = ui
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    calls = _calls(page)
    f = _monitor(page, studio)
    # A running query and a plan cache row (the "Ran in the last …" table has the same checkboxes).
    f.get_by_label("Select connection 77 on", exact=False).check()
    f.get_by_label("Select the statement on agg1 (plan cache)").check()
    bar = _bar(f, "Selected queries")
    assert wait_js(f, "/2 selected/.test(document.querySelector('.s2-selbar')?.innerText ?? '')", 5)
    assert bar.get_by_role("button", name="Kill 1").is_enabled(), "only the running query can be killed"

    # ☆ Save: both, by refs (no SQL sent); again: both already saved.
    bar.get_by_role("button", name="☆ Save").click()
    assert _toast(f, "2 saved, 0 already saved"), text(f)[:800]
    save = [c for c in calls if c.get("name") == "saved_sql_save_many"][-1]["arguments"]
    assert len(save["refs"]) == 2 and all("monitor" in r and "sql" not in r for r in save["refs"]) and save["source"] == "Cluster Monitor"
    assert wait_js(f, "document.querySelectorAll('.cm-star').length === 2", 10)
    bar.get_by_role("button", name="☆ Save").click()
    assert _toast(f, "0 saved, 2 already saved")

    # Copy: the full SQL of both, each under a -- line.
    bar.get_by_role("button", name="Copy").click()
    assert wait_js(page, "navigator.clipboard.readText().then((t) => t.includes('-- agg1 · conn 77 · sas · SASDP') && t.includes(\"region = 'north';\")"
                         " && t.includes('-- agg1 · plan cache · no database · 12 runs') && t.includes('SASDP.prices WHERE sku = ^;')"
                         " && /;\\r?\\n\\r?\\n-- /.test(t))", 5)

    # → Workload asks for a name; Cancel sends nothing. Then it's made: the plan cache text is left out, with the reason.
    bar.get_by_role("button", name="→ Workload").click()
    name = f.get_by_label("Workload name")
    assert name.input_value().startswith("Cluster Monitor 20"), name.input_value()
    f.locator(".s2-ask-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert "query_history_workload_create" not in [c.get("name") for c in calls]
    bar.get_by_role("button", name="→ Workload").click()
    f.get_by_label("Workload name").fill("bad/name")
    assert f.locator(".s2-ask-dlg").get_by_role("button", name="Create workload").is_disabled()
    f.get_by_label("Workload name").fill("Monitor pick")
    f.locator(".s2-ask-dlg").get_by_role("button", name="Create workload").click()
    assert _toast(f, "Workload «Monitor pick» saved with 1 statement \\(1 left out: Plan cache text"), text(f)[:800]
    made = [c for c in calls if c.get("name") == "query_history_workload_create"][-1]["arguments"]
    assert made["name"] == "Monitor pick" and len(made["refs"]) == 2
    # Open Workload: the Workload view on it (its own tab here).
    with page.context.expect_page() as popup:
        f.locator(".s2-toast").get_by_role("button", name="Open Workload").click()
    wl = popup.value
    wl.wait_for_load_state("domcontentloaded")
    g = app_frame(wl, 30)
    assert wait_js(g, "/Workload: Monitor pick/.test(document.body.innerText) && /Monitor pick · 1 statements/.test(document.body.innerText)", 20), text(g)[:800]

    # Clear empties the selection and the bar goes.
    bar.get_by_role("button", name="Clear").click()
    assert wait_js(f, "!document.querySelector('.s2-selbar')", 5)
    assert not errors.drain()


def _history(page: Any, studio: Any) -> Any:
    page.goto(studio("query_history", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/customers WHERE id = 42/.test(document.body.innerText) && /JOIN cities/.test(document.body.innerText)", 20), text(f)[:600]
    return f


def _row(f: Any, has_text: str) -> Any:
    return f.locator(".qh-table tbody tr", has_text=has_text).first.locator("td.pick input")


@pytest.mark.parametrize("studio", [{"flags": {"OFFLINE_COMPARE": "1"}}], indirect=True)
def test_history_select_three_save_copy_workload_and_five_cant_compare(ui, studio) -> None:
    page, errors = ui
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    calls = _calls(page)
    f = _history(page, studio)
    _row(f, "id = 42").check()
    f.locator(".qh-table tbody tr.qh-group td.pick input").check()
    _row(f, "JOIN cities").check()
    bar = _bar(f, "Selected statements")
    assert wait_js(f, "/3 selected/.test(document.querySelector('.qh-tray')?.innerText ?? '')", 5)
    assert bar.get_by_role("button", name="Compare 3").is_enabled()

    bar.get_by_role("button", name="☆ Save").click()
    assert _toast(f, "3 saved, 0 already saved"), text(f)[:800]
    assert wait_js(f, "document.querySelectorAll('.qh-table .qh-star').length >= 3", 10)
    assert f.get_by_role("tab", name="★ Saved (3)").count() == 1

    bar.get_by_role("button", name="Copy").click()
    assert wait_js(page, "navigator.clipboard.readText().then((t) => (t.match(/^-- finished /gm) ?? []).length === 3 && t.includes('WHERE id = 42;')"
                         " && t.includes('ORDER BY name;') && t.includes('JOIN cities') && t.includes('latest of 2 runs'))", 5)

    bar.get_by_role("button", name="→ Workload").click()
    f.get_by_label("Workload name").fill("History three")
    f.get_by_label("Workload name").press("Enter")
    assert _toast(f, "Workload «History three» saved with 3 statements"), text(f)[:800]
    made = [c for c in calls if c.get("name") == "query_history_workload_create"][-1]["arguments"]
    assert len(made["refs"]) == 3 and all("sql" not in r for r in made["refs"])

    # The selection isn't limited to four any more: a fifth is ticked, and Compare says why it can't.
    _row(f, "region = 'north'").check()
    f.locator(".qh-table tr.qh-group td.sql").click()
    assert wait_js(f, "document.querySelectorAll('.qh-table tr.qh-child').length === 2", 5)
    f.locator(".qh-table tr.qh-child td.pick input").first.check()
    assert wait_js(f, "/5 selected/.test(document.querySelector('.qh-tray').innerText)", 5)
    assert bar.get_by_role("button", name="Compare", exact=True).is_disabled()
    assert "Compare takes 2 to 4 statements." in bar.inner_text()
    # Select all shown, then Clear.
    f.get_by_label("Select all statements shown").check()
    assert wait_js(f, "[...document.querySelectorAll('.qh-table td.pick input')].every((i) => i.checked)", 5)
    bar.get_by_role("button", name="Clear").click()
    assert wait_js(f, "!document.querySelector('.qh-tray')", 5)
    assert not errors.drain()


TESTS = [{"id": f"t{i}", "name": f"Test {i}", "started": f"2026-12-05T10:0{i}:00+01:00", "seconds": 60, "full_text": False,
          "statements": [], "runs": []} for i in (1, 2, 3)]


@pytest.mark.parametrize("studio", [{"tests": TESTS}], indirect=True)
def test_tests_delete_from_the_row_and_several_at_once(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    deletes = lambda: [c["arguments"]["id"] for c in calls if c.get("name") == "saved_sql_delete_test"]  # noqa: E731
    page.goto(studio("query_history", {"tab": "tests"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/Tests \\(3\\)/.test(document.body.innerText)", 20), text(f)[:800]
    assert "The 50 newest tests are kept" in text(f)

    # 🗑 Delete on a test's row asks first (the row doesn't open); Cancel keeps it.
    f.get_by_role("button", name="Delete the test Test 1").click()
    assert wait_js(f, "!!document.querySelector('.s2-danger-dlg')", 5)
    assert 'Delete the test "Test 1"?' in f.locator(".s2-danger-dlg").inner_text()
    f.locator(".s2-danger-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert not deletes() and "Tests (3)" in text(f)
    assert f.evaluate("document.querySelector('[data-test=\"t1\"] .qh-test-toggle').getAttribute('aria-expanded')") == "false"
    f.get_by_role("button", name="Delete the test Test 1").click()
    f.locator(".s2-danger-dlg .s2-danger-ok").click()
    assert wait_js(f, "/Tests \\(2\\)/.test(document.body.innerText)", 10), text(f)[:800]
    assert deletes() == ["t1"]

    # Tick two: "Delete 2 tests", one confirm listing both.
    f.get_by_label("Select the test Test 2").check()
    f.get_by_label("Select the test Test 3").check()
    bar = _bar(f, "Selected tests")
    assert "2 tests selected" in bar.inner_text()
    bar.get_by_role("button", name="Delete 2 tests").click()
    dlg = f.locator(".s2-danger-dlg").inner_text()
    assert "Delete 2 tests?" in dlg and "Test 2" in dlg and "Test 3" in dlg, dlg
    f.locator(".s2-danger-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert deletes() == ["t1"]
    bar.get_by_role("button", name="Delete 2 tests").click()
    f.locator(".s2-danger-dlg .s2-danger-ok").click()
    assert wait_js(f, "/No tests yet/.test(document.body.innerText)", 10), text(f)[:800]
    assert sorted(deletes()) == ["t1", "t2", "t3"]
    assert not errors.drain()
