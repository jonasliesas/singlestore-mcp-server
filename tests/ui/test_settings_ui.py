"""The Settings view (2026-12-07): change a value, save, reload and see it kept; the SQL Editor's "SAS options"
button is labelled and easy to find on a SAS tab, and a new SAS tab follows the "Capture SingleStore SQL" default.
No cluster: the SQL Editor's opening result is faked; the settings are written to the test server's own home and
reset at the end (other tests share it)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from uihelpers import app_frame, find_frame, text, wait_js

pytestmark = pytest.mark.ui


def _name(route: Any) -> str:
    try:
        return json.loads(route.request.post_data or "{}").get("name") or ""
    except ValueError:
        return ""


def _ok(route: Any, data: dict[str, Any]) -> None:
    route.fulfill(status=200, content_type="application/json",
                  body=json.dumps({"content": [{"type": "text", "text": "ok"}], "structuredContent": data}))


@pytest.fixture
def clean_settings(mcp):
    mcp.call("settings_reset", {})
    yield mcp
    mcp.call("settings_reset", {})


def test_settings_save_and_reload(ui, app_url, clean_settings) -> None:
    page, errors = ui
    page.goto(app_url("studio_settings", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "document.body.innerText.includes('Statement timeout')", 20), text(f)[-600:]
    for section in ("General", "SQL Editor", "SAS", "Security", "Monitoring", "Assistant"):
        assert f.get_by_role("heading", name=section, exact=True).count() == 1, section
    box = f.get_by_label("Statement timeout", exact=True)
    assert box.input_value() == "60"
    box.fill("90")
    box.press("Tab")
    f.get_by_label("Capture SingleStore SQL", exact=True).uncheck()
    f.get_by_label("Security changes", exact=True).select_option(label="SQL script only")
    save = f.get_by_role("button", name="Save (3 changes)")
    save.click()
    assert wait_js(f, "!!document.querySelector('.s2-toast') && document.body.innerText.includes('Settings saved')", 10), text(f)[-400:]
    assert f.get_by_role("button", name="Save", exact=True).is_disabled()
    # A setting an environment variable sets is shown as such and can't be changed (the test server sets ALERTS=0).
    alerts = f.get_by_label("Alert checks", exact=True)
    assert alerts.is_disabled() and "SINGLESTORE_MCP_ALERTS" in text(f)

    page.reload(wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "document.body.innerText.includes('Statement timeout')", 20)
    assert f.get_by_label("Statement timeout", exact=True).input_value() == "90"
    assert not f.get_by_label("Capture SingleStore SQL", exact=True).is_checked()
    data = clean_settings.ok("settings_data")
    vals = {s["key"]: s["value"] for s in data["settings"]}
    assert vals["sql.statement_timeout_min"] == 90 and vals["security.change_mode"] == "script" and vals["sas.capture"] is False
    assert not errors.drain()


def test_sas_options_button_and_capture_default(ui, app_url, clean_settings) -> None:
    page, errors = ui
    clean_settings.ok("settings_save", {"changes": {"sas.capture": False}})
    tab = clean_settings.ok("sql_editor_tab_new", {})["tab"]["id"]
    try:
        def route(r: Any) -> None:
            if _name(r) == "sql_editor":  # the Workspace's opening result, without a cluster
                _ok(r, {"databases": ["ui_db"], "database": "ui_db", "sql": None, "view": "sql", "table": None,
                        "connection_error": None, "tab_id": tab, "features": {}, "prefs": {"theme": "host"}})
            else:
                r.continue_()

        page.route("**/call", route)
        page.goto(app_url("sql_editor", {"view": "sql"}), wait_until="domcontentloaded")
        ws = find_frame(page, "SAS SpeedyStore Studio · Workspace", 30)
        sql = find_frame(page, "SQL Editor", 30)
        assert wait_js(sql, "!!document.querySelector('.sq-runas')", 30), text(sql)[-400:]
        sql.get_by_label("Run as", exact=True).select_option("procsql")
        btn = sql.get_by_role("button", name="SAS options", exact=True)
        assert wait_js(sql, "!!document.querySelector('button.sq-opts')", 10)
        assert btn.is_visible() and "SAS options" in btn.inner_text()
        icon = sql.evaluate("parseFloat(getComputedStyle(document.querySelector('.sq-opts .sq-opts-icon')).fontSize)"
                            " / parseFloat(getComputedStyle(document.querySelector('.sq-opts')).fontSize)")
        assert icon > 1.3  # a bigger glyph than the button's text
        btn.click()
        capture = sql.get_by_label("Capture SingleStore SQL", exact=False)
        assert wait_js(sql, "document.body.innerText.includes('Capture SingleStore SQL')", 10)
        assert not capture.is_checked()  # the new tab followed the Settings default

        # The rail has Settings (next to Connections); it opens the view in the Workspace.
        ws.get_by_role("button", name="Settings", exact=True).click()
        st = find_frame(page, "Settings", 30)
        assert wait_js(st, "document.body.innerText.includes('Statement timeout')", 20), text(st)[-400:]
    finally:
        clean_settings.call("sql_editor_tab_close", {"tab_id": tab})
    errors.drain()  # SAS isn't reachable offline: the tree's SAS library list may fail, which isn't this test's subject


def test_names_on_screen_always_and_never(ui, app_url, clean_settings) -> None:
    """Settings → Names on screen: "Always hidden" masks user names with presenter mode off; "Always shown" keeps them
    in clear text with presenter mode on (2026-12-07: user names were hidden in Security because presenter mode was on)."""
    page, errors = ui
    email = "someone.tester@example.org"
    clean_settings.ok("settings_save", {"changes": {"names.user": "always"}})
    page.goto(app_url("studio_settings", {}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    assert wait_js(f, "document.body.innerText.includes('Names on screen')", 20), text(f)[-600:]
    assert f.get_by_label("User names", exact=True).evaluate("s => s.selectedOptions[0].textContent") == "Always hidden"
    js = f"(async () => {{ await S2.presenter.ready(); const m = S2.presenter.mask('by {email}'); return m; }})()"
    assert wait_js(f, f"S2.presenter.on && !S2.presenter.mask('by {email}').includes('{email}')", 10), f.evaluate(js)

    # Always shown: presenter mode on, the e-mail stays; a host is still replaced.
    f.get_by_label("User names", exact=True).select_option(label="Always shown")
    f.get_by_role("button", name="Save (1 change)").click()
    assert wait_js(f, "document.body.innerText.includes('Settings saved')", 10)
    f.evaluate("S2.presenter.set(true)")
    assert wait_js(f, f"S2.presenter.on && S2.presenter.mask('by {email}') === 'by {email}'", 10), f.evaluate(js)
    assert wait_js(f, "!S2.presenter.mask('on db7.internal.example.com').includes('db7.internal')", 10)
    assert clean_settings.ok("settings_data") and not errors.drain()
