"""The hub's own small pages (sign-in, account, admin). Plain HTML, no scripts (CSP allows none)."""

from __future__ import annotations

import functools
import time
from html import escape
from typing import Any

from .. import brand

_CSS = """
:root{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--text:#1d2330;--muted:#5b6475;--line:#d9dde5;--accent:#0b63c5;--err:#b3261e;--studio:#6a0fc2}
@media (prefers-color-scheme:dark){:root{--bg:#16181d;--card:#1f2229;--text:#e7e9ee;--muted:#a3abba;--line:#343944;--accent:#6aa9ff;--err:#ff8a80;--studio:#c9a7ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,"Segoe UI",sans-serif}
main{max-width:560px;margin:10vh auto 0;padding:0 16px}main.wide{max-width:1100px;margin-top:4vh}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:24px 28px;margin-bottom:16px}
h1{font-size:21px;margin:0 0 4px}h2{font-size:16px;margin:18px 0 8px}p{margin:8px 0;color:var(--muted)}
.brand{display:flex;align-items:center;gap:10px;margin-bottom:12px;font-size:14px;font-weight:600}
.brand svg{width:28px;height:28px;flex:none}.brand b{color:var(--studio)}
.brand.big{flex-direction:column;gap:12px;margin:4px 0 20px;font-size:19px}
.brand.big svg{width:72px;height:72px;filter:drop-shadow(0 6px 14px rgb(98 16 190 / .28))}
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);margin:18px 0 6px}
.tabs a{padding:8px 16px;color:var(--muted);text-decoration:none;border-bottom:2px solid transparent;margin-bottom:-1px}
.tabs a:hover{color:var(--text)}.tabs a[aria-current="page"]{color:var(--accent);border-bottom-color:var(--accent);font-weight:600}
.btn{display:inline-block;font:inherit;padding:8px 18px;border-radius:6px;border:1px solid var(--accent);background:var(--accent);
color:#fff;text-decoration:none;cursor:pointer}.btn.ghost{background:transparent;color:var(--accent)}
.btn.small{padding:3px 10px;font-size:13px}input[type=text]{font:inherit;width:100%;padding:8px 10px;border-radius:6px;
border:1px solid var(--line);background:var(--bg);color:var(--text);margin:8px 0 12px}
.err{color:var(--err)}.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
table{border-collapse:collapse;width:100%;font-size:13.5px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
th{color:var(--muted);font-weight:600}code{font-size:12.5px}ol{color:var(--muted);padding-left:20px}
"""


def page(title: str, body: str, wide: bool = False, refresh_s: int | None = None) -> str:
    # A meta refresh (not a script: the hub's CSP allows none) reloads the same address, e.g. while a Studio starts.
    refresh = f'<meta http-equiv="refresh" content="{int(refresh_s)}">' if refresh_s else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">{refresh}'
            f"<title>{escape(title)} · SAS SpeedyStore Studio</title>{_favicon()}<style>{_CSS}</style></head>"
            f'<body><main class="{"wide" if wide else ""}">{body}</main></body></html>')


@functools.lru_cache(maxsize=1)
def _mark() -> str:
    """The Studio mark (the splash's logo, still). Empty if it can't be read: the pages work without it."""
    try:
        return brand.static_mark()
    except Exception:  # noqa: BLE001
        return ""


@functools.lru_cache(maxsize=1)
def _favicon() -> str:
    try:
        return brand.favicon_link()
    except Exception:  # noqa: BLE001
        return ""


def _brand(big: bool = False) -> str:
    """The mark and the name; ``big`` on the sign-in pages (the logo users know from the Studio's loading screen)."""
    return f'<div class="brand{" big" if big else ""}">{_mark()}<span>SAS SpeedyStore <b>Studio</b></span></div>'


def login(viya: str, error: str | None = None, note: str | None = None) -> str:
    msg = f'<p class="err">{escape(error)}</p>' if error else ""
    msg += f"<p>{escape(note)}</p>" if note else ""
    return page("Sign in", f"""<div class="card">{_brand(big=True)}<h1>Sign in</h1>
<p>Sign in with your SAS user and password on SAS Logon ({escape(viya)}). Studio never sees your password.</p>{msg}
<a class="btn" href="/login/start">Sign in with SAS</a></div>""")


