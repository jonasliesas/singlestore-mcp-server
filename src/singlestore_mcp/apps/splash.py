"""The SAS SpeedyStore Studio splash (logo, name, status line) and the mark as favicon.

One fragment (``splash.html``) for every place the Studio starts: the Workspace page, the browser view's host page
and the desktop shortcut's ``starting.html``. Pages carry ``<!--S2:SPLASH-->`` (body) and ``<!--S2:FAVICON-->`` (head).
"""

from __future__ import annotations

import re
from pathlib import Path

# Absolute, not relative: workspace_app loads this file on its own (outside the apps package, which would load the
# whole server). singlestore_mcp/__init__.py is empty, so this costs nothing.
from singlestore_mcp.brand import favicon_link

SPLASH_MARKER = "<!--S2:SPLASH-->"
FAVICON_MARKER = "<!--S2:FAVICON-->"
_FRAGMENT = Path(__file__).with_name("splash.html")


def fragment() -> str:
    """The splash's style, markup and script (the file's leading comment left out). Read each time: it is small,
    and an edited page shows after a reload without a restart, like browser_host.html."""
    html = _FRAGMENT.read_text(encoding="utf-8")
    return re.sub(r"\A\s*<!--.*?-->\s*", "", html, count=1, flags=re.S)


def expand(html: str) -> str:
    """``html`` with the splash and favicon markers filled in (each once)."""
    if SPLASH_MARKER in html:
        html = html.replace(SPLASH_MARKER, fragment(), 1)
    if FAVICON_MARKER in html:
        html = html.replace(FAVICON_MARKER, favicon_link(), 1)
    return html
