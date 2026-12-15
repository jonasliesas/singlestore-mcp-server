"""Studio preferences (the Settings view): typed, validated and per user, in ``SINGLESTORE_MCP_HOME/settings.json``.

Every setting has a default, a type and limits (``SPECS``). The file keeps only the values the user changed, so a
new default reaches everyone who never touched that setting. An environment variable that already sets the same
thing (e.g. SINGLESTORE_MCP_EDITOR_MAX_ROWS) wins: ``get`` returns its value and the Settings view shows it as
"set by environment variable X", disabled. In server mode each user's Studio has its own SINGLESTORE_MCP_HOME, so
settings are per user there too.

``get(key)`` is cheap (the file is read again only when its modification time changed), so callers read a setting
when they use it and a change applies without a restart, unless its ``applies`` says otherwise.

A missing, unreadable or corrupt file means "all defaults" (it is never fatal); a stored value of the wrong type or
out of range is clamped or dropped. Writes are atomic (``fileio.write_json``). Stdlib only, cheap to import.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fileio
from .paths import data_dir

FILE = "settings.json"
_OFF = ("0", "false", "no", "off")


@dataclass(frozen=True)
class Spec:
    key: str
    section: str
    label: str
    help: str
    kind: str                       # int | bool | choice | multi | text
    default: Any
    lo: float | None = None         # int: limits (values outside are clamped)
    hi: float | None = None
    choices: tuple[Any, ...] = ()   # choice / multi: allowed values; (value, label) pairs in ``labels``
    labels: tuple[str, ...] = ()
    unit: str = ""
    env: str | None = None          # an environment variable that sets the same thing (it wins)
    env_parse: Callable[[str], Any] | None = None
    applies: str = "now"            # now | next_run | new_tabs | view_open | restart
    zero: str | None = None         # int: what 0 means ("off", "no limit")
    max_len: int = 128              # text


def _env_bool(raw: str) -> bool:
    return raw.strip().lower() not in _OFF


SECTIONS = {
    "general": ("General", "How the Studio looks."),
    "names": ("Names on screen", "Which identifying names every view shows in clear text: user names and e-mail addresses, "
                                 "hosts and IP addresses, connection names, SAS Viya addresses. Presenter mode (the Present "
                                 "button in the Workspace) puts neutral stand-ins in place of the hidden ones (user1, host-1, "
                                 "Connection A); query results and the SQL you type are never changed."),
    "sql": ("SQL Editor", "Running SingleStore SQL in the SQL Editor."),
    "sas": ("SAS", "SAS runs from the SQL Editor (PROC SQL, FedSQL, CAS) and loads into CAS."),
    "security": ("Security", "How the Security view opens, and whether it may run changes at all."),
    "monitoring": ("Monitoring", "Alerts, Cluster Monitor and the metrics this Studio keeps."),
    "assistant": ("Assistant", "Studio's Claude: the Chat view and Ask Claude in the SQL Editor, Notebook, Query History "
                              "and Workload - one account and model for all of them, and the Chat's limits."),
}

NAME_MODES = ("presenter", "always", "never")
_NAME_MODE_LABELS = ("Hidden in presenter mode", "Always hidden", "Always shown")
NAME_KINDS = ("user", "host", "connection", "viya")

SECURITY_FLAGS = ("all", "super", "grant_option", "any_host", "no_pw_expiry", "locked", "unused", "require_ssl")
_FLAG_LABELS = ("ALL on *.*", "SUPER", "grant option", "host %", "no expiry", "locked", "unused", "TLS required")

SPECS: tuple[Spec, ...] = (
    # ---------------------------------------------------------------- general
    Spec("general.theme", "general", "Theme",
         "Follow the host (Claude or your browser), or always light / dark. Views pick it up when they next open.",
         "choice", "host", choices=("host", "light", "dark"), labels=("Follow host", "Light", "Dark"), applies="view_open"),
    # ---------------------------------------------------------------- names on screen
    *(Spec(f"names.{kind}", "names", label, help_,
           "choice", "presenter", choices=NAME_MODES, labels=_NAME_MODE_LABELS, applies="now")
      for kind, label, help_ in (
          ("user", "User names", "SingleStore and SAS user names and e-mail addresses (Security, Cluster Monitor, Query History, …)."),
          ("host", "Hosts", "Host names and IP addresses of the cluster, SAS Viya and other servers."),
          ("connection", "Connection names", "The names of your saved connections."),
          ("viya", "SAS Viya addresses", "The SAS Viya server addresses."))),
    Spec("names.presenter_zoom", "names", "Bigger text in presenter mode",
         "Presenter mode also makes the text 20 % bigger (for projectors).", "bool", True, applies="now"),
    # ---------------------------------------------------------------- SQL Editor
    Spec("sql.statement_timeout_min", "sql", "Statement timeout",
         "A SQL Editor statement still running after this long is stopped (KILL QUERY on its own connection; the rows "
         "read so far stay). 0 = no limit.",
         "int", 60, lo=0, hi=10080, unit="min", zero="no limit", env="SINGLESTORE_MCP_STATEMENT_TIMEOUT_MIN",
         applies="next_run"),
    Spec("sql.max_rows", "sql", "Max rows kept per result",
         "Rows a SQL Editor result keeps on the server for paging, sorting and Export CSV (about 128 MB at most).",
         "int", 100_000, lo=1000, hi=1_000_000, unit="rows", env="SINGLESTORE_MCP_EDITOR_MAX_ROWS", applies="next_run"),
    Spec("sql.default_database", "sql", "Default database",
         "The database a new SQL Editor tab opens on (if it exists on the active connection). Empty: the first user "
         "database.", "text", "", max_len=256, applies="new_tabs"),
    Spec("sql.continue_on_error", "sql", "Continue on error (Run all)",
         "New tabs start with Run all's \"Continue on error\" on or off; each tab can still change it.",
         "bool", False, applies="new_tabs"),
    # ---------------------------------------------------------------- SAS
    Spec("sas.capture", "sas", "Capture SingleStore SQL",
         "New SAS tabs capture what SingleStore runs during each SAS run (plan cache, process list, trace; reads "
         "only). Each tab can still change it under ⚙ SAS options.",
         "bool", True, applies="new_tabs"),
    Spec("sas.job_timeout_min", "sas", "SAS job timeout",
         "A single SAS job or CAS action running longer than this is cancelled. 0 = no limit.",
         "int", 240, lo=0, hi=10080, unit="min", zero="no limit", env="SINGLESTORE_MCP_SAS_TIMEOUT_MIN",
         applies="next_run"),
    Spec("sas.cas_load_confirm_mb", "sas", "Confirm CAS loads over",
         "Loading a table bigger than this into CAS memory asks first. 0 = always ask.",
         "int", 100, lo=0, hi=1_000_000, unit="MB", env="SINGLESTORE_MCP_CAS_LOAD_CONFIRM_MB"),
    # ---------------------------------------------------------------- Security
    Spec("security.default_tab", "security", "Open on tab", "The tab the Security view opens on.",
         "choice", "users", choices=("users", "roles", "pools", "audit"),
         labels=("Users", "Roles & groups", "Resource pools", "Audit log"), applies="view_open"),
    Spec("security.unused_days", "security", "\"Unused\" after",
         "A user without a traced query in the local Query History for this many days is flagged unused.",
         "choice", 90, choices=(30, 60, 90, 180, 365), labels=("30 days", "60 days", "90 days", "180 days", "365 days"),
         applies="view_open"),
    Spec("security.flags", "security", "Filter users by flags",
         "The Users tab opens filtered to users with all of these flags (none: every user).",
         "multi", [], choices=SECURITY_FLAGS, labels=_FLAG_LABELS, applies="view_open"),
    Spec("security.only_groups_with_users", "security", "Only groups with users",
         "Roles & groups lists only the groups that have users.", "bool", True, applies="view_open"),
    Spec("security.pools_auto_refresh", "security", "Auto-refresh resource pools",
         "The Resource pools tab refreshes every 5 s while it is open.", "bool", True, applies="view_open"),
    Spec("security.change_mode", "security", "Security changes",
         "\"Run after confirm\": what your own privileges allow runs after you confirm the previewed SQL. \"SQL script "
         "only\": nothing runs from the Security view; every change becomes a SQL script (for a DBA). This can only "
         "make things stricter than your privileges, never looser.",
         "choice", "confirm", choices=("confirm", "script"), labels=("Run after confirm", "SQL script only")),
    # ---------------------------------------------------------------- Monitoring
    Spec("monitoring.alerts_enabled", "monitoring", "Alert checks",
         "Check the alert rules in the background (the rules themselves are set in the Alerts view).",
         "bool", True, env="SINGLESTORE_MCP_ALERTS", env_parse=_env_bool),
    Spec("monitoring.cluster_refresh_s", "monitoring", "Cluster Monitor refresh",
         "How often the Cluster Monitor refreshes while it is open (with Auto-refresh on).",
         "int", 5, lo=2, hi=300, unit="s", applies="next_refresh"),
    Spec("monitoring.metrics_interval_s", "monitoring", "Metrics sample interval",
         "How often this Studio samples cluster metrics (CPU, memory, disk) for the Cluster Monitor's history.",
         "int", 60, lo=15, hi=300, unit="s", env="SINGLESTORE_MCP_METRICS_INTERVAL"),
    Spec("monitoring.metrics_retention_days", "monitoring", "Keep metrics for",
         "Metrics samples older than this are deleted.",
         "int", 7, lo=1, hi=400, unit="days", env="SINGLESTORE_MCP_METRICS_RETENTION_DAYS"),
    Spec("monitoring.viya_probe_enabled", "monitoring", "SAS Viya probe",
         "Check in the background that SAS Viya answers real work: a Compute session that runs SAS code, a CAS "
         "session that runs actions and, with a report set below, a Visual Analytics report that renders. Uses your "
         "SAS Viya sign-in and sessions of its own; results and statistics are in the Alerts view.",
         "bool", False, env="SINGLESTORE_MCP_VIYA_PROBE", env_parse=_env_bool),
    Spec("monitoring.viya_probe_interval_s", "monitoring", "SAS Viya probe interval",
         "How often the SAS Viya probe runs.", "int", 300, lo=60, hi=3600, unit="s"),
    Spec("monitoring.viya_probe_report_id", "monitoring", "SAS Viya probe: report id",
         "The id of a small Visual Analytics report the probe renders. Empty: no report probe.",
         "text", "", max_len=64),
    Spec("monitoring.viya_probe_report_object", "monitoring", "SAS Viya probe: report object",
         "The name of the object in that report to render and read data from (e.g. ve22). A whole report can render "
         "blank when its first page is empty.", "text", "", max_len=64),
    # ---------------------------------------------------------------- Assistant
    Spec("assistant.account", "assistant", "Claude account",
         "Which Claude the Chat view and every Ask Claude run on: this PC's own Claude login, the company's account "
         "(its variables in claude_accounts.json in your Studio folder, e.g. Microsoft Foundry) or an LLM server: "
         "an LLM on this PC or an external server (added under LLM servers below). A conversation keeps the account "
         "it started on.",
         "text", "default", max_len=32, env="SINGLESTORE_MCP_CLAUDE_ACCOUNT", applies="next_run"),
    Spec("assistant.model", "assistant", "Model",
         "The Claude model of the Chat view and the \"balanced\" assistant (the default); a conversation can pick its "
         "own. Fast and thorough keep their own. Account default: the account's model in claude_accounts.json, else "
         "Claude Code's own. A model server always uses its own models.",
         "choice", "sonnet", choices=("sonnet", "opus", "haiku", "default"),
         labels=("Sonnet", "Opus", "Haiku", "Account default"),
         env="SINGLESTORE_MCP_ASSISTANT_MODEL", applies="next_run"),
    Spec("assistant.effort", "assistant", "Effort",
         "How hard the balanced assistant thinks.", "choice", "medium", choices=("low", "medium", "high"),
         labels=("Low", "Medium", "High"), env="SINGLESTORE_MCP_ASSISTANT_EFFORT", applies="next_run"),
    Spec("assistant.timeout_s", "assistant", "Answer timeout",
         "An assistant answer taking longer than this is stopped.",
         "int", 300, lo=30, hi=3600, unit="s", env="SINGLESTORE_MCP_ASSISTANT_TIMEOUT"),
    Spec("assistant.chat_minutes", "assistant", "Chat: minutes per message",
         "A Chat answer still running after this long is stopped (the conversation goes on with the next message).",
         "int", 15, lo=1, hi=240, unit="min", env="SINGLESTORE_MCP_CHAT_MINUTES", applies="next_run"),
    Spec("assistant.chat_max_turns", "assistant", "Chat: steps per message",
         "A Chat answer is stopped after this many steps (Claude's messages and tool calls).",
         "int", 80, lo=5, hi=1000, unit="steps", env="SINGLESTORE_MCP_CHAT_MAX_TURNS", applies="next_run"),
    Spec("assistant.chat_budget_usd", "assistant", "Chat: USD per message",
         "A Chat answer that cost more than this is pointed out in the conversation (split the next question).",
         "int", 3, lo=1, hi=100, unit="USD", env="SINGLESTORE_MCP_CHAT_BUDGET_USD", applies="next_run"),
    Spec("assistant.chat_total_usd", "assistant", "Chat: USD per conversation",
         "A conversation stops at this cost (Claude Code's own budget limit); start a new one to go on.",
         "int", 30, lo=1, hi=1000, unit="USD", env="SINGLESTORE_MCP_CHAT_TOTAL_USD", applies="next_run"),
    Spec("assistant.chat_confirm_s", "assistant", "Chat: confirm timeout",
         "How long an answer waits for you to confirm an action card; after that it ends its turn and the card waits "
         "(confirm it later and the action runs then).",
         "int", 300, lo=10, hi=3600, unit="s", env="SINGLESTORE_MCP_CHAT_CONFIRM_SECONDS", applies="next_run"),
)
BY_KEY = {s.key: s for s in SPECS}

_lock = threading.Lock()
_cache: dict[str, Any] = {"path": None, "mtime": None, "values": {}}


class SettingError(ValueError):
    """A value that can't be a setting's value (unknown key, wrong type)."""


def _path() -> Path:
    return data_dir() / FILE


# ----------------------------------------------------------------------------- validation

def coerce(spec: Spec, value: Any, strict: bool = True) -> Any:
    """``value`` as a valid value of ``spec``: numbers clamped to the limits, text trimmed. Raises SettingError when it
    can't be one (``strict=False``: returns the default instead, for values read from the file or the environment)."""
    try:
        return _coerce(spec, value)
    except (TypeError, ValueError) as exc:
        if strict:
            raise SettingError(f"{spec.label}: {exc}") from None
        return spec.default


