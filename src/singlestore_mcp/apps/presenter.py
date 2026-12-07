"""Presenter mode's labels for the Studio's pages (see ``singlestore_mcp.presenter``)."""

from __future__ import annotations

from typing import Any

from mcp.types import CallToolResult, ToolAnnotations

from .. import presenter, settings_store
from ._core import APP_ONLY, apps, tool_result
from .sql_editor import WORKSPACE_URI


@apps.tool(resource_uri=WORKSPACE_URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=True))
def presenter_labels(values: list[dict[str, Any]] | None = None, config_only: bool = False) -> CallToolResult:
    """Presenter mode: the neutral stand-in of every identifying value known so far (connection names, hosts,
    user names, SAS Viya addresses), after adding ``values`` ([{value, kind}], kind connection / host / viya /
    user). The same value always gets the same label while this server runs. ``names`` is Settings → Names on
    screen (which kinds are hidden: in presenter mode, always or never). ``config_only``: only ``names``."""
    names = settings_store.names_prefs()
    if config_only:
        return tool_result("names on screen", {"labels": [], "names": names})
    items = presenter.labels(values)
    return tool_result(f"{len(items)} label(s)", {"labels": items, "names": names})
