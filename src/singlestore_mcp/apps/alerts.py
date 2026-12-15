"""Alerts app: the alert rules, the alerts the background checker raised, acknowledge / clear.

The checker itself (``singlestore_mcp.alerts``) runs in the server process; this module only shows its
state and edits its rules. Reading the state never queries the cluster, so the workspace can poll the
unacknowledged count cheaply for its rail badge.
"""

from __future__ import annotations

from typing import Any

from mcp.types import CallToolResult, ToolAnnotations

from .. import alerts as checker
from .. import remote, settings_store, viya_probe
from ._core import APP_ONLY, apps, register_app, tool_result, with_browser_link

URI = "ui://singlestore/alerts.html"
READ_ONLY = ToolAnnotations(readOnlyHint=True)
LOCAL_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
# Not sent again by the browser host after a reconnect: "acknowledge all" / "clear" repeated later would also take
# alerts raised meanwhile.
LOCAL_ONCE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)
# The SAS Viya probe starts (and deletes) a Compute and a CAS session of its own on SAS Viya.
PROBE_RUN = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)

register_app(
    URI,
    "alerts.html",
    name="Alerts",
    description="Alerts on long-running and failed queries, pipeline failures, memory, disk and nodes",
)


def _summary(st: dict[str, Any]) -> str:
    lines = [f"{st['unacknowledged']} unacknowledged alert(s), {st['active']} still active, {st['total']} in total "
             f"(checked every {st['settings']['interval_s']} s; shown in the Alerts app)."]
    for a in st.get("alerts", [])[:10]:
        lines.append(f"- [{a.get('severity')}] {a.get('title')}{' (active)' if a.get('active') else ''}"
                     f"{'' if a.get('acked') else ' (unacknowledged)'}: {str(a.get('detail') or '')[:160]}")
    return "\n".join(lines)


@apps.tool(resource_uri=URI, title="Alerts", annotations=READ_ONLY)
def alerts() -> CallToolResult:
    """Open the Alerts view: alerts the server raised while watching the SingleStore cluster in the background
    (queries running too long, slow or failed queries, failed pipeline batches / pipeline errors, node memory
    and disk thresholds, nodes not online, disk / memory projected full from the History trend, ★ saved statements
    running X times slower than their baseline), with the rules to edit and acknowledge / clear buttons.

    The result includes ``browser_url``: post it as a clickable link right under the app.
    """
    checker.start()
    st = checker.state()
    return tool_result(with_browser_link(_summary(st), st, "alerts", {}), st)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def alerts_data() -> CallToolResult:
    """Alerts, rules and checker status for the Alerts view (no cluster queries). Studio admins on the server also
    get ``server``: the Studio repository's state and every user's open alerts."""
    checker.start()
    st = checker.state()
    st["server"] = remote.admin_overview()
    return tool_result(_summary(st), st)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def alerts_badge() -> CallToolResult:
    """Unacknowledged alert count for the workspace rail (in-memory state only; cheap to poll)."""
    checker.start()
    st = checker.state(include_alerts=False)
    data = {k: st[k] for k in ("unacknowledged", "active", "total", "newest", "newest_unacked")}
    data["notify"] = st["settings"]["notify"]
    return tool_result(f"{st['unacknowledged']} unacknowledged alert(s).", data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=LOCAL_WRITE)
def alerts_update(rules: dict[str, Any] | None = None, settings: dict[str, Any] | None = None) -> CallToolResult:
    """Change alert rules ({name: {enabled, seconds, percent, days, factor, min_runs}}) and settings ({interval_s, notify})."""
    st = checker.update_rules(rules, settings)
    return tool_result("Alert rules saved.", st)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=LOCAL_ONCE)
def alerts_ack(ids: list[str] | None = None, all: bool = False) -> CallToolResult:  # noqa: A002 - tool argument name
    """Acknowledge alerts by id, or all of them."""
    if not all and not ids:
        raise ValueError("Pass ids or all=true.")
    n = checker.acknowledge(None if all else list(ids or []))
    return tool_result(f"{n} alert(s) acknowledged.", {"acknowledged": n})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=LOCAL_ONCE)
def alerts_clear(acknowledged_only: bool = False) -> CallToolResult:
    """Remove alerts from the list (all, or only the acknowledged ones)."""
    n = checker.clear(only_acknowledged=acknowledged_only)
    return tool_result(f"{n} alert(s) cleared.", {"cleared": n})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def alerts_check_now() -> CallToolResult:
    """Run every enabled check now (read-only queries) and return the new state. On the server with the Studio
    repository the collector checks (for every user at once) and this waits for that check."""
    result = checker.check_now_here_or_collector()
    st = checker.state()
    return tool_result(_summary(st), {**st, "check": result})


# ------------------------------------------------------------------ the SAS Viya probe (its panel in the Alerts view)

def _probe_summary(d: dict[str, Any]) -> str:
    c = d["config"]
    if not c["source"]:
        return "SAS Viya probe: no SAS Viya connection is set up."
    last = (d.get("recent") or [{}])[0].get("results") or []
    line = ", ".join(f"{r['name']} {r['status']} ({r['seconds']} s)" for r in last) or "no runs yet"
    return (f"SAS Viya probe on {c['source']}: {'on' if c['enabled'] else 'off'}, every {c['interval_s']} s. "
            f"Latest run: {line}.")


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def viya_probe_data(period: str = "24h") -> CallToolResult:
    """The SAS Viya probe's settings, status, statistics per period (runs, failed runs, availability %, average and
    slowest seconds per probe), latest runs, and for one ``period`` (24h, 7d, 30d or 90d) the charts' data: runs per
    time bucket, median / 95th percentile seconds, seconds per step and the failed runs. Local history only: no call
    to SAS Viya."""
    d = viya_probe.data(period)
    return tool_result(_probe_summary(d), d)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=PROBE_RUN)
def viya_probe_run(period: str = "24h") -> CallToolResult:
    """Run the SAS Viya probe now (also when its background check is off): a Compute session that runs SAS code, a CAS
    session that runs actions, and the report render when a report is set. Keeps the result and returns the new data."""
    run = viya_probe.run_once()
    d = {**viya_probe.data(period), "run": run}
    return tool_result(_probe_summary(d), d)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=LOCAL_WRITE)
def viya_probe_update(enabled: bool | None = None, interval_s: int | None = None, report_id: str | None = None,
                      report_object: str | None = None, period: str = "24h") -> CallToolResult:
    """Change the SAS Viya probe's settings (the same as Settings → Monitoring) and start or stop its background check."""
    changes = {f"monitoring.viya_probe_{k}": v for k, v in (("enabled", enabled), ("interval_s", interval_s),
                                                           ("report_id", report_id), ("report_object", report_object))
               if v is not None}
    if changes:
        settings_store.set_many(changes)
    if settings_store.get("monitoring.viya_probe_enabled"):
        viya_probe.start()
        viya_probe._wake.set()  # a new interval applies at once
    else:
        viya_probe.stop(timeout=2)
    d = viya_probe.data(period)
    return tool_result("SAS Viya probe settings saved.", d)