def _coerce(spec: Spec, value: Any) -> Any:
    if spec.kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in (*_OFF, "1", "true", "yes", "on"):
            return value.strip().lower() not in _OFF
        raise ValueError("expected on or off")
    if spec.kind == "int":
        if isinstance(value, bool):
            raise ValueError("expected a number")
        n = float(value)
        if n != n:  # NaN
            raise ValueError("expected a number")
        if spec.lo is not None:
            n = max(spec.lo, n)
        if spec.hi is not None:
            n = min(spec.hi, n)
        return int(round(n))
    if spec.kind == "choice":
        for c in spec.choices:
            if value == c or (isinstance(c, int) and not isinstance(value, bool) and _num(value) == c) or \
                    (isinstance(c, str) and isinstance(value, str) and value.strip().lower() == c):
                return c
        raise ValueError(f"one of {', '.join(map(str, spec.choices))}")
    if spec.kind == "multi":
        if isinstance(value, str):
            value = [v for v in value.split(",") if v.strip()]
        if not isinstance(value, (list, tuple)):
            raise ValueError("expected a list")
        bad = [v for v in value if v not in spec.choices]
        if bad:
            raise ValueError(f"unknown: {', '.join(map(str, bad))}")
        return [c for c in spec.choices if c in value]  # in the spec's order, no duplicates
    if spec.kind == "text":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("expected text")
        text = value.strip()
        if len(text) > spec.max_len or any(ord(ch) < 32 for ch in text):
            raise ValueError(f"at most {spec.max_len} characters, no control characters")
        return text
    raise ValueError(f"unknown kind {spec.kind}")


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _env_value(spec: Spec) -> tuple[bool, Any]:
    """(set, value) of the setting's environment variable; an empty variable counts as not set."""
    if not spec.env:
        return False, None
    raw = os.environ.get(spec.env)
    if raw is None or not raw.strip():
        return False, None
    if spec.env_parse is not None:
        try:
            return True, spec.env_parse(raw)
        except (TypeError, ValueError):
            return True, spec.default
    if spec.key in ("assistant.model", "assistant.effort"):
        return True, raw.strip()  # any model / effort the claude CLI knows, as before
    return True, coerce(spec, raw.strip(), strict=False)


