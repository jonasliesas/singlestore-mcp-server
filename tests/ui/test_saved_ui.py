"""Copy and save SQL from the Cluster Monitor and the Query History, the ★ and the "★ Saved only" filter, and a test
capture in the Saved tab. Offline: offline_studio.py serves the real pages with fixed data (no cluster)."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from support import server_env
from uihelpers import app_frame, text, wait_js

pytestmark = pytest.mark.ui


@pytest.fixture
def studio(test_home, sql_dir):
    env = server_env(test_home, sql_dir)
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("offline_studio.py"))], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    base = proc.stdout.readline().strip()  # type: ignore[union-attr]
    assert base.startswith("http://127.0.0.1:"), base
    yield lambda tool, args=None: f"{base}?{urllib.parse.urlencode({'tool': tool, 'args': json.dumps(args or {})})}"
    proc.kill()
    proc.wait(10)


def _click(frame: Any, name: str) -> None:
    frame.get_by_role("button", name=name).first.click()


def test_copy_and_save_from_the_monitor_then_find_it_in_the_history(ui, studio) -> None:
    page, errors = ui
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.goto(studio("cluster_monitor", {"tab": "queries"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/north/.test(document.body.innerText)", 20), text(f)[:400]

    # A running query: open it, copy, save.
    f.get_by_text("SELECT COUNT(*) FROM orders", exact=False).first.click()
    _click(f, "Copy SQL")
    assert wait_js(page, "navigator.clipboard.readText().then((t) => t.includes(\"region = 'north'\"))", 5)
    _click(f, "☆ Save")
    assert wait_js(f, "[...document.querySelectorAll('button')].some((b) => b.textContent === '★ Saved')", 10)
    assert wait_js(f, "!!document.querySelector('.cm-star')", 5), "no ★ on the saved query"

    # A recent statement without a database (USE not set) is listed, and can be saved too.
    f.get_by_text("SELECT * FROM SASDP.prices", exact=False).first.click()
    assert wait_js(f, "[...document.querySelectorAll('button')].filter((b) => b.textContent === '☆ Save').length === 1", 5)
    _click(f, "☆ Save")
    assert wait_js(f, "document.querySelectorAll('.cm-star').length === 2", 10)

    # The Query History's Saved tab lists both; the history's own run isn't saved, so "★ Saved only" hides it.
    page.goto(studio("query_history", {"tab": "saved"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/Saved statements \\(2\\)/.test(document.body.innerText)", 20), text(f)[:600]
    assert "orders WHERE region = 'north'" in text(f) and "SASDP.prices" in text(f)
    f.get_by_role("tab", name="Queries").click()
    assert wait_js(f, "/customers WHERE id = 42/.test(document.body.innerText)", 10)
    f.get_by_text("★ Saved only", exact=False).click()
    assert wait_js(f, "!/customers WHERE id = 42/.test(document.querySelector('.qh-table')?.innerText ?? document.body.innerText)", 10)

    # Save the history's run from its details: starred in the list, and "★ Saved only" shows it again.
    f.get_by_text("★ Saved only", exact=False).click()
    f.get_by_text("customers WHERE id = 42", exact=False).first.click()
    _click(f, "☆ Save")
    assert wait_js(f, "!!document.querySelector('.qh-table .qh-star')", 10)
    f.get_by_text("★ Saved only", exact=False).click()
    assert wait_js(f, "/customers WHERE id = 42/.test(document.querySelector('.qh-table').innerText)", 10)
    assert not errors.drain()


def test_a_test_capture_with_full_text_is_listed_as_a_test(ui, studio) -> None:
    page, errors = ui
    page.goto(studio("query_history", {"tab": "tests"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "/Test capture/.test(document.body.innerText)", 20), text(f)[:600]
    f.get_by_label("Name").fill("SAS report")
    f.get_by_role("button", name="30 s").click()
    f.get_by_text("Full text for every run").click()
    _click(f, "Start test")
    # Full text changes the cluster: it asks first.
    assert wait_js(f, "/changes the cluster for everyone/.test(document.body.innerText)", 5)
    _click(f, "Start with full text")
    assert wait_js(f, "/Capturing «SAS report»/.test(document.body.innerText)", 10), text(f)[:600]
    _click(f, "Stop now")
    f.locator(".s2-danger-dlg .s2-danger-ok").click()  # Stop asks first
    assert wait_js(f, "/Tests \\(1\\)/.test(document.body.innerText) && /SAS report/.test(document.body.innerText)", 20), text(f)[:800]
    # The finished test opens: the fast statement (plan cache, 3 runs, with the full text the process list saw) and the
    # traced run.
    assert wait_js(f, "/SELECT a FROM fast WHERE id = 99/.test(document.body.innerText)", 15), text(f)[:1200]
    body = text(f)
    assert "Full text" in body and "SELECT slow FROM big" in body
    f.get_by_text("SELECT a FROM fast WHERE id = 99", exact=False).first.click()
    _click(f, "☆ Save")
    # Saved statements are in the ★ Saved tab (tests in the Tests tab).
    assert "Saved statements (" not in text(f)
    f.get_by_role("tab", name="★ Saved", exact=False).click()
    assert wait_js(f, "/Test: SAS report/.test(document.body.innerText)", 10), text(f)[-800:]
    # The tab's label counts the saved statements too.
    assert wait_js(f, "document.querySelectorAll('.qh-tabs button')[4].textContent"
                      " === `★ Saved (${/Saved statements \\((\\d+)\\)/.exec(document.body.innerText)[1]})`", 5)
    assert not errors.drain()
