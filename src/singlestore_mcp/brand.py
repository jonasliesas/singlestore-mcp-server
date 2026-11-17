"""The SAS SpeedyStore Studio mark as a still SVG, from the splash (``apps/splash.html``, the one drawing of it).

No imports beyond the standard library: the hub's pages use it too, and the hub doesn't load the MCP apps.
"""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path

SPLASH_FILE = Path(__file__).parent / "apps" / "splash.html"


def static_mark() -> str:
    """The mark's SVG without the splash's animation classes and sheen (favicon, the hub's pages)."""
    html = SPLASH_FILE.read_text(encoding="utf-8")
    svg = re.search(r"<svg id=\"s2-splash-mark\".*?</svg>", html, re.S).group(0)  # type: ignore[union-attr]
    svg = re.sub(r"<g clip-path=.*?</g>", "", svg, flags=re.S)
    svg = re.sub(r'\s(?:id="s2-splash-mark"|class="[^"]*"|aria-hidden="true")', "", svg)
    svg = re.sub(r"<clipPath.*?</clipPath>|<linearGradient id=\"s2m-shine\".*?</linearGradient>", "", svg, flags=re.S)
    svg = svg.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" ', 1)
    return re.sub(r">\s+<", "><", svg)


def favicon_link() -> str:
    return f'<link rel="icon" href="data:image/svg+xml,{urllib.parse.quote(static_mark(), safe=" =:/\'")}">'