# ----------------------------------------------------------------------------- file

def _stored() -> dict[str, Any]:
    """The user's values from the file (valid ones only), cached by modification time."""
    path = _path()
    try:
        st = path.stat()
        mtime = (st.st_mtime_ns, st.st_size)  # the size too: two quick writes can share a timestamp
    except OSError:
        mtime = None
    with _lock:
        if _cache["path"] == str(path) and _cache["mtime"] == mtime:
            return _cache["values"]
    values: dict[str, Any] = {}
    if mtime is not None:
        try:
            data = fileio.read_json(path, {})
        except OSError:
            data = {}
        raw = data.get("values") if isinstance(data, dict) else None
        if isinstance(raw, dict):
            for key, value in raw.items():
                spec = BY_KEY.get(key)
                if spec is not None:
                    try:
                        values[key] = _coerce(spec, value)
                    except (TypeError, ValueError):
                        pass  # a hand-edited or old value: the default instead
    with _lock:
        _cache.update(path=str(path), mtime=mtime, values=values)
    return values


def _save(values: dict[str, Any]) -> None:
    path = _path()
    fileio.write_json(path, {"version": 1, "values": values}, indent=2)
    with _lock:
        _cache.update(path=None, mtime=None, values={})


# ----------------------------------------------------------------------------- API

