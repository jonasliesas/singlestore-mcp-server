"""Workspace round "ui-wide" (2026-12-05): the Create pipeline form (SQL preview with credentials masked, the shared
danger confirmation, nothing runs before it), Export CSV / Ask Claude on data tables, the Home view and the command
palette (Ctrl+K). The pipeline tests fake the monitor's data and the apply call (no cluster, nothing is created); the
Workspace test reads the cluster (read-only)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from support import DB
from uihelpers import app_frame, find_frame, text, wait_js

pytestmark = pytest.mark.ui
SECRET = "UiTestSecret-123"
WS = "SAS SpeedyStore Studio · Workspace"


def _name(route: Any) -> str:
    try:
        return json.loads(route.request.post_data or "{}").get("name") or ""
    except ValueError:
        return ""


def _ok(route: Any, data: dict[str, Any]) -> None:
    route.fulfill(status=200, content_type="application/json",
                  body=json.dumps({"content": [{"type": "text", "text": "ok"}], "structuredContent": data}))


PIPES = {"database": None, "generated_at": "2026-12-05T09:00:00+00:00", "pipelines": [{
    "database": "d", "name": "existing", "state": "Running", "source_type": "S3", "connection_string": "b/x/", "table": "t",
    "batch_interval_ms": 2500, "altered_unix": None, "last_batch": None, "recent_batches": [], "progress": None,
    "error_count": 0, "last_error": None}]}


def test_create_pipeline_form_masks_and_confirms(ui, app_url) -> None:
    page, errors = ui
    applied: list[dict[str, Any]] = []

    def route(r: Any) -> None:
        name = _name(r)
        if name in ("pipeline_monitor", "pipeline_monitor_data"):
            _ok(r, PIPES)
        elif name == "pipeline_form_apply":  # faked: nothing is created
            args = json.loads(r.request.post_data)["arguments"]
            applied.append(args)
            _ok(r, {"mode": "create", "ran": ["CREATE PIPELINE `ui_p` AS LOAD DATA S3 'b/x/' CREDENTIALS '***' INTO TABLE `t`"],
                    "database": "d", "name": "ui_p"})
        else:
            r.continue_()

    page.route("**/call", route)
    page.goto(app_url("pipeline_monitor", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "document.body.innerText.includes('existing')", 20), text(f)[-400:]
    assert f.locator(".s2-table-actions").count() >= 1  # Export CSV + Ask Claude on the pipeline list
    f.get_by_role("button", name="Create pipeline…").click()
    form = f.locator('[role="region"][aria-label="Create pipeline"]')
    assert wait_js(f, "!!document.querySelector('[role=region][aria-label=\"Create pipeline\"] [data-field=name]')", 10), \
        text(f)[-800:] + str(errors.drain())
    form.locator('[data-field="name"]').fill("ui_p")
    form.locator('[data-field="database"]').fill("d")
    form.locator('[data-field="location"]').fill("b/x/")
    form.locator('[data-field="table"]').fill("t")
    form.get_by_label("Credential 2 value", exact=False).fill(SECRET)
    preview = form.get_by_label("SQL preview")
    assert wait_js(f, "document.querySelector('[aria-label=\"SQL preview\"]')?.textContent.includes('INTO TABLE `t`')", 15), text(f)[-600:]
    assert SECRET not in preview.inner_text() and "***" in preview.inner_text()
    assert "[object" not in form.inner_text() and "null" not in form.inner_text().split()

    # Create… asks first (the shared danger dialog, the masked SQL); Cancel runs nothing.
    form.get_by_role("button", name="Create…").click()
    dlg = f.locator(".s2-danger-dlg")
    assert wait_js(f, "!!document.querySelector('.s2-danger-dlg')", 10)
    assert SECRET not in dlg.inner_text() and "CREATE PIPELINE" in dlg.inner_text()
    dlg.get_by_role("button", name="Cancel").click()
    assert f.locator(".s2-danger-dlg").count() == 0 and not applied

    form.get_by_role("button", name="Create…").click()
    f.locator(".s2-danger-dlg .s2-danger-ok").click()
    assert wait_js(f, "document.body.innerText.includes('statement(s) ran')", 15), text(f)[-600:]
    assert len(applied) == 1 and applied[0]["confirm"] is True and applied[0]["mode"] == "create"
    assert applied[0]["spec"]["credentials"].get("aws_secret_access_key") == SECRET  # sent once, with the confirmed call
    assert SECRET not in text(f)
    assert not errors.drain()


@pytest.mark.cluster
def test_home_and_command_palette(ui, app_url) -> None:
    page, errors = ui
    page.goto(app_url("sql_editor", {"database": DB, "view": "home"}), wait_until="domcontentloaded")
    ws = find_frame(page, WS, 40)
    home = find_frame(page, "Home", 40)
    assert wait_js(home, "document.body.innerText.includes('Cluster at a glance') && document.body.innerText.includes('Shortcuts')", 30), text(home)[-400:]
    assert "null" not in text(home).split() and "[object" not in text(home)
    assert ws.locator('nav.ws-rail button').first.get_attribute("aria-label").startswith("Home")

    # Ctrl+K inside a view's frame opens the palette in the shell; typing filters; Enter opens the view.
    home.locator("body").press("Control+k")
    assert wait_js(ws, "!!document.querySelector('.ws-pal-layer:not([hidden]) input')", 10)
    ws.locator(".ws-pal input").fill("schema expl")
    assert wait_js(ws, "document.querySelector('.ws-pal-list')?.innerText.includes('Schema Explorer')", 10)
    ws.locator(".ws-pal input").press("Enter")
    find_frame(page, "Schema Explorer", 40)
    assert wait_js(ws, "!document.querySelector('.ws-pal-layer') || document.querySelector('.ws-pal-layer').hidden", 10)
    # Escape closes it again.
    ws.locator("body").press("Control+k")
    assert wait_js(ws, "!!document.querySelector('.ws-pal-layer:not([hidden]) input')", 10)
    ws.locator(".ws-pal input").press("Escape")
    assert wait_js(ws, "!document.querySelector('.ws-pal-layer') || document.querySelector('.ws-pal-layer').hidden", 10)
    assert not errors.drain()


def test_table_data_reads_a_rendered_table(ui, app_url) -> None:
    """S2.tableData (behind the Cluster Monitor's smaller tables' Export CSV / Ask Claude): header and body cells as
    text, detail rows spanning the table left out."""
    page, errors = ui
    page.route("**/call", lambda r: _ok(r, PIPES) if _name(r) in ("pipeline_monitor", "pipeline_monitor_data") else r.continue_())
    page.goto(app_url("pipeline_monitor", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    got = f.evaluate("""() => {
      const h = S2.h;
      const t = h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Node"), h("th", {}, "Used"))),
        h("tbody", {}, h("tr", {}, h("td", {}, "leaf-1"), h("td", {}, "12 GB")),
          h("tr", {}, h("td", { colspan: "2" }, "details")), h("tr", {}, h("td", {}, "leaf-2"), h("td", {}, "3 GB"))));
      const wrap = S2.withTableActions(h("div", {}, t), "x", "y");
      document.body.append(wrap);
      return { d: S2.tableData(wrap), buttons: wrap.querySelectorAll(".s2-table-actions button").length };
    }""")
    assert got["d"] == {"columns": ["Node", "Used"], "rows": [["leaf-1", "12 GB"], ["leaf-2", "3 GB"]]}
    assert got["buttons"] == 2
    assert not errors.drain()
