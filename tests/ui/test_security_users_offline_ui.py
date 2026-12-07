"""Security → Users, offline: "+ New user" with Authentication = JWT (an email user name, no password field, REQUIRE
SSL, the cluster's JWT setup shown) and a user's "Copy user…" (every statement in the preview). Previews only: Run is
never clicked and the offline server refuses any change. offline_studio.py with OFFLINE_SECURITY=1 serves the real page
with a fixed cluster state."""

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

EMAIL = "jonas.lie-nielsen@sas.com"


@pytest.fixture
def studio(tmp_path, sql_dir):
    home = tmp_path / "s2home"
    home.mkdir()
    seed_home(home)
    env = server_env(home, sql_dir)
    env["OFFLINE_SECURITY"] = "1"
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
    page.goto(studio("security", {"tab": "users"}), wait_until="domcontentloaded")
    f = app_frame(page, 30)
    f.get_by_role("button", name="+ New user").wait_for(timeout=30_000)
    return f


def _preview(f: Any, expect: str) -> str:
    p = f.locator("#chg .sc-chg")
    p.get_by_role("button", name="Preview SQL").click()
    assert wait_js(f, f"(document.querySelector('#chg pre')?.textContent || '').includes({expect!r})", 20), p.inner_text()[:1200]
    return f.locator("#chg pre").first.text_content()


def test_new_jwt_user_preview(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    f = _open(page, studio)
    f.get_by_role("button", name="+ New user").click()
    p = f.locator("#chg .sc-chg")
    assert p.get_by_label("Password").count() == 1  # Password is the default
    p.get_by_label("Authentication").select_option("jwt")
    assert p.get_by_label("Password").count() == 0, "a JWT user has no password field"
    assert p.get_by_label("Require TLS (SSL)").input_value() == "SSL"
    note = p.get_by_label("Authentication note").inner_text()
    assert "JWT is set up on this cluster" in note and "jwks_username_field = upn" in note
    p.get_by_label("User name (as in the token)").fill(EMAIL)
    p.get_by_label("User name (as in the token)").press("Tab")
    sql = _preview(f, "IDENTIFIED WITH authentication_jwt")
    assert sql.strip() == f"CREATE USER '{EMAIL}'@'%' IDENTIFIED WITH authentication_jwt REQUIRE SSL;"
    # No password needed: the tick is all Run waits for (not clicked here).
    p.get_by_label("I have checked the statements").check()
    assert p.get_by_role("button", name="Run").is_enabled()
    assert "Enter the password first" not in p.inner_text()
    assert not [c for c in calls if c.get("tool") == "security_change_apply"]
    assert all("password" not in json.dumps(c.get("args", {})) for c in calls)
    assert not errors.drain()


def test_copy_user_preview(ui, studio) -> None:
    page, errors = ui
    calls = _calls(page)
    f = _open(page, studio)
    f.locator("tr", has=f.locator("td", has_text="bob")).first.click()
    f.get_by_role("button", name="Copy user…").wait_for(timeout=20_000)
    f.get_by_role("button", name="Copy user…").click()
    p = f.locator("#chg .sc-chg")
    assert p.get_by_role("heading", name="Copy user (same rights)").is_visible()
    p.get_by_label("User name", exact=True).fill("carol")
    p.get_by_label("User name", exact=True).press("Tab")
    sql = _preview(f, "GRANT GROUP 'analysts'")
    assert sql.splitlines() == [
        "CREATE USER 'carol'@'%' IDENTIFIED BY '********' WITH DEFAULT RESOURCE POOL = etl REQUIRE SSL;",
        "GRANT INSERT, SELECT ON `SASDP`.* TO 'carol'@'%' WITH GRANT OPTION;",
        "GRANT UPDATE ON `SASDP`.`CARS` TO 'carol'@'%';",
        "GRANT GROUP 'analysts' TO 'carol'@'%';",
        "GRANT USAGE ON RESOURCE POOL `etl` TO 'carol'@'%';",
    ]
    assert "Same rights as bob@%" in p.inner_text() and "Not copied: the password" in p.inner_text()
    # Switching to JWT drops the password from CREATE USER; the grants stay.
    p.get_by_label("Authentication").select_option("jwt")
    p.get_by_label("User name (as in the token)").fill(EMAIL)
    p.get_by_label("User name (as in the token)").press("Tab")
    sql = _preview(f, "authentication_jwt")
    assert sql.splitlines()[0] == f"CREATE USER '{EMAIL}'@'%' IDENTIFIED WITH authentication_jwt WITH DEFAULT RESOURCE POOL = etl REQUIRE SSL;"
    assert sql.splitlines()[3] == f"GRANT GROUP 'analysts' TO '{EMAIL}'@'%';"
    # "Same rights as: No one" turns it back into a plain new user.
    p.get_by_label("Same rights as").select_option("")
    assert wait_js(f, "/Create user/.test(document.querySelector('#chg h2')?.textContent || '')", 10)
    sql = _preview(f, "CREATE USER")
    assert sql.strip() == f"CREATE USER '{EMAIL}'@'%' IDENTIFIED WITH authentication_jwt REQUIRE SSL;"
    assert not [c for c in calls if c.get("tool") == "security_change_apply"]
    assert not errors.drain(), text(f)[:400]