def paste_code(authorize_url: str, csrf: str, error: str | None = None) -> str:
    msg = f'<p class="err">{escape(error)}</p>' if error else ""
    return page("Sign in", f"""<div class="card">{_brand(big=True)}<h1>Sign in with SAS</h1>
<ol><li><a href="{escape(authorize_url)}" target="_blank" rel="noopener noreferrer">Open SAS Logon</a> (a new tab) and sign in.</li>
<li>SAS Logon then shows a code: copy it and paste it here.</li></ol>{msg}
<form method="post" action="/login/code"><input type="hidden" name="csrf" value="{escape(csrf)}">
<input type="text" name="code" autocomplete="off" spellcheck="false" placeholder="paste the code SAS Logon shows" required autofocus>
<button class="btn" type="submit">Continue</button></form></div>""")


def message(title: str, text: str, link: tuple[str, str] | None = None, error: bool = False) -> str:
    action = f'<p><a class="btn ghost" href="{escape(link[1])}">{escape(link[0])}</a></p>' if link else ""
    return page(title, f'<div class="card">{_brand()}<h1>{escape(title)}</h1><p class="{"err" if error else ""}">{escape(text)}</p>{action}</div>')


def waiting(restart: bool, refresh_s: int = 3) -> str:
    """While the user's Studio starts (or starts again after it crashed or hung): reloads itself."""
    if restart:
        title, text = "Your Studio is restarting", ("Your Studio stopped unexpectedly and is being started again. "
                                                    "This page reloads by itself; your tabs and files are kept.")
    else:
        title, text = "Starting your Studio", "This takes a few seconds. This page reloads by itself."
    return page(title, f'<div class="card">{_brand()}<h1>{escape(title)}</h1><p>{escape(text)}</p></div>', refresh_s=refresh_s)


def account(name: str, user: str, csrf: str, is_admin: bool, running: bool) -> str:
    admin = '<a class="btn ghost" href="/admin">Admin</a>' if is_admin else ""
    state = "Your Studio is running." if running else "Your Studio isn't running; it starts when you open it."
    return page("Account", f"""<div class="card">{_brand()}<h1>{escape(name)}</h1><p>Signed in as <code>{escape(user)}</code>. {state}</p>
<div class="row"><a class="btn" href="/studio/">Open Studio</a>{admin}
<form method="post" action="/logout"><input type="hidden" name="csrf" value="{escape(csrf)}"><button class="btn ghost" type="submit">Sign out</button></form></div>
<p>Signing out stops your Studio. Your connections, SQL tabs and files stay in your own folder for next time.</p></div>""")


def _ago(ts: float | None) -> str:
    if not ts:
        return ""
    s = max(0, time.time() - ts)
    return f"{int(s)} s" if s < 90 else f"{s / 60:.0f} min" if s < 5400 else f"{s / 3600:.1f} h"


def _mb(n: int | None) -> str:
    return "" if n is None else f"{n / 1048576:.0f} MB"


def _access(r: dict[str, Any]) -> str:
    """App / notebook access and what gave it (SAS group, allow-list)."""
    if "app" not in r:
        return "<td></td><td></td>"
    app = ("yes" if r["app"] else "no") + (f" ({r.get('app_via')})" if r.get("app_via") else "")
    nb = ("yes" if r["notebooks"] else "no") + (f" ({r.get('notebooks_via')})" if r.get("notebooks_via") else "")
    return f"<td>{escape(app)}</td><td>{escape(nb)}</td>"