def get(key: str) -> Any:
    """The setting's value in effect: its environment variable, else the user's value, else the default."""
    spec = BY_KEY[key]
    is_set, value = _env_value(spec)
    if is_set:
        return value
    stored = _stored()
    return stored[key] if key in stored else spec.default


def values(prefix: str = "") -> dict[str, Any]:
    """Every setting's value in effect (those whose key starts with ``prefix``)."""
    return {s.key: get(s.key) for s in SPECS if s.key.startswith(prefix)}


def overridden(key: str) -> str | None:
    """The environment variable that sets this setting now, or None."""
    spec = BY_KEY[key]
    return spec.env if _env_value(spec)[0] else None


def set_many(changes: dict[str, Any]) -> dict[str, Any]:
    """Validate and store the user's values (all or none). A value equal to the default is stored as "not set".
    Settings set by an environment variable are refused. Returns the values in effect afterwards."""
    clean: dict[str, Any] = {}
    errors = []
    for key, value in (changes or {}).items():
        spec = BY_KEY.get(key)
        if spec is None:
            errors.append(f"unknown setting {key!r}")
            continue
        if overridden(key):
            errors.append(f"{spec.label} is set by the environment variable {spec.env}")
            continue
        try:
            clean[key] = coerce(spec, value)
        except SettingError as exc:
            errors.append(str(exc))
    if errors:
        raise SettingError("; ".join(errors))
    with _lock:
        _cache.update(path=None, mtime=None, values={})
    stored = dict(_stored())
    for key, value in clean.items():
        if value == BY_KEY[key].default:
            stored.pop(key, None)
        else:
            stored[key] = value
    _save(stored)
    return values()


