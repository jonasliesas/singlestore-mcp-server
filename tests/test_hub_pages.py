"""The hub's pages carry the Studio mark (the splash's logo): large on the sign-in pages, small elsewhere, and as
the favicon. No scripts: the hub's CSP allows none."""

from __future__ import annotations

from singlestore_mcp.hub import pages


def test_sign_in_pages_show_the_studio_mark() -> None:
    for html in (pages.login("https://viya.example"), pages.paste_code("https://viya.example/SASLogon/oauth/authorize", "csrf")):
        assert '<div class="brand big"><svg xmlns="http://www.w3.org/2000/svg"' in html
        assert 'rel="icon" href="data:image/svg+xml,' in html
        assert "<script" not in html.lower()


def test_other_pages_show_it_small() -> None:
    html = pages.message("Sign-in expired", "Start again.", ("Sign in", "/login"), True)
    assert '<div class="brand"><svg' in html and "SAS SpeedyStore <b>Studio</b>" in html
    assert "<script" not in html.lower()
