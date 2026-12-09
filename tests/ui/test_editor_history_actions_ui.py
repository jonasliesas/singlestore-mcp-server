"""SQL Editor → History: the same selection as Query History / Cluster Monitor (a box per entry, select-all, an action bar
"N selected: Compare · ☆ Save · Copy · → Workload · Clear") and a ☆ Save / ★ Saved toggle per entry. Save and Compare
send refs ({"editor": id}), never SQL; a SAS run (PROC SQL) is Copy only. Compare opens Query History's Compare tab.
Offline: offline_studio.py with OFFLINE_EDITOR=1 + OFFLINE_COMPARE=1 (fake database, EXPLAIN); the editor's history is
seeded."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from support import remove_links, seed_home, server_env
from uihelpers import find_frame, text, wait_js

pytestmark = pytest.mark.ui

S1 = "SELECT name, city FROM customers WHERE id = 7 ORDER BY name"
S2 = "SELECT c.name FROM customers c JOIN cities t ON t.id = c.city_id WHERE c.id = 9"
S3 = "SELECT COUNT(*) FROM orders WHERE region = 'north'"
SAS = "select make, count(*) from sashelp.cars group by make"


def _entry(i: int, sql: str, **more: Any) -> dict[str, Any]:
    return {"id": i, "t": time.time() - 600 + i * 60, "database": "SASDP", "kind": "read", "ok": True, "ms": 10.0 * i, "rows": 1,
            "affected": None, "error": None, "sql": sql, "sql_truncated": False, "connection": "offline", **more}


@pytest.fixture
def studio(tmp_path, sql_dir):
    home = tmp_path / "s2home"
    home.mkdir()
    seed_home(home)
    (home / "sql-editor").mkdir(exist_ok=True)
    entries = [_entry(1, S1), _entry(2, S2), _entry(3, S3), _entry(4, SAS, database="SASHELP", language="procsql", connection="Zeus")]
    (home / "sql-editor" / "history.json").write_text(json.dumps({"next_id": 5, "entries": entries}), encoding="utf-8")
    env = server_env(home, sql_dir)
    env.update({"OFFLINE_EDITOR": "1", "OFFLINE_COMPARE": "1"})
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


def _toast(f: Any, pattern: str, timeout: float = 10) -> bool:
    return wait_js(f, f"[...document.querySelectorAll('.s2-toast')].some((t) => /{pattern}/.test(t.innerText))", timeout)


def test_history_select_save_copy_and_compare(ui, studio) -> None:
    page, errors = ui
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    calls = _calls(page)
    page.goto(studio("sql_editor", {"database": "SASDP", "view": "sql"}), wait_until="domcontentloaded")
    sql = find_frame(page, "SQL Editor", 30)
    assert wait_js(sql, "!!document.querySelector('.sq-runas') && !!document.querySelector('.cm-content')", 30), text(sql)[-600:]
    sql.get_by_role("button", name=re.compile(r"^History")).click()
    assert wait_js(sql, "document.querySelectorAll('.sq-hitem').length === 4", 15), text(sql)[-800:]
    hist = sql.locator(".sq-hist")
    assert sql.get_by_role("toolbar", name="Selected history entries").count() == 0, "no action bar before anything is selected"

    # One SingleStore entry: Compare needs one more.
    sql.get_by_label("Select history entry 1").check()
    bar = sql.get_by_role("toolbar", name="Selected history entries")
    assert wait_js(sql, "/1 selected/.test(document.querySelector('.sq-hist .s2-selbar')?.innerText ?? '')", 5)
    assert bar.get_by_role("button", name="Compare 2").is_disabled() and "Compare: select one more." in bar.inner_text()
    # The SAS run is Copy only: Compare still needs another SingleStore statement and says why.
    sql.get_by_label("Select history entry 4").check()
    assert wait_js(sql, "/2 selected/.test(document.querySelector('.sq-hist .s2-selbar')?.innerText ?? '')", 5)
    assert bar.get_by_role("button", name="Compare 2").is_disabled() and "SAS runs aren't SingleStore SQL" in bar.inner_text()

    # Copy: the full SQL of both, each under a -- line.
    bar.get_by_role("button", name="Copy").click()
    assert wait_js(page, "navigator.clipboard.readText().then((t) => t.includes('ORDER BY name;') && t.includes('group by make;')"
                         " && t.includes('run as procsql') && /;\\r?\\n\\r?\\n-- /.test(t))", 5)

    # ☆ Save: refs only (no SQL); the SAS run is left out with the reason; the entry's toggle becomes ★ Saved.
    bar.get_by_role("button", name="☆ Save").click()
    assert _toast(sql, "1 saved, 0 already saved \\(1 SAS run left out"), text(sql)[-800:]
    save = [c for c in calls if c.get("name") == "saved_sql_save_many"][-1]["arguments"]
    assert save["source"] == "SQL Editor" and [r["editor"] for r in save["refs"]] == [1] and "sql" not in save["refs"][0]
    first = hist.locator(".sq-hitem[data-id='1']")
    assert wait_js(sql, "document.querySelector(\".sq-hitem[data-id='1'] [aria-pressed='true']\")?.innerText === '★ Saved'", 5)
    # Per entry: ★ Saved removes it, ☆ Save saves it again.
    first.get_by_role("button", name="★ Saved").click()
    assert _toast(sql, "Removed from Query History")
    assert wait_js(sql, "document.querySelector(\".sq-hitem[data-id='1'] [aria-pressed='false']\")?.innerText === '☆ Save'", 5)
    first.get_by_role("button", name="☆ Save").click()
    assert _toast(sql, "1 saved, 0 already saved")
    assert hist.locator(".sq-hitem[data-id='4']").get_by_role("button", name="☆ Save").count() == 0, "no Save on a SAS run"

    # Select all shown, then Clear.
    sql.get_by_label("Select all history entries shown").check()
    assert wait_js(sql, "/4 selected/.test(document.querySelector('.sq-hist .s2-selbar')?.innerText ?? '')", 5)
    assert bar.get_by_role("button", name="Compare 3").is_enabled()
    bar.get_by_role("button", name="Clear").click()
    assert wait_js(sql, "!document.querySelector('.sq-hist .s2-selbar')", 5)

    # Compare 2: opens Query History's Compare tab with both statements, by ref.
    sql.get_by_label("Select history entry 2").check()
    sql.get_by_label("Select history entry 3").check()
    bar.get_by_role("button", name="Compare 2").click()
    qh = find_frame(page, "Query History", 30, min_text=40)
    assert wait_js(qh, "!!document.querySelector('.qh-pair .qh-pair-stats')", 30), text(qh)[:1500]
    assert qh.get_by_role("tab", name="Compare", exact=False).get_attribute("aria-selected") == "true"
    card = qh.locator(".qh-pair").inner_text()
    assert "JOIN cities" in card and "region = 'north'" in card and "SQL Editor history #2" in card, card[:1500]
    refs = [r for c in calls if c.get("name") == "query_history_compare_statements" for r in c["arguments"]["refs"]]
    assert refs and all(set(r) <= {"editor", "stmt"} for r in refs), refs
    assert not errors.drain()
