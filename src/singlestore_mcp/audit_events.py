"""Audit events of a user's Studio (server version only): one event per tool call, sent to the hub.

Every action in Studio is a tool call - from a view in the Workspace (``browser_view.call``) or from the Chat
(``chat.run_tool``). Both call :func:`record`. In server mode the event goes to the hub as one ``STUDIO-AUDIT {json}``
line on stdout, which only the hub reads; the hub adds the time and the user, applies the audit level and the SQL
mode set by the Studio admin, and writes it to its audit log (``hub/audit.py``). On the desktop this does nothing.

An event names the tool, its kind (:data:`KINDS`), where it came from, how it went, the arguments in short and the
SQL / code / question text in full (the hub cuts or fingerprints it). Never a secret: arguments whose name looks like
one are dropped here and again in the hub.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
from typing import Any

from . import server_mode

PREFIX = "STUDIO-AUDIT "
# kind of an action, from the most to the least sensitive
KINDS = ("security", "delete", "change", "run", "ask", "read")

# Tools that are the Workspace's own plumbing, not something the user does: drafts saved while typing, tab order,
# warming an assistant, hand-overs between views, status polls. Never logged.
IGNORE = frozenset({
    "sql_editor_save_draft", "sql_editor_tab_activate", "sql_editor_tab_reorder", "sql_editor_tab_rename",
    "sql_editor_tab_new", "sql_editor_tab_close", "sql_editor_assistant_warm", "notebook_assistant_warm",
    "query_history_assistant_warm", "workload_assistant_warm", "chat_warm", "sas_prewarm", "browser_reset_links",
    "workload_handoff_put", "workload_handoff_take", "chat_handoff", "chat_status", "sql_editor_ask_cancel",
    "query_history_ask_cancel",
})
# Changes to who can do what, sign-ins and saved credentials: kept at every audit level.
SECURITY = frozenset({
    "security_change_apply", "connection_save", "connection_delete", "connection_sso_sign_in", "connection_helios_ca",
    "sas_connection_save", "sas_connection_delete", "sas_viya_save", "sas_viya_sign_in", "sas_viya_sign_out",
    "settings_llm_save", "settings_llm_key", "settings_llm_delete",
})
# Questions to an assistant (the Chat, Ask Claude in a view): logged at the "everything" level.
ASK = frozenset({
    "chat_start", "chat_send", "sql_editor_ask", "sql_editor_explain_ask", "notebook_ask", "query_history_ask",
    "query_history_ask_compare", "workload_ask",
})
# Code that runs (SAS, notebook cells): what it does can't be told from the text.
RUN = frozenset({"sas_execute", "notebook_run", "notebook_sas_python", "notebook_sas_cell", "workload_run",
                 "workload_start", "load_file_start"})

# Tools that run the SQL they are given: their kind is the SQL's (a SELECT reads, anything else changes). Other tools
# with SQL in their arguments (saving a statement, a workload) keep the kind of the tool itself.
RUNS_SQL = frozenset({"run_sql", "sql_editor_query", "sql_editor_execute", "sql_editor_explain", "sql_editor_profile",
                      "query_grid", "sas_query", "query_history_compare_start", "query_history_compare_statements_start"})
SQL_KEYS = ("sql", "query", "statement", "statements")
TEXT_KEYS = (*SQL_KEYS, "source", "code", "text", "question", "prompt")
_SECRET = re.compile(r"token|secret|password|passwd|code_verifier|cookie|key$|^key|apikey|api_key|authorization|credential",
                     re.I)
_READ_SQL = re.compile(r"^\s*(select|show|desc|describe|explain|use|values|table)\b", re.I)
_WRITE_WORD = re.compile(r"\b(insert|update|delete|replace|merge|create|alter|drop|truncate|grant|revoke|call|load|set)\b",
                         re.I)
_lock = threading.Lock()
_annotations: dict[int, dict[str, str]] = {}


def enabled() -> bool:
    return server_mode.enabled()


def _tool_kinds(mcp: Any) -> dict[str, str]:
    """{tool: read / delete / change} from the tools' MCP annotations (read once per server)"""
    got = _annotations.get(id(mcp))
    if got is None:
        import asyncio

        got = {}
        try:
            for t in asyncio.run(mcp.list_tools()):
                a = t.annotations
                ro = bool(a is not None and getattr(a, "read_only_hint", None))
                de = bool(a is not None and getattr(a, "destructive_hint", None))
                got[t.name] = "read" if ro else "delete" if de else "change" if a is not None else ""
        except Exception:  # noqa: BLE001 - classify by name then
            got = {}
        _annotations[id(mcp)] = got
    return got