def set(key: str, value: Any) -> Any:  # noqa: A001 - settings_store.set reads naturally
    return set_many({key: value})[key]


def reset(keys: list[str] | None = None) -> dict[str, Any]:
    """Back to the defaults (every setting, or only ``keys``)."""
    stored = dict(_stored())
    for key in keys if keys is not None else list(stored):
        if key not in BY_KEY:
            raise SettingError(f"unknown setting {key!r}")
        stored.pop(key, None)
    _save(stored)
    return values()


def describe() -> dict[str, Any]:
    """Everything the Settings view shows: sections, and per setting its spec, value, default and env override."""
    stored = _stored()
    items = []
    for s in SPECS:
        env = overridden(s.key)
        items.append({
            "key": s.key, "section": s.section, "label": s.label, "help": s.help, "kind": s.kind,
            "default": s.default, "value": get(s.key), "changed": s.key in stored and not env,
            "min": s.lo, "max": s.hi, "unit": s.unit, "zero": s.zero, "max_len": s.max_len if s.kind == "text" else None,
            "choices": [{"value": c, "label": s.labels[i] if i < len(s.labels) else str(c)} for i, c in enumerate(s.choices)],
            "env": s.env, "env_set": env, "applies": s.applies,
        })
    return {"sections": [{"key": k, "title": t, "help": h} for k, (t, h) in SECTIONS.items()], "settings": items,
            "file": str(_path())}


