"""Races in the Query History and the Cluster Monitor: re-renders on the capture's poll (open <details> stay open, a
click isn't lost), a filter changed while the history loads, a double click on ☆ Save, "Remove" asks first.
Offline: offline_studio.py serves the real pages with fixed data (no cluster)."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from support import remove_links, seed_home, server_env
from uihelpers import app_frame, text, wait_js

pytestmark = pytest.mark.ui


def _start(home: Path, sql_dir: Path, extra: dict[str, str] | None = None):
    env = server_env(home, sql_dir)
    env.update(extra or {})
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("offline_studio.py"))], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    base = proc.stdout.readline().strip()  # type: ignore[union-attr]
    assert base.startswith("http://127.0.0.1:"), base
    return proc, lambda tool, args=None: f"{base}?{urllib.parse.urlencode({'tool': tool, 'args': json.dumps(args or {})})}"


@pytest.fixture
def home(tmp_path):
    """A home of its own: these tests count saved statements and tests (the session's test_home is shared)."""
    h = tmp_path / "s2home"
    h.mkdir()
    seed_home(h)
    yield h
    remove_links(h)


@pytest.fixture
def studio(home, sql_dir):
    proc, url = _start(home, sql_dir)
    yield url
    proc.kill()
    proc.wait(10)


@pytest.fixture
def slow_studio(home, sql_dir):
    """The history's reads take 1.5 s."""
    proc, url = _start(home, sql_dir, {"OFFLINE_HISTORY_DELAY_S": "1.5"})
    yield url
    proc.kill()
    proc.wait(10)


def _calls(page: Any) -> list[dict[str, Any]]:
    """Every tool call the page makes: {name, arguments}."""
    seen: list[dict[str, Any]] = []

    def on_request(req: Any) -> None:
        if req.method == "POST" and req.url.endswith("/call"):
            try:
                seen.append(json.loads(req.post_data or "{}"))
            except ValueError:
                pass
    page.on("request", on_request)
    return seen


def _is_call(name: str):
    return lambda r: r.request.method == "POST" and r.url.endswith("/call") and f'"name":"{name}"' in (r.request.post_data or "")


def test_details_stay_open_and_a_click_is_not_lost_while_a_capture_polls(ui, studio) -> None:
    page, errors = ui
    page.goto(studio("query_history", {"tab": "saved"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/Test capture/.test(document.body.innerText)", 20), text(f)[:600]
    f.get_by_label("Name").fill("first")
    f.get_by_role("button", name="Start test").click()
    assert wait_js(f, "/Capturing «first»/.test(document.body.innerText)", 10), text(f)[:600]
    f.get_by_role("button", name="Stop now").click()
    f.locator(".s2-danger-dlg .s2-danger-ok").click()  # Stop asks first (S2.confirmDanger)
    assert wait_js(f, "/Tests \\(1\\)/.test(document.body.innerText) && /Each traced run/.test(document.body.innerText)", 20), text(f)[:1200]

    # Open the traced runs (closed: not a full-text test), a statement and its plan-cache text.
    f.get_by_text("Each traced run", exact=False).click()
    f.get_by_text("SELECT a FROM fast WHERE id = 99", exact=False).first.click()
    f.get_by_text("As the plan cache has it", exact=False).click()
    assert wait_js(f, "[...document.querySelectorAll('details')].filter((d) => d.open).length === 2", 5)

    # A second capture: its poll re-renders the tab every 2 s; what was open stays open.
    f.get_by_label("Name").fill("second")
    f.get_by_role("button", name="Start test").click()
    assert wait_js(f, "/Capturing «second»/.test(document.body.innerText)", 10), text(f)[:600]
    with page.expect_response(_is_call("capture_status"), timeout=10_000):
        pass
    page.wait_for_timeout(4500)
    assert f.evaluate("[...document.querySelectorAll('details')].filter((d) => d.open).length") == 2, text(f)[:1500]

    # Press "Stop now" across a poll (the poll answers while the button is down): the click still stops the test.
    with page.expect_response(_is_call("capture_status"), timeout=10_000):
        pass
    page.wait_for_timeout(900)
    box = f.get_by_role("button", name="Stop now").bounding_box()
    assert box
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    with page.expect_response(_is_call("capture_status"), timeout=10_000):
        pass
    page.wait_for_timeout(200)
    page.mouse.up()
    f.locator(".s2-danger-dlg .s2-danger-ok").click()  # the dialog stays put across the poll's re-render
    assert wait_js(f, "/Tests \\(2\\)/.test(document.body.innerText)", 20), text(f)[:1200]
    assert not errors.drain()


def test_a_filter_changed_while_the_history_loads_is_read(ui, slow_studio) -> None:
    page, errors = ui
    calls = _calls(page)
    page.goto(slow_studio("query_history", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/customers WHERE id = 42/.test(document.body.innerText)", 20), text(f)[:600]
    period = f.get_by_role("group", name="Period")
    presets = f.get_by_role("group", name="Runtime presets")
    period.get_by_role("button", name="1 h").click()        # starts a read (1.5 s)…
    presets.get_by_role("button", name="1 min").click()     # …changed while it's on its way
    want = {"min_ms": 60000, "hours": 1}
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not any(
            c.get("name") == "query_history_data" and c.get("arguments") == want for c in calls):
        page.wait_for_timeout(200)
    reads = [c.get("arguments") for c in calls if c.get("name") == "query_history_data"]
    assert want in reads, reads
    assert not errors.drain()


def test_a_double_click_saves_once_and_remove_asks_first(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    page.goto(studio("cluster_monitor", {"tab": "queries"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/north/.test(document.body.innerText)", 20), text(f)[:400]
    f.get_by_text("SELECT COUNT(*) FROM orders", exact=False).first.click()
    f.get_by_role("button", name="☆ Save").first.dblclick()
    assert wait_js(f, "[...document.querySelectorAll('button')].some((b) => b.textContent === '★ Saved')", 10)
    page.wait_for_timeout(500)
    assert [c["name"] for c in calls].count("saved_sql_save") == 1, calls

    # The Saved tab: "Remove" asks first (the shared danger dialog); Cancel keeps it.
    page.goto(studio("query_history", {"tab": "saved"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/Saved statements \\(1\\)/.test(document.body.innerText)", 20), text(f)[:600]
    f.get_by_text("orders WHERE region = 'north'", exact=False).first.click()
    f.get_by_role("button", name="Remove").click()
    assert wait_js(f, "!!document.querySelector('.s2-danger-dlg')", 5)
    f.locator(".s2-danger-dlg").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert "saved_sql_remove" not in [c["name"] for c in calls]
    assert "Saved statements (1)" in text(f)
    f.get_by_role("button", name="Remove").click()
    f.locator(".s2-danger-dlg .s2-danger-ok").click()
    assert wait_js(f, "/Saved statements \\(0\\)/.test(document.body.innerText)", 10), text(f)[:800]
    assert not errors.drain()


def test_a_running_test_shows_its_top_statements_and_two_tests_compare(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    page.goto(studio("query_history", {"tab": "saved"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/Test capture/.test(document.body.innerText)", 20), text(f)[:600]
    for name in ("one", "two"):
        f.get_by_label("Name").fill(name)
        f.get_by_role("button", name="Start test").click()
        assert wait_js(f, f"/Capturing «{name}»/.test(document.body.innerText)", 10), text(f)[:600]
        if name == "one":
            # The top statements so far, from the capture's own reads (the poll only asks for the status).
            assert wait_js(f, "!!document.querySelector('[aria-label=\"Top statements so far\"]') && "
                              "/SELECT a FROM fast WHERE id = @/.test(document.querySelector('[aria-label=\"Top statements so far\"]').innerText)", 15), text(f)[:1500]
        f.get_by_role("button", name="Stop now").click()
        f.locator(".s2-danger-dlg .s2-danger-ok").click()
        assert wait_js(f, f"/Test «{name}» saved/.test(document.body.innerText) || /Tests \\({'1' if name == 'one' else '2'}\\)/.test(document.body.innerText)", 20), text(f)[:800]
        assert wait_js(f, f"/Tests \\({'1' if name == 'one' else '2'}\\)/.test(document.body.innerText)", 20), text(f)[:800]
    assert {c["name"] for c in calls} >= {"capture_status"}

    # Compare: the newest against the one before it, by default.
    assert wait_js(f, "!!document.querySelector('[aria-label=\"Compare two tests\"]')", 10), text(f)[:1200]
    card = f.locator("[aria-label='Compare two tests']")
    card.get_by_role("button", name="Compare").click()
    assert wait_js(f, "!!document.querySelector('[aria-label=\"Test comparison\"]')", 10), text(f)[:1500]
    table = f.locator("[aria-label='Test comparison']").inner_text()
    assert "SELECT a FROM fast" in table and "SELECT slow FROM big" in table, table
    assert [c["arguments"] for c in calls if c.get("name") == "saved_sql_compare"][-1].keys() == {"before", "after"}
    with page.expect_download(timeout=10_000) as dl:
        card.get_by_role("button", name="Export CSV").click()
    path = dl.value.path()
    head = Path(path).read_text(encoding="utf-8-sig").splitlines()[0]
    assert head.startswith("in,runs_before,runs_after,avg_ms_before"), head
    assert not errors.drain()