def sql_kind(sql: str) -> str:
    """read when every statement only reads, else change (one write in a script makes it a change)"""
    parts = [p for p in re.split(r";\s*(?:\n|$)", sql or "") if p.strip()]
    if not parts:
        return "read"
    for p in parts:
        body = re.sub(r"(--[^\n]*|/\*.*?\*/)", " ", p, flags=re.S).strip()
        if _READ_SQL.match(body):
            continue
        if re.match(r"^\s*with\b", body, re.I) and not _WRITE_WORD.search(body):
            continue
        return "change"
    return "read"


def kind_of(name: str, args: dict[str, Any], mcp: Any = None) -> str:
    if name in SECURITY:
        return "security"
    if name in ASK:
        return "ask"
    sql = next((args[k] for k in SQL_KEYS if isinstance(args.get(k), str) and args[k].strip()), None)
    if sql is not None and name in RUNS_SQL:
        return sql_kind(sql)
    if name in RUN:
        return "run"
    k = _tool_kinds(mcp).get(name, "") if mcp is not None else ""
    if k:
        return k
    # the MCP server's own tools carry no annotations: by name
    if re.match(r"^(list_|describe_|get_|show_)|_status$|_info$", name):
        return "read"
    if name.startswith(("drop_", "delete_")):
        return "delete"
    return "change"


def fingerprint(text: str) -> str:
    """the same statement with other values gives the same fingerprint (literals and numbers taken out)"""
    t = re.sub(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"", "?", text or "")
    t = re.sub(r"\b\d+(?:\.\d+)?\b", "?", t)
    t = re.sub(r"\s+", " ", t).strip().lower()
    return hashlib.sha256(t.encode("utf-8")).hexdigest()[:16]


def _short(v: Any) -> Any:
    if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        return v if len(v) <= 120 else v[:117] + "..."
    if isinstance(v, (list, tuple)):
        return f"[{len(v)} items]"
    if isinstance(v, dict):
        return "{" + ", ".join(list(map(str, v))[:8]) + ("…" if len(v) > 8 else "") + "}"
    return str(v)[:120]


def event(source: str, name: str, args: dict[str, Any] | None, ok: bool, ms: int, error: str = "",
          mcp: Any = None) -> dict[str, Any] | None:
    """the event of one call (None for the Workspace's plumbing)"""
    if name in IGNORE:
        return None
    args = args if isinstance(args, dict) else {}
    ev: dict[str, Any] = {"source": source, "tool": name, "kind": kind_of(name, args, mcp), "ok": bool(ok), "ms": int(ms)}
    small = {k: _short(v) for k, v in args.items() if k not in TEXT_KEYS and not _SECRET.search(k)}
    if small:
        ev["args"] = small
    text_key = next((k for k in TEXT_KEYS if isinstance(args.get(k), str) and args[k].strip()), None)
    if text_key:
        ev["text_field"] = text_key
        ev["text"] = args[text_key]
        ev["text_fp"] = fingerprint(args[text_key])
    try:
        from . import connections

        p = connections.active()
        if p is not None:
            ev["connection"] = p.name
    except Exception:  # noqa: BLE001 - no connection yet
        pass
    if not ok and error:
        ev["error"] = error[:300]
    return ev


def send(ev: dict[str, Any]) -> None:
    line = PREFIX + json.dumps(ev, ensure_ascii=False, default=str)
    with _lock:
        try:
            print(line, file=sys.stdout, flush=True)
        except (OSError, ValueError):  # stdout gone (the hub stopped): nothing to tell
            pass


def record(source: str, name: str, args: dict[str, Any] | None, ok: bool, ms: int, error: str = "", mcp: Any = None) -> None:
    """one call, told to the hub (server mode only; never raises)"""
    if not enabled():
        return
    try:
        ev = event(source, name, args, ok, ms, error, mcp)
        if ev is not None:
            send(ev)
    except Exception:  # noqa: BLE001 - auditing never breaks the call itself
        pass


def result_error(result: dict[str, Any]) -> tuple[bool, str]:
    """(ok, error message) of a tool result as the views get it"""
    if not result.get("isError"):
        return True, ""
    return False, " ".join(str(c.get("text") or "") for c in result.get("content") or [] if isinstance(c, dict))