# ----------------------------------------------------------------------------- getters for callers

def statement_timeout_s() -> float | None:
    """Seconds a SQL Editor statement may run (None: no limit)."""
    minutes = get("sql.statement_timeout_min")
    return None if minutes <= 0 else minutes * 60.0


def names_prefs() -> dict[str, Any]:
    """Names on screen: per kind (user, host, connection, viya) "presenter" | "always" | "never", and presenter_zoom."""
    out: dict[str, Any] = {k: get(f"names.{k}") for k in NAME_KINDS}
    out["presenter_zoom"] = bool(get("names.presenter_zoom"))
    return out


def cluster_refresh_s() -> int:
    """The Cluster Monitor's refresh interval (seconds): sent as ``refresh_s`` in every Cluster Monitor result, so a
    change applies at the open view's next refresh."""
    return int(get("monitoring.cluster_refresh_s"))


def editor_prefs() -> dict[str, Any]:
    """What a new SQL Editor tab starts with."""
    return {"default_database": get("sql.default_database") or None, "continue_on_error": bool(get("sql.continue_on_error")),
            "capture": bool(get("sas.capture")), "statement_timeout_min": get("sql.statement_timeout_min")}


def security_prefs() -> dict[str, Any]:
    """What the Security view opens with."""
    return {"default_tab": get("security.default_tab"), "unused_days": get("security.unused_days"),
            "flags": list(get("security.flags")), "only_groups_with_users": bool(get("security.only_groups_with_users")),
            "pools_auto_refresh": bool(get("security.pools_auto_refresh")), "change_mode": get("security.change_mode")}


def chat_limits() -> dict[str, Any]:
    """The Chat view's limits: per message (minutes, steps, USD) and per conversation (USD), and how long an answer
    waits for the user's confirmation."""
    return {"minutes": get("assistant.chat_minutes"), "steps": get("assistant.chat_max_turns"),
            "budget_usd": get("assistant.chat_budget_usd"), "total_usd": get("assistant.chat_total_usd"),
            "confirm_seconds": get("assistant.chat_confirm_s")}


def ui_prefs() -> dict[str, Any]:
    """What every view may need at once (theme)."""
    return {"theme": get("general.theme")}