def _kernels(kernels: list[dict[str, Any]] | None) -> str:
    """The kernel gateway's section (STUDIO_NOTEBOOKS=gateway): the gateway's health and every kernel."""
    if kernels is None:
        return ""
    gw = next((k for k in kernels if "gateway" in k), {})
    rows = "".join(
        f"<tr><td><code>{escape(k['user'])}</code></td><td><code>{escape(k['id'])}</code></td><td>{escape(k['purpose'])}</td>"
        f"<td>{_ago(k.get('started'))}</td><td>{_ago(k.get('last_activity'))}</td><td>{'yes' if k.get('channels') else 'no'}</td></tr>"
        for k in kernels if "gateway" not in k) or '<tr><td colspan="6">No kernel is running.</td></tr>'
    state = "answers" if gw.get("healthy") else "doesn't answer"
    return (f"<h2>Notebook kernels</h2><p>Kernel gateway <code>{escape(str(gw.get('gateway') or ''))}</code>: {state}.</p>"
            f"<table><tr><th>User</th><th>Kernel</th><th>Use</th><th>Started</th><th>Last activity</th><th>Connected</th></tr>{rows}</table>")


_AUDIT_LEVELS = (("security", "Security: sign-ins, access and security changes, admin actions"),
                 ("changes", "Changes: also everything that changes something (writing SQL, DDL, pipelines, workloads, "
                             "deletions, SAS and notebook code, Viya jobs)"),
                 ("everything", "Everything: also every read (queries, views opened, exports) and questions to Claude"))
_AUDIT_SQL = (("truncated", "First 200 characters"), ("full", "Full text"), ("fingerprint", "Fingerprint only (no values)"))
_AUDIT_ROTATE = (("daily", "Daily"), ("weekly", "Weekly"), ("monthly", "Monthly"))


_PERIOD = {"daily": "day", "weekly": "week (Monday, UTC)", "monthly": "month"}


def _audit(audit: dict[str, Any] | None, csrf: str) -> str:
    """The audit log's level, SQL mode, rotation and number of old files, which a Studio admin can change (logged as
    audit_settings_changed)."""
    if audit is None:
        return ""
    def opts(choices: tuple[tuple[str, str], ...], current: str) -> str:
        return "".join(f'<option value="{v}"{" selected" if v == current else ""}>{escape(t)}</option>' for v, t in choices)
    d = audit.get("defaults") or {}
    who = (f" Changed by <code>{escape(audit['changed_by'])}</code> at {escape(audit['changed_at'])} UTC; the ConfigMap's values: "
           f"{escape(str(d.get('level')))}, {escape(str(d.get('sql')))}, {escape(str(d.get('rotate')))}, keep "
           f"{escape(str(d.get('keep')))}.") if audit.get("changed_by") else ""
    return (f"<h2>Settings</h2><p>What users do in Studio is logged to <code>/data/hub/audit.jsonl</code> and the container log, "
            f"by this level; sign-ins and admin actions always. A new file each {_PERIOD.get(audit['rotate'], 'day')}; "
            f"the newest {escape(str(audit['keep']))} old files are kept ({escape(str(audit.get('old_files', 0)))} now).{who}</p>"
            f'<form method="post" action="/admin/audit" class="row"><input type="hidden" name="csrf" value="{escape(csrf)}">'
            f'<label>Level <select name="level">{opts(_AUDIT_LEVELS, audit["level"])}</select></label>'
            f'<label>SQL and code text <select name="sql">{opts(_AUDIT_SQL, audit["sql"])}</select></label>'
            f'<label>New file <select name="rotate">{opts(_AUDIT_ROTATE, audit["rotate"])}</select></label>'
            f'<label>Old files kept <input type="number" name="keep" min="1" max="3650" value="{escape(str(audit["keep"]))}" '
            'style="width:6em"></label>'
            '<button class="btn small" type="submit">Save</button></form>')


def _alerts(alerts: list[dict[str, Any]] | None) -> str:
    """Every user's open alerts (not acknowledged): each Studio checks with its user's own connection and rules."""
    if alerts is None:
        return ""
    rows = "".join(
        f"<tr><td><code>{escape(a['user'])}</code></td><td>{escape(str(a.get('severity') or ''))}</td>"
        f"<td>{escape(str(a.get('title') or a.get('kind') or ''))}</td><td>{escape(str(a.get('detail') or '')[:300])}</td>"
        f"<td>{escape(str(a.get('count') or 1))}</td><td>{_ago(a.get('last_seen'))}</td></tr>" for a in alerts)         or '<tr><td colspan="6">No open alerts.</td></tr>'
    return ("<h2>Alerts (every user, not acknowledged)</h2><table><tr><th>User</th><th>Severity</th><th>Alert</th>"
            f"<th>Detail</th><th>Count</th><th>Last seen</th></tr>{rows}</table>")


