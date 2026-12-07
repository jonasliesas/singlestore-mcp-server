"""Settings view: the user's Studio preferences (``settings_store``), grouped in sections with Save / Reset.

Read and written only on this machine (``SINGLESTORE_MCP_HOME/settings.json``); nothing here touches the cluster.
Settings an environment variable sets show as "set by environment variable X" and can't be changed here. The alert
check interval is the Alerts view's own setting (its rules file); this view shows and changes the same value.
"""

from __future__ import annotations

from typing import Any

from mcp.types import CallToolResult, ToolAnnotations

from .. import alerts, server_mode, settings_store
from .. import claude_accounts as ca
from ._core import APP_ONLY, apps, register_app, tool_result, with_browser_link

URI = "ui://singlestore/settings.html"
READ_ONLY = ToolAnnotations(readOnlyHint=True)
SAVES = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
ALERTS_INTERVAL = "monitoring.alerts_interval_s"

register_app(
    URI,
    "settings.html",
    name="Settings",
    description="Studio preferences: statement timeout, SQL Editor and SAS defaults, Security view defaults and change "
                "mode, monitoring and assistant choices",
)

_APPLIES = {
    "now": "applies at once",
    "next_run": "applies to the next run",
    "new_tabs": "applies to new tabs",
    "view_open": "applies when the view opens next",
    "next_refresh": "applies at the open view's next refresh",
    "restart": "applies after a restart",
}


def _alerts_interval() -> int | None:
    try:
        return int(alerts.state(include_alerts=False)["settings"]["interval_s"])
    except Exception:  # noqa: BLE001 - shown as unknown
        return None


ACCOUNT = "assistant.account"


def _account_choice(item: dict[str, Any]) -> None:
    """The Claude account as a choice of this PC's accounts (names and labels only, never their env)."""
    try:
        rows = ca.accounts_info()["accounts"]
    except Exception:  # noqa: BLE001 - the plain text field stays
        return
    item["kind"] = "choice"
    item["choices"] = [{"value": r["account"],
                        "label": r["label"] + ("" if r.get("available") else " (not on this PC)")} for r in rows]
    if item["value"] not in {r["account"] for r in rows}:
        item["choices"].append({"value": item["value"], "label": f"{item['value']} (unknown)"})


def _accounts_note() -> str:
    """Where the accounts come from: the file's path and whether a company account is set up (no values)."""
    company = "set up" if ca.available("company")[0] else "not set up"
    return (f"Claude accounts: the default login, a company account ({company}: {ca.COMPANY_ENV_VAR} or the file) and "
            f"endpoint accounts from {ca.accounts_file()}. The Chat view and Ask Claude use the same account and model; "
            "a conversation keeps the account it started on.")


def collect() -> dict[str, Any]:
    """The settings with their values, plus what the view needs to say about server mode and the assistants."""
    d = settings_store.describe()
    items = d["settings"]
    # The Alerts view's check interval, shown next to "Alert checks" (stored in the alerts file, not settings.json).
    at = next((i for i, s in enumerate(items) if s["key"] == "monitoring.alerts_enabled"), len(items) - 1)
    items.insert(at + 1, {
        "key": ALERTS_INTERVAL, "section": "monitoring", "label": "Alert check interval",
        "help": "How often the alert rules are checked (also set in the Alerts view).", "kind": "int",
        "default": alerts.DEFAULT_SETTINGS["interval_s"], "value": _alerts_interval(), "changed": False,
        "min": 15, "max": 3600, "unit": "s", "zero": None, "max_len": None, "choices": [], "env": None, "env_set": None,
        "applies": "now",
    })
    for s in items:
        s["applies_text"] = _APPLIES.get(s["applies"], s["applies"])
        if s["key"] == ACCOUNT:
            _account_choice(s)
    notes: dict[str, str] = {}
    if not server_mode.assistant_enabled():
        notes["assistant"] = server_mode.ASSISTANT_OFF
    else:
        notes["assistant"] = _accounts_note()
    if server_mode.enabled():
        notes["general"] = "Studio on a server: these settings are yours only (kept in your own Studio folder)."
    d["notes"] = notes
    d["server"] = server_mode.enabled()
    return d


def _summary(d: dict[str, Any]) -> str:
    lines = ["Studio settings (Settings view; per user):"]
    for s in d["settings"]:
        value = s["value"]
        if s["kind"] == "int" and value == 0 and s.get("zero"):
            value = s["zero"]
        elif s["unit"]:
            value = f"{value} {s['unit']}"
        env = f" (set by {s['env_set']})" if s.get("env_set") else ""
        lines.append(f"- {s['section']} / {s['label']}: {value}{env}")
    return "\n".join(lines)


@apps.tool(resource_uri=URI, title="Settings", annotations=READ_ONLY)
def studio_settings() -> CallToolResult:
    """Open the Settings view: the user's SAS SpeedyStore Studio preferences (SQL Editor statement timeout, max rows,
    default database, SAS capture / job timeout, Security view defaults and whether security changes may run,
    monitoring intervals, assistant model). Read-only here; the user changes them in the view.

    The result includes ``browser_url``, which opens this view full-window in the user's browser: post it
    as a clickable link right under the app.
    """
    d = collect()
    return tool_result(with_browser_link(_summary(d), d, "studio_settings", {}), d)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def settings_data() -> CallToolResult:
    """Every setting with its value, default, limits and environment override, for the Settings view."""
    d = collect()
    return tool_result(f"{len(d['settings'])} settings", d)


def _apply_live(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Side effects of a change that apply at once: the alert checker on / off."""
    done = []
    key = "monitoring.alerts_enabled"
    if before.get(key) != after.get(key):
        if after[key]:
            if alerts.start():
                done.append("alert checks started")
        else:
            alerts.stop(timeout=2)
            done.append("alert checks stopped")
    return done


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=SAVES)
def settings_save(changes: dict) -> CallToolResult:
    """Save the user's changed settings (``{key: value}``) from the Settings view; all or none. Values are checked and
    clamped to their limits; settings set by an environment variable are refused. Changes only local preferences."""
    changes = dict(changes or {})
    if ACCOUNT in changes and str(changes[ACCOUNT]) not in ca.account_names():
        raise ValueError(f"Claude account: one of {', '.join(ca.account_names())}")
    interval = changes.pop(ALERTS_INTERVAL, None)
    before = settings_store.values()
    after = settings_store.set_many(changes) if changes else before
    done = _apply_live(before, after)
    if interval is not None:
        alerts.update_rules(settings={"interval_s": interval})
    d = collect()
    d["applied"] = done
    return tool_result(f"Saved {len(changes) + (interval is not None)} setting(s)" + (f"; {', '.join(done)}" if done else ""), d)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=SAVES)
def settings_reset(keys: list[str] | None = None) -> CallToolResult:
    """Reset settings to their defaults (all of them, or only ``keys``), from the Settings view."""
    keys = list(keys) if keys is not None else None
    interval = keys is None or ALERTS_INTERVAL in keys
    if keys is not None:
        keys = [k for k in keys if k != ALERTS_INTERVAL]
    before = settings_store.values()
    after = settings_store.reset(keys)
    done = _apply_live(before, after)
    if interval:
        alerts.update_rules(settings={"interval_s": alerts.DEFAULT_SETTINGS["interval_s"]})
    d = collect()
    d["applied"] = done
    return tool_result("Settings reset to their defaults" + (f"; {', '.join(done)}" if done else ""), d)