def admin(rows: list[dict[str, Any]], sessions: list[dict[str, Any]], events: list[dict[str, Any]], csrf: str,
          limits: dict[str, Any], warning: str | None = None, kernels: list[dict[str, Any]] | None = None,
          alerts: list[dict[str, Any]] | None = None, audit: dict[str, Any] | None = None, tab: str = "overview") -> str:
    """Two tabs: Overview (Studios, kernels, alerts, who is signed in) and Audit log (its settings and the latest events)."""
    tab = "audit" if tab == "audit" and audit is not None else "overview"
    studio_rows = "".join(
        f"<tr><td><code>{escape(r['user'])}</code></td><td>{escape(str(r.get('pid') or ''))}</td><td>{escape(r['state'])}</td>"
        f"<td>{_ago(r.get('started'))}</td><td>{_ago(r.get('last_activity'))}</td><td>{_mb(r.get('rss'))}</td>{_access(r)}"
        f'<td><form method="post" action="/admin/stop"><input type="hidden" name="csrf" value="{escape(csrf)}">'
        f'<input type="hidden" name="user" value="{escape(r["user"])}"><button class="btn small ghost" type="submit">Stop</button></form></td></tr>'
        for r in rows) or '<tr><td colspan="9">No Studio is running.</td></tr>'
    session_rows = "".join(
        f"<tr><td><code>{escape(s['user'])}</code></td><td>{escape(s.get('name') or '')}</td><td>{escape(s.get('ip') or '')}</td>"
        f"<td>{_ago(s.get('created'))}</td><td>{_ago(s.get('last_seen'))}</td>{_access(s)}</tr>" for s in sessions) \
        or '<tr><td colspan="7">Nobody is signed in.</td></tr>'
    event_rows = "".join(
        f"<tr><td>{escape(e.get('ts', ''))}</td><td>{escape(e.get('event', ''))}</td><td><code>{escape(str(e.get('user') or ''))}</code></td>"
        f"<td>{escape(', '.join(f'{k}={v}' for k, v in e.items() if k not in ('ts', 'event', 'user')))}</td></tr>" for e in events)
    lim = ", ".join(f"{k}: {v}" for k, v in limits.items())
    warn = f'<p class="err"><strong>{escape(warning[:1].upper() + warning[1:])}.</strong></p>' if warning else ""
    here = "/admin?tab=audit" if tab == "audit" else "/admin"
    tabs = "".join(f'<a href="{href}"{' aria-current="page"' if key == tab else ""}>{label}</a>'
                   for key, href, label in (("overview", "/admin", "Overview"), ("audit", "/admin?tab=audit", "Audit log"))
                   if key == "overview" or audit is not None)
    if tab == "audit":
        body = (f"{_audit(audit, csrf)}<h2>Latest events</h2><table><tr><th>Time (UTC)</th><th>Event</th><th>User</th>"
                f"<th>Details</th></tr>{event_rows}</table>")
    else:
        body = f"""<h2>Studios</h2><table><tr><th>User</th><th>PID</th><th>State</th><th>Started</th><th>Last use</th><th>Memory</th><th>Studio access</th><th>Notebooks</th><th></th></tr>{studio_rows}</table>
{_kernels(kernels)}
{_alerts(alerts)}
<h2>Signed in</h2><table><tr><th>User</th><th>Name</th><th>Address</th><th>Signed in</th><th>Last request</th><th>Studio access</th><th>Notebooks</th></tr>{session_rows}</table>"""
    return page("Admin", f"""<div class="card">{_brand()}<h1>Admin</h1><p>{escape(lim)}</p>{warn}
<div class="row"><a class="btn" href="/studio/">Back to Studio</a><a class="btn ghost" href="/account">Account</a><a class="btn ghost" href="{here}">Refresh</a></div>
<nav class="tabs" aria-label="Admin">{tabs}</nav>
{body}</div>""", wide=True)
