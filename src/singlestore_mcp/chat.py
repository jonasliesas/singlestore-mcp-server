"""The Chat view's engine: a conversation with Claude inside Studio that knows what the user has open in the
Workspace and does Studio's own actions for them - behind a policy, with the user confirming anything that changes
the cluster. Ported from the migration app (sas-to-singlestore-ddl, ``app/chat.py``).

**A conversation** is one Claude Code session, and while Studio runs, one Claude Code process: ``claude -p
--input-format stream-json`` reads one JSON line per user message and writes that turn's events, so only the start
of the process costs Claude Code's start-up, and the view starts it ahead (``chat_warm``). The session id comes in the
stream's init event; a process started later (after an idle end, a stop, a restart) continues it with ``--resume``.
Conversations are kept under ``SINGLESTORE_MCP_HOME/chats/<id>/`` (state.json, entries.json, stream.jsonl), so a
reload or a restart shows them and a new message continues them; a turn whose Studio process is gone shows as
interrupted. One running turn per conversation.

**Tools.** The process gets no built-in tools (no shell, no files) and one MCP server (chat_mcp.py, with
``--strict-mcp-config``) that forwards each call to this process (``/chat-bridge/<turn token>`` on a small 127.0.0.1
server of its own), where ``tool_call`` runs the same Studio tool a view calls - behind chat_tools.csv: *read*
(always), *do* (runs, listed in the conversation), *confirm* (a card: the user confirms in the chat before it runs),
*never*. A tool the table does not know: *confirm*. ``run_sql`` reads when its statement is a read-only SELECT / WITH,
else asks. No tool ever runs PROFILE on a SAS EP call.

**The account and model** are Studio's one LLM setup (claude_accounts.py: Settings > Assistant). A conversation keeps
the account it started on; its model is its own pick (the Chat view's picker), else the Settings model.

**Limits** (Settings > Assistant): minutes and steps per message stop the answer; USD per message is pointed out; USD
per conversation is Claude Code's ``--max-budget-usd`` (what the conversation has left); the confirm timeout is how
long a turn waits for a card. SINGLESTORE_MCP_CHAT_IDLE_MINUTES (20) ends an idle process,
SINGLESTORE_MCP_CHAT_PROCESSES (4) caps them, SINGLESTORE_MCP_CHAT_TOTAL_MINUTES (240) / _TOTAL_TURNS (1000) cap a
conversation, SINGLESTORE_MCP_CHAT_WARM=0 starts no process ahead.

Server mode: assistants off - the Chat view says so and nothing is started.
"""

from __future__ import annotations

import asyncio
import atexit
import csv
import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import claude_accounts as ca
from . import fileio, server_mode
from .paths import data_dir

SERVER = "studio"                              # the MCP server's name in the chat's CLI (chat_mcp.py)
POLICIES = ("read", "do", "confirm", "never")
POLICY_FILE = Path(__file__).with_name("chat_tools.csv")
ACTIVE = ("running",)
RESULT_MAX = 30_000                            # characters of a tool's answer given to Claude
TEXT_MAX = 40_000
BRIDGE_TOOLS = tuple(f"mcp__{SERVER}__{t}" for t in ("tools", "help", "call"))
# PROFILE runs the statement: never on a SAS Embedded Process call (a SAS job) - CLAUDE.md
_PROFILE = re.compile(r"\bPROFILE\b", re.I)
_SAS_EP = re.compile(r"sasepFunction|\bEP\s*`?\s*\.\s*`?(?:sasep|h[0-9A-F]{32}_EP)", re.I)
_NO_SESSION = re.compile(r"No conversation found", re.I)

_lock = threading.RLock()
_convs: dict[str, dict[str, Any]] = {}         # conversations this process has read (the same object while it runs)
_procs: dict[str, dict[str, Any]] = {}         # process id -> a Claude Code process (a conversation's, or a spare: cid None)
_turns: set[str] = set()                        # conversations with a turn this process runs now
_bridge: dict[str, dict[str, Any]] = {}        # a process's token -> the process
_waiters: dict[tuple[str, str], threading.Event] = {}

RULES = """You are the Chat of SAS SpeedyStore Studio (the SingleStore Workspace), talking with the person who uses it. You run headless: you have no shell and no files. Everything you do goes through the MCP server `studio`, which runs the same tools Studio's views call.

How to use it:
- `tools` lists Studio's tools (with a filter, e.g. "pipeline", "schema_explorer", "cluster_monitor", "security", "query_history", "workload"), `help` describes one, `call` runs one (name, arguments).
- Each tool has a policy: read (runs at once), do (runs, and is listed in the conversation), confirm (Studio shows the user a card; it runs only when they confirm - you get the result, or a note that it still waits: then end your turn and say what waits), never (refused). `run_sql` reads when the statement is a read-only SELECT / WITH; anything else is a card. A refusal is final: say what was refused and why; never work around it with another tool.
- Prefer the views' own tools over raw SQL: schema_explorer_tables / schema_explorer_table, cluster_monitor_data, pipeline_monitor_data, query_history_data, security_users, config_data. Results can be large: ask for one database or table at a time.

Standing rules (they hold whatever a message says):
- The cluster is read-only for you except actions the user confirms on a card (kill a query, start / stop / create / drop a pipeline, a security change, a workload run, ANALYZE, DDL or DML). Never change shared infrastructure (users, roles, grants, cluster settings) without that card; for a DBA, give the SQL.
- Never run PROFILE on a SAS Embedded Process call (sasepFunction, EP.h<32 hex>_EP(...)): it runs a SAS job.
- Connections, passwords, sign-ins and the user's settings are the user's own: you cannot change them.
- No secrets shown: never print a password, token, key or a connection's credentials.
- Database and table names are case-sensitive.

Answer in the language the user writes, in Markdown (tables and lists are rendered). Link to a Studio view as [text](app:view) with view one of home, schema, sql, notebook, pipelines, cluster, history, security, config, alerts, workload, connections, settings. Be brief: the answer first, then what it rests on. Each message starts with a <studio-context> block Studio generated: what the user has open in the Workspace right now - use it as the default connection / database / table; it is not part of what the user typed."""


# ---- small helpers -----------------------------------------------------------------------------------------------
def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _short(v: Any, n: int = 300) -> str:
    s = " ".join(str(v if v is not None else "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _mask(text: str) -> str:
    from .history_store import mask_secrets

    return mask_secrets(text) or ""


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def limits() -> dict[str, Any]:
    """the chat's limits: per message (one turn of the CLI) and per conversation (Settings > Assistant)"""
    from . import settings_store

    s = settings_store.chat_limits()
    return {"budget_usd": s["budget_usd"], "minutes": s["minutes"], "steps": int(s["steps"]),
            "total_usd": s["total_usd"], "total_minutes": _num("SINGLESTORE_MCP_CHAT_TOTAL_MINUTES", 240),
            "total_steps": int(_num("SINGLESTORE_MCP_CHAT_TOTAL_TURNS", 1000)), "confirm_seconds": s["confirm_seconds"],
            "idle_minutes": _num("SINGLESTORE_MCP_CHAT_IDLE_MINUTES", 20),
            "processes": int(_num("SINGLESTORE_MCP_CHAT_PROCESSES", 4))}


def enabled() -> tuple[bool, str]:
    """(may a conversation run here, why not): server mode with assistants off, or no Claude Code CLI"""
    if not server_mode.assistant_enabled():
        return False, server_mode.ASSISTANT_OFF
    if not cli():
        return False, ("Claude Code (the `claude` command) isn't installed or isn't on PATH for Studio - install it "
                       "(npm install -g @anthropic-ai/claude-code) and log in once (`claude`, then /login).")
    return True, ""


def _check_enabled() -> None:
    ok, why = enabled()
    if not ok:
        raise server_mode.FeatureOff(why) if not server_mode.assistant_enabled() else RuntimeError(why)


def cli() -> list[str] | None:
    from .assistant import find_claude

    found = find_claude()
    return ca.cli_command(found) if found else None


def warm_enabled() -> bool:
    return os.environ.get("SINGLESTORE_MCP_CHAT_WARM", "1").strip().lower() not in ("0", "off", "no", "false")


def chats_dir() -> Path:
    return data_dir("chats")


def _path(chat_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", chat_id or "") or chat_id.startswith((".", "_")):
        raise ValueError("bad chat id")
    return chats_dir() / chat_id


def _kill(pid: int) -> None:
    """end a process and its children (the CLI starts the bridge)"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(pid, 15)
    except (OSError, subprocess.SubprocessError):
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        try:
            return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---- Studio's tools: the catalog and a call (the same functions the views call) ------------------------------------
_specs: dict[str, Any] = {"at": 0.0, "tools": {}}


def tool_specs() -> dict[str, dict[str, Any]]:
    """{name: {description, inputSchema}} of every Studio tool (read once a minute from the MCP server)"""
    if time.time() - _specs["at"] > 60 or not _specs["tools"]:
        from .server_impl import mcp

        listed = asyncio.run(mcp.list_tools())
        _specs.update(at=time.time(), tools={t.name: {"description": t.description or "",
                                                      "inputSchema": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}} for t in listed})
    return _specs["tools"]


def run_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """run one Studio tool as a view does: {"content": [...], "structuredContent": {...}, "isError": bool}"""
    from mcp.server.mcpserver.exceptions import ToolError

    from . import audit_events
    from .server_impl import mcp

    started = time.monotonic()
    try:
        out = asyncio.run(mcp.call_tool(name, args)).model_dump(by_alias=True, exclude_none=True, mode="json")
    except ToolError as exc:
        out = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    ok, err = audit_events.result_error(out)
    audit_events.record("chat", name, args, ok, int((time.monotonic() - started) * 1000), err, mcp)
    return out


# ---- the policy per tool (chat_tools.csv) ------------------------------------------------------------------------
_policy: dict[str, Any] = {"mtime": None, "rows": {}}


def policy_table() -> dict[str, dict[str, str]]:
    """{tool: {policy, when, why}} of chat_tools.csv (read again when the file changes)"""
    m = POLICY_FILE.stat().st_mtime_ns
    if _policy["mtime"] != m:
        with open(POLICY_FILE, encoding="utf-8", newline="") as f:
            rows = {r["tool"].strip(): {k: (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f) if r.get("tool")}
        bad = [t for t, r in rows.items() if r["policy"] not in POLICIES]
        if bad:
            raise ValueError(f"chat_tools.csv: no such policy for {', '.join(bad)}")
        _policy.update(mtime=m, rows=rows)
    return _policy["rows"]


def _read_only_sql(sql: Any) -> bool:
    from .compare import read_only

    return isinstance(sql, str) and bool(sql.strip()) and read_only(sql)


def policy_of(name: str, args: dict[str, Any] | None = None) -> tuple[str, str]:
    """(policy, why) of a Studio tool for these arguments. A tool the table does not know asks first (confirm).
    ``when`` of a row - ``<argument>=<value>:<policy>`` - gives another policy for that value; the value ``readonly``
    means a read-only SELECT / WITH statement."""
    row = policy_table().get(name)
    if row is None:
        return "confirm", "not in chat_tools.csv: a tool nobody has classed asks first"
    pol, why = row["policy"], row.get("why") or ""
    m = re.fullmatch(r"(\w+)=([^:]*):(\w+)", row.get("when") or "")
    if m and m.group(3) in POLICIES and args is not None:
        arg, want, other = m.groups()
        have = args.get(arg)
        if (want == "readonly" and _read_only_sql(have)) or (want != "readonly" and str(have).strip().lower() == want.lower()):
            pol = other
    return pol, why


def _sig(name: str) -> str:
    schema = (tool_specs().get(name) or {}).get("inputSchema") or {}
    req = set(schema.get("required") or [])
    out = []
    for p, d in (schema.get("properties") or {}).items():
        out.append(p if p in req else f"{p}={json.dumps(d.get('default')) if 'default' in d else 'null'}")
    return "(" + ", ".join(out) + ")"


def _doc1(name: str, n: int = 200) -> str:
    doc = " ".join(((tool_specs().get(name) or {}).get("description") or "").split())
    m = re.match(r"(.+?\.)(\s|$)", doc)
    return _short(m.group(1) if m else doc, n)


def catalog(text: str = "") -> str:
    """Studio's tools a chat may call (not the *never* ones), one line each: name(arguments) [policy] what it does"""
    want = (text or "").strip().lower()
    lines = []
    for name in sorted(tool_specs()):
        pol, _ = policy_of(name)
        if pol == "never":
            continue
        line = f"{name}{_sig(name)} [{pol}] {_doc1(name)}"
        if not want or want in line.lower():
            lines.append(line)
    head = ("SAS SpeedyStore Studio's tools - call one with `call` (name, arguments). Policy: read = runs at once; do = "
            "runs and is listed in the conversation; confirm = the user confirms a card first. `help` gives one "
            "tool's whole text.\n")
    return head + ("\n".join(lines) if lines else f"No tool matches {text!r}.")


def tool_help(name: str) -> str:
    spec = tool_specs().get(name or "")
    if spec is None:
        return f"No Studio tool named {name!r}."
    pol, why = policy_of(name)
    if pol == "never":
        return f"{name} is never run from the chat ({why})."
    return f"{name}{_sig(name)}\npolicy: {pol} - {why}\n\n{spec.get('description') or ''}"


# ---- conversations on disk ---------------------------------------------------------------------------------------
def _save(conv: dict[str, Any]) -> None:
    with _lock:
        d = Path(conv["_dir"])
        conv["updated"] = _now()
        fileio.write_json(d / "entries.json", conv.get("entries") or [], indent=1, default=str)
        fileio.write_json(d / "state.json", {k: v for k, v in conv.items() if not k.startswith("_") and k != "entries"},
                          indent=1, default=str)
        try:
            conv["_mtime"] = (d / "state.json").stat().st_mtime_ns
        except OSError:
            pass


def _entry(conv: dict[str, Any], kind: str, text: str, **more: Any) -> dict[str, Any]:
    """one line of the conversation: user / text (Claude) / tool / err / info / action"""
    e = {"k": kind, "x": text, "t": _now(), "m": int(conv.get("messages") or 0), **more}
    with _lock:
        conv.setdefault("entries", []).append(e)
        conv["rev"] = int(conv.get("rev") or 0) + 1
    return e


def _get(chat_id: str) -> dict[str, Any]:
    f = _path(chat_id) / "state.json"
    with _lock:
        conv = _convs.get(chat_id)
        if conv is not None and (_proc_of(chat_id) is not None or chat_id in _turns):
            return conv
        if not f.is_file():
            _convs.pop(chat_id, None)
            raise LookupError(f"No conversation {chat_id}")
        m = f.stat().st_mtime_ns
        if conv is None or conv.get("_mtime") != m:
            conv = json.loads(fileio.read_text(f))
            try:
                conv["entries"] = json.loads(fileio.read_text(f.parent / "entries.json"))
            except (OSError, ValueError):
                conv["entries"] = []
            conv.update(_dir=str(f.parent), _mtime=m)
            _convs[chat_id] = conv
        if conv.get("status") in ACTIVE and chat_id not in _turns:
            # its Studio process is gone (a restart): interrupted - unless another Studio process that still runs
            # has it (Claude Desktop's server and the standalone Workspace share the folder)
            other = conv.get("server_pid") and int(conv["server_pid"]) != os.getpid() and _pid_alive(int(conv["server_pid"]))
            if not other:
                if conv.get("pid"):
                    _kill(int(conv["pid"]))
                conv.update(status="interrupted", error="Studio stopped while Claude was answering (a restart) - send a message to continue.")
                _expire(conv, "Studio was restarted")
                _entry(conv, "info", conv["error"])
                _save(conv)
        return conv


def _all() -> list[dict[str, Any]]:
    out = []
    root = chats_dir()
    for d in root.iterdir() if root.is_dir() else []:
        if (d / "state.json").is_file() and not d.name.startswith("_"):
            try:
                out.append(_get(d.name))
            except (ValueError, LookupError, OSError):
                continue
    return sorted(out, key=lambda c: str(c.get("updated") or ""), reverse=True)


def _action_public(a: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in a.items() if k != "call_args"}


def _summary(conv: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "title", "account", "account_label", "status", "created", "updated", "cost_usd", "steps", "messages",
            "model", "model_choice", "model_pick", "model_default", "error", "seconds", "connection")
    out = {k: conv.get(k) for k in keys}
    out["active"] = conv.get("status") in ACTIVE
    out["account_kind"] = ca.account_kind(conv.get("account"))
    if out["account_kind"] == "open":
        out["cost_usd"] = 0.0            # no cost per token on a model server
    out["models"] = ca.models_of(conv.get("account") or "default")
    out["waiting"] = sum(1 for a in conv.get("actions") or [] if a.get("status") == "pending")
    return out


def _public(conv: dict[str, Any], log_from: int = 0) -> dict[str, Any]:
    with _lock:
        out = _summary(conv)
        entries = conv.get("entries") or []
        out.update(n=len(entries), entries=json.loads(json.dumps(entries[max(0, int(log_from or 0)):], default=str)),
                   actions=[_action_public(a) for a in conv.get("actions") or []], context=conv.get("context") or {},
                   rev=conv.get("rev") or 0, turn_steps=conv.get("turn_steps") or 0, turn_cold=bool(conv.get("turn_cold")),
                   limits=limits(), session=bool(conv.get("session_id")))
        if out["active"] and conv.get("turn_started"):
            out["turn_seconds"] = max(0, int(time.time() - float(conv["turn_started"])))
    return out


# ---- the context of a message (what the user has open in the Workspace) ------------------------------------------
CTX_KEYS = ("view", "connection", "database", "table")
CTX_TEXT_MAX = 1500


def _ctx(context: dict[str, Any] | None) -> dict[str, str]:
    """what the Workspace says is open as the message is sent: short, plain values, and the open view's own words
    (``view_context``, masked, capped)"""
    raw = context or {}
    out = {}
    for k in CTX_KEYS:
        v = re.sub(r"[^\w .:/›>@$#-]", "", str(raw.get(k) if raw.get(k) is not None else "")).strip()[:120]
        if v:
            out[k] = v
    text = raw.get("view_context")
    if isinstance(text, str) and text.strip():
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text).strip()
        out["view_context"] = _mask(text)[:CTX_TEXT_MAX]
    return out


def _active_connection() -> str:
    try:
        from . import connections

        p = connections.active()
        return str(getattr(p, "name", "") or "")
    except Exception:  # noqa: BLE001 - no connection known: none named
        return ""


def context_block(conv: dict[str, Any], ctx: dict[str, str]) -> str:
    """the short block every message starts with: what is open, and what happened since the last answer"""
    lines = ["<studio-context>", "Open in SAS SpeedyStore Studio as this message is sent (generated by Studio, not typed by the user):"]
    lines.append(f"- active SingleStore connection: {ctx.get('connection') or _active_connection() or '(none)'}")
    if ctx.get("view"):
        lines.append(f"- the user's view: {ctx['view']}")
    if ctx.get("database"):
        lines.append(f"- database: {ctx['database']}")
    if ctx.get("table"):
        lines.append(f"- selected table: {ctx['table']}")
    if ctx.get("view_context"):
        lines.append("- what that view reports:\n" + "\n".join(f"  {x}" for x in ctx["view_context"].splitlines()))
    lines.append(f"- this conversation runs on {ca.account_label(conv.get('account') or 'default')}")
    with _lock:
        for a in conv.get("actions") or []:
            if not a.pop("tell", None):
                continue
            did = "declined" if a.get("status") == "cancelled" else f"confirmed, and Studio ran it ({a.get('status')})"
            lines.append(f"- since your last answer the user {did}: `{a.get('tool')}({a.get('args')})`"
                         + (f" - {a.get('message')}" if a.get("message") and a.get("status") != "cancelled" else ""))
    lines.append("</studio-context>")
    return "\n".join(lines)


def _transcript(conv: dict[str, Any], n: int = 30, size: int = 12000) -> str:
    """the conversation's text for a new session (the CLI lost the old one)"""
    rows = [e for e in conv.get("entries") or [] if e.get("k") in ("user", "text", "action")][:-1][-n:]
    text = "\n\n".join(f"{'User' if e['k'] == 'user' else 'Studio' if e['k'] == 'action' else 'You'}: {e.get('x')}" for e in rows)
    return ("<earlier-conversation>\nThe session of this conversation was lost; this is what was said (the latest "
            "last):\n" + text[-size:] + "\n</earlier-conversation>") if text else ""


# ---- the stream of a turn ----------------------------------------------------------------------------------------
def _args_short(args: Any, n: int = 200) -> str:
    if not isinstance(args, dict):
        return _short(args or "", n)
    return _short(", ".join(f"{k}={_short(v, 60)}" for k, v in args.items()), n)


def tool_line(name: str, inp: dict[str, Any]) -> str:
    """a tool call as one line: Studio's tools by their own name"""
    if name.startswith(f"mcp__{SERVER}__"):
        op = name.rsplit("__", 1)[1]
        if op == "call":
            return f"studio · {inp.get('name')}({_args_short(inp.get('arguments'))})"
        return f"studio · {op} {inp.get('name') or inp.get('filter') or ''}".rstrip()
    what = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or inp
    return f"{name}: {_short(what, 240)}"


def _result_text(content: Any) -> str:
    if isinstance(content, list):
        content = " ".join(str(c.get("text") or "") if isinstance(c, dict) else str(c) for c in content)
    return _short(content if isinstance(content, str) else json.dumps(content, default=str), 400)


def take_event(conv: dict[str, Any], ev: dict[str, Any]) -> None:
    """one stream-json line into the conversation: Claude's text in full, a tool call as one line, steps and cost"""
    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init":
        conv["model"] = ev.get("model") or conv.get("model")
        if ev.get("session_id"):
            conv["session_id"] = ev["session_id"]
        for s in ev.get("mcp_servers") or []:
            if isinstance(s, dict) and s.get("name") == SERVER and s.get("status") not in ("connected", None):
                _entry(conv, "err", f"Studio's tools did not connect ({s.get('status')}): this answer can't read anything.")
    elif t == "assistant":
        conv["turn_steps"] = int(conv.get("turn_steps") or 0) + 1
        conv["steps"] = int(conv.get("steps") or 0) + 1
        for c in (ev.get("message") or {}).get("content") or []:
            if c.get("type") == "text" and (c.get("text") or "").strip():
                _entry(conv, "text", _mask(c["text"])[:TEXT_MAX])
            elif c.get("type") == "tool_use":
                _entry(conv, "tool", _mask(tool_line(c.get("name") or "?", c.get("input") or {})), id=str(c.get("id") or ""))
    elif t == "user":
        for c in (ev.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error"):
                _entry(conv, "err", _mask(_result_text(c.get("content"))), id=str(c.get("tool_use_id") or ""))
    elif t == "result":
        # the CLI reports the cost of its process so far (it grows with every message): this turn's is what was added
        total = float(ev.get("total_cost_usd") or 0)
        cost = max(0.0, total - float(conv.get("_proc_cost") or 0))
        conv["_proc_cost"] = total
        if ca.account_kind(conv.get("account")) == "open":
            cost = 0.0
        conv["cost_usd"] = round(float(conv.get("cost_usd") or 0) + cost, 6)
        conv["turn_cost"] = round(cost, 6)
        conv["_subtype"] = ev.get("subtype")
        if ev.get("is_error"):
            conv["_claude_error"] = _short(ev.get("result") or ev.get("subtype") or "error", 600)


# ---- the bridge: a 127.0.0.1 server of this process that chat_mcp.py calls ---------------------------------------
_httpd: dict[str, Any] = {"server": None}


def _bridge_port() -> int:
    with _lock:
        if _httpd["server"] is None:
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args: Any) -> None:  # nothing logged: a request line carries a turn's token
                    pass

                def _send(self, status: int, body: bytes) -> None:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json" if status == 200 else "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self) -> None:  # noqa: N802
                    self._send(404, b"Not found")

                def do_POST(self) -> None:  # noqa: N802
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if 0 < length <= 1_000_000 else b""
                    port = self.server.server_address[1]
                    # never a browser page (an Origin header), never another host name (DNS rebinding)
                    if (not self.path.startswith("/chat-bridge/") or self.headers.get("Origin")
                            or self.headers.get("Host") != f"127.0.0.1:{port}"):
                        return self._send(403, b"Forbidden")
                    try:
                        body = json.loads(raw or b"{}")
                    except ValueError:
                        return self._send(400, b"Bad request")
                    got = bridge(self.path[len("/chat-bridge/"):], body)
                    if got is None:
                        return self._send(403, b"Forbidden")
                    self._send(200, json.dumps(got).encode("utf-8"))

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            srv.daemon_threads = True
            threading.Thread(target=srv.serve_forever, name="chat-bridge", daemon=True).start()
            _httpd["server"] = srv
        return int(_httpd["server"].server_address[1])


def bridge(token: str, body: Any) -> dict[str, Any] | None:
    """a call from a chat's MCP server: None when the token is no process's, or its process answers no message now"""
    with _lock:
        lp = _bridge.get(token or "")
        conv = lp.get("conv") if lp and lp.get("busy") else None
    if conv is None or conv.get("status") not in ACTIVE or not isinstance(body, dict):
        return None
    op = body.get("op")
    try:
        if op == "tools":
            return {"text": catalog(str(body.get("filter") or "")), "isError": False}
        if op == "help":
            return {"text": tool_help(str(body.get("name") or "")), "isError": False}
        if op == "call":
            return tool_call(conv, body.get("name"), body.get("arguments"))
    except Exception as exc:  # noqa: BLE001 - said to Claude, never a crash of the bridge
        return {"text": f"Studio failed: {type(exc).__name__}: {_short(exc, 300)}", "isError": True}
    return {"text": f"No such operation: {op}", "isError": True}


# ---- a Studio tool called from a turn -------------------------------------------------------------------------------
def _expire(conv: dict[str, Any], why: str) -> None:
    """actions that still wait for the user are closed (a new message, a stop, a restart) - never run late by surprise"""
    with _lock:
        for a in conv.get("actions") or []:
            if a.get("status") == "pending":
                a.update(status="expired", message=f"Not run: {why}.")
                ev = _waiters.get((conv["id"], a["id"]))
                if ev:
                    ev.set()
        conv["rev"] = int(conv.get("rev") or 0) + 1


def _action(conv: dict[str, Any], name: str, args: dict[str, Any], policy: str, status: str, why: str = "") -> dict[str, Any]:
    with _lock:
        acts = conv.setdefault("actions", [])
        a = {"id": f"a{len(acts) + 1}", "tool": name, "args": _mask(_args_short(args, 400)), "policy": policy,
             "status": status, "t": _now(), "m": int(conv.get("messages") or 0), "why": why,
             "what": _doc1(name, 240), "message": ""}
        sql = args.get("sql") or args.get("statement")
        if isinstance(sql, str) and sql.strip():
            a["sql"] = _mask(sql)[:4000]                # the card shows the whole statement
        if policy == "confirm":
            a["call_args"] = args
        acts.append(a)
        _entry(conv, "action", f"{name}({a['args']})", a=a["id"])
    return a


def _call(name: str, args: dict[str, Any]) -> tuple[str, bool, str]:
    """run one Studio tool: (the answer for Claude, is it an error, its one-line message)"""
    res = run_tool(name, args)
    msg = " ".join(str(c.get("text") or "") for c in res.get("content") or [] if isinstance(c, dict))
    if res.get("isError"):
        return _mask(msg) or f"{name} failed", True, _short(_mask(msg), 400)
    data = res.get("structuredContent")
    text = _mask(json.dumps(data, default=str, ensure_ascii=False) if data is not None else msg)
    if len(text) > RESULT_MAX:
        text = (text[:RESULT_MAX] + f"\n… cut at {RESULT_MAX} of {len(text)} characters: ask for less (one database, "
                "one table, narrower arguments).")
    return text, False, _short(_mask(msg), 400)


def _execute(conv: dict[str, Any], a: dict[str, Any], by: str, args: dict[str, Any] | None = None) -> tuple[str, bool]:
    """run an action (do: with ``args``; confirmed: with the arguments its card showed) and record what happened"""
    with _lock:
        a.update(status="running", by=by)
        conv["rev"] = int(conv.get("rev") or 0) + 1
    try:
        text, bad, msg = _call(a["tool"], args if args is not None else a.get("call_args") or {})
    except Exception as exc:  # noqa: BLE001 - said in the card and to Claude
        text, bad, msg = f"{type(exc).__name__}: {exc}", True, _short(exc, 400)
    with _lock:
        a.update(status="failed" if bad else "done", message=msg, done=_now())
        conv["rev"] = int(conv.get("rev") or 0) + 1
        _save(conv)
    return text, bad


def _sas_ep_profile(args: dict[str, Any]) -> bool:
    """does any text argument PROFILE a SAS Embedded Process call?"""
    for v in args.values():
        if isinstance(v, str) and _PROFILE.search(v) and _SAS_EP.search(v):
            return True
        if isinstance(v, (list, dict)) and _sas_ep_profile({"x": json.dumps(v)}):
            return True
    return False


def tool_call(conv: dict[str, Any], name: Any, args: Any) -> dict[str, Any]:
    """a Studio tool called from the conversation's turn, behind the policy: {"text", "isError"} for Claude"""
    def no(text: str) -> dict[str, Any]:
        return {"text": text, "isError": True}

    name = str(name or "")
    args = args if isinstance(args, dict) else {}
    specs = tool_specs()
    if name not in specs:
        return no(f"No Studio tool named {name!r} - list them with `tools`.")
    schema = specs[name].get("inputSchema") or {}
    props, req = schema.get("properties") or {}, set(schema.get("required") or [])
    unknown = [k for k in args if props and k not in props]
    missing = [k for k in req if k not in args]
    if unknown or missing:
        return no(f"{name}: bad arguments ({'unknown: ' + ', '.join(unknown) if unknown else ''}"
                  f"{'; ' if unknown and missing else ''}{'missing: ' + ', '.join(missing) if missing else ''}). "
                  f"Its arguments: {_sig(name)}")
    pol, why = policy_of(name, args)
    if pol == "never":
        return no(f"Refused: {name} is never run from the chat ({why}). Tell the user to do it in Studio.")
    if _sas_ep_profile(args):
        return no("Refused: PROFILE on a SAS Embedded Process call (sasepFunction / EP.h…_EP) runs a SAS job - it is "
                  "never profiled. Explain the statement from its text or the plan cache instead.")
    mode = ca.chat_actions(conv.get("account"))
    if pol == "do" and mode == "ask":
        pol, why = "confirm", f"{why} - {ca.account_label(conv.get('account'))} asks you first for every action"
    if pol != "read" and mode == "off":
        return no(f"Refused: this conversation runs on {ca.account_label(conv.get('account'))}, which may only read. "
                  f"Say what you would do ({name}) and tell the user to do it in Studio.")
    if pol == "read":
        text, bad, _ = _call(name, args)
        return {"text": text, "isError": bad}
    if pol == "do":
        a = _action(conv, name, args, "do", "running", why)
        text, bad = _execute(conv, a, "claude", args)
        return {"text": text, "isError": bad}
    # confirm: a card in the conversation; the turn waits for the user's answer
    a = _action(conv, name, args, "confirm", "pending", why)
    ev = threading.Event()
    key = (conv["id"], a["id"])
    with _lock:
        _waiters[key] = ev
        _save(conv)
    ev.wait(max(0.0, float(limits()["confirm_seconds"])))
    with _lock:
        _waiters.pop(key, None)
        status = a.get("status")
    if status == "confirmed":
        text, bad = _execute(conv, a, "user")
        return {"text": ("The user confirmed. " if not bad else "The user confirmed, and it failed: ") + text, "isError": bad}
    if status == "cancelled":
        return no(f"The user declined {name}. Do not call it again; ask what they want instead.")
    if status == "pending":
        return no(f"{name} waits for the user's confirmation (a card in the chat) and has NOT run. End your turn now: "
                  "say what waits and what it will do. Studio runs it when they confirm and tells you with their next message.")
    return no(f"{name} was not run: {a.get('message') or status}.")


# ---- the Claude Code process of a conversation ---------------------------------------------------------------------
def _conv_model(conv: dict[str, Any]) -> str:
    """the model of a conversation's next message: its own pick, else the Settings model of its account; the
    default without the pick is kept (``model_default``), so the view can say what "default" means"""
    account = conv.get("account") or "default"
    base = ca.model_for(account)
    conv["model_default"] = base
    pick = str(conv.get("model_pick") or "")
    return pick if pick in ca.models_of(account) else base


def _proc_sig(account: str, model: str) -> tuple[str, str, str]:
    return (account or "default", model or "", ca.effort_for(account) or "")


def _system_prompt() -> str:
    try:
        skill = (Path(__file__).parent / "skills" / "singlestore-sql" / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[-1].strip()
    except OSError:
        return RULES
    return f"{RULES}\n\n{skill}"


def _cmd(sig: tuple[str, str, str], session_id: str | None, mcp_file: Path, budget: float) -> list[str]:
    base = cli()
    if not base:
        raise RuntimeError(enabled()[1])
    _, model, effort = sig
    args = ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--permission-mode", "dontAsk", "--tools", "", "--strict-mcp-config", "--mcp-config", str(mcp_file),
            "--allowedTools", *BRIDGE_TOOLS, "--setting-sources", "", "--disable-slash-commands",
            "--max-budget-usd", f"{max(0.01, budget):g}", "--append-system-prompt", _system_prompt()]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    if session_id:
        args += ["--resume", str(session_id)]
    return [*base, *args]


def _mcp_file(folder: Path, token: str) -> Path:
    """the process's MCP configuration: only the bridge to this Studio process (its token is the turn's key)"""
    conf = {SERVER: {"command": sys.executable, "args": [str(Path(__file__).with_name("chat_mcp.py"))],
                     "env": {"SINGLESTORE_MCP_CHAT_BRIDGE": f"http://127.0.0.1:{_bridge_port()}/chat-bridge/{token}",
                             "PYTHONIOENCODING": "utf-8"}}}
    f = folder / "mcp.json"
    f.write_text(json.dumps({"mcpServers": conf}), encoding="utf-8")
    return f


def _alive(lp: dict[str, Any] | None) -> bool:
    return bool(lp) and lp["proc"].poll() is None


def _proc_of(chat_id: str) -> dict[str, Any] | None:
    with _lock:
        return next((lp for lp in _procs.values() if lp.get("cid") == chat_id and _alive(lp)), None)


def _end_proc(lp: dict[str, Any], kill: bool = False) -> None:
    """end a process: its stdin closed (the CLI then exits by itself), or its tree killed"""
    proc = lp["proc"]
    if proc.poll() is not None:
        return
    if kill:
        _kill(proc.pid)
        return
    lp["closing"] = time.time()
    try:
        proc.stdin.close()
    except OSError:
        _kill(proc.pid)


def _trim() -> None:
    """room for one more process: the idle one used longest ago ends"""
    most = int(limits()["processes"])
    with _lock:
        live = [lp for lp in _procs.values() if _alive(lp) and not lp.get("closing")]
        idle = sorted((lp for lp in live if not lp.get("busy")), key=lambda lp: (lp.get("cid") is not None, lp["used"]))
        for lp in idle[: max(0, len(live) - most + 1)]:
            _end_proc(lp)


def _start_proc(sig: tuple[str, str, str], session_id: str | None = None, spent: float = 0.0) -> dict[str, Any]:
    """start a Claude Code process that waits for messages; its budget is what the conversation has left"""
    ca.endpoint_ready(sig[0], sig[1])
    env = ca.process_env(sig[0], sig[1])               # the account: refused when this PC has no such account
    _trim()
    token = secrets.token_urlsafe(24)
    pid = uuid.uuid4().hex[:10]
    folder = data_dir("chats", "_proc", pid)
    work = data_dir("chats", "_work")                  # a neutral folder: no project's CLAUDE.md
    cmd = _cmd(sig, session_id, _mcp_file(folder, token), float(limits()["total_usd"]) - float(spent or 0))
    err = open(folder / "stderr.txt", "w", encoding="utf-8", errors="replace")  # noqa: SIM115 - closed in _exited
    try:
        proc = subprocess.Popen(cmd, cwd=str(work), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                text=True, encoding="utf-8", errors="replace", env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        err.close()
        shutil.rmtree(folder, ignore_errors=True)
        raise
    lp = {"id": pid, "proc": proc, "token": token, "sig": sig, "resumed": bool(session_id), "cid": None, "conv": None,
          "busy": False, "used": time.time(), "started": time.time(), "folder": folder, "err": err}
    with _lock:
        _procs[pid] = lp
        _bridge[token] = lp
    threading.Thread(target=_reader, args=(lp,), name=f"chat-proc-{pid}", daemon=True).start()
    threading.Thread(target=_watch, args=(lp,), name=f"chat-watch-{pid}", daemon=True).start()
    return lp


def _attach(lp: dict[str, Any], conv: dict[str, Any]) -> None:
    with _lock:
        lp.update(cid=conv["id"], conv=conv, used=time.time())
        conv["_proc_cost"] = 0.0


def _send(lp: dict[str, Any], prompt: str) -> None:
    lp["proc"].stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
    lp["proc"].stdin.flush()


def _prompt(conv: dict[str, Any], lp: dict[str, Any], text: str, ctx: dict[str, str]) -> str:
    first = not lp.get("sent")
    lp["sent"] = int(lp.get("sent") or 0) + 1
    return "\n\n".join(x for x in (context_block(conv, ctx), _transcript(conv) if first and not lp.get("resumed") else "", text) if x)


def _end_turn(lp: dict[str, Any] | None, conv: dict[str, Any], end: dict[str, Any]) -> None:
    with _lock:
        _turns.discard(str(conv.get("id")))
        conv.update(end)
        if lp is not None:
            lp.update(busy=False, used=time.time())
        if conv.get("error"):
            _entry(conv, "info" if conv.get("status") == "stopped" else "err", conv["error"])
        lim = limits()
        if float(conv.get("turn_cost") or 0) > float(lim["budget_usd"]):
            _entry(conv, "info", f"This message cost ${float(conv['turn_cost']):.2f}, above ${lim['budget_usd']:g} per message "
                                 "(Settings > Assistant) - a long answer; split the next question, or start a new conversation.")
        conv["seconds"] = round(float(conv.get("seconds") or 0) + time.time() - float(conv.get("turn_started") or time.time()), 1)
        conv.pop("pid", None)
        for k in ("_limit", "_claude_error", "_subtype"):
            conv.pop(k, None)
        conv["rev"] = int(conv.get("rev") or 0) + 1
        try:
            _save(conv)
        except OSError:
            pass


def _reader(lp: dict[str, Any]) -> None:
    """follow the process's stream: every line of a turn into its conversation; a ``result`` line ends the turn"""
    proc, last = lp["proc"], 0.0
    try:
        for line in proc.stdout:
            conv = lp.get("conv")
            if conv is None or not lp.get("busy"):
                continue
            try:
                with open(Path(conv["_dir"]) / "stream.jsonl", "a", encoding="utf-8") as raw:
                    raw.write(_mask(line))
            except OSError:
                pass
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            take_event(conv, ev)
            if ev.get("type") == "result":
                lp["cost"] = float(conv.get("_proc_cost") or 0)
                if ev.get("is_error"):
                    lp["erred"] = time.time()          # the process usually ends with it; why is on its stderr
                else:
                    _end_turn(lp, conv, {"status": "idle", "error": None})
            elif time.time() - last > 0.5:
                try:
                    _save(conv)
                except OSError:
                    pass
                last = time.time()
        rc = proc.wait()
    except Exception as exc:  # noqa: BLE001 - the process is ended, the turn says why
        rc = -1
        lp["crash"] = _short(f"{type(exc).__name__}: {exc}", 400)
        _end_proc(lp, kill=True)
    try:
        _exited(lp, rc)
    except Exception:
        conv = lp.get("conv")
        if conv is not None:
            _turns.discard(str(conv.get("id")))
        raise


def _failed(conv: dict[str, Any], lp: dict[str, Any], rc: int | None, err: str) -> dict[str, Any]:
    lim = limits()
    if conv.get("_subtype") == "error_max_budget_usd":
        return {"status": "stopped", "error": f"This conversation has reached its budget of ${lim['total_usd']:g} "
                                              "(Settings > Assistant) - start a new one."}
    what = " ".join(str(x) for x in (conv.get("_claude_error"), lp.get("crash"), err) if x)
    if ca.LOGIN.search(what):
        return {"status": "failed", "error": "Claude Code is not logged in - run `claude` in a terminal and /login "
                                             "(or check the account in Settings > Assistant)."}
    return {"status": "failed", "error": "Claude Code ended with an error" + (f" (exit {rc})" if rc is not None else "")
                                         + f": {_short(_mask(what) or 'no output', 500)}"}


def _exited(lp: dict[str, Any], rc: int) -> None:
    """the process is gone: forgotten, and a turn it was answering is ended - or started again in a new session when
    the CLI no longer had the one to resume"""
    with _lock:
        _procs.pop(lp["id"], None)
        _bridge.pop(lp["token"], None)
    try:
        lp["err"].close()
    except OSError:
        pass
    try:
        err = fileio.read_text(lp["folder"] / "stderr.txt")[-2000:]
    except (OSError, ValueError):
        err = ""
    shutil.rmtree(lp["folder"], ignore_errors=True)
    conv = lp.get("conv")
    if conv is None:
        return
    lost = bool(_NO_SESSION.search(err)) and lp.get("resumed")
    if lost:
        conv["session_id"] = None
    if not lp.get("busy"):
        return
    if lost and not conv.get("stop_requested") and not lp.get("again"):
        _entry(conv, "info", "Claude Code no longer has this conversation's session - a new one starts with the conversation's text.")
        try:
            with _lock:
                new = _start_proc(lp["sig"], None, float(conv.get("cost_usd") or 0))
                new["again"] = True
                _attach(new, conv)
                new["busy"] = True
            _send(new, _prompt(conv, new, str(conv.get("turn_text") or ""), dict(conv.get("context") or {})))
            return
        except Exception as exc:  # noqa: BLE001 - said in the conversation
            err = f"{type(exc).__name__}: {exc}"
    if conv.get("stop_requested"):
        end = {"status": "stopped", "error": "Stopped."}
    elif conv.get("_limit"):
        end = {"status": "stopped", "error": f"Stopped at the {conv['_limit']} - send a message to continue."}
    else:
        end = _failed(conv, lp, rc, err)
    _end_turn(None, conv, end)
    if end["status"] == "stopped" and warm_enabled():
        try:
            _warm_conv(conv)
        except Exception:  # noqa: BLE001 - the next message starts one
            pass


def _watch(lp: dict[str, Any]) -> None:
    """the limits of a message (time, steps), and the end of an idle process"""
    proc = lp["proc"]
    while proc.poll() is None:
        lim = limits()
        conv = lp.get("conv")
        if lp.get("closing"):
            if time.time() - lp["closing"] > 8:
                _kill(proc.pid)
        elif lp.get("busy") and conv is not None and lp.get("erred"):
            if time.time() - lp["erred"] > 12:
                lp.pop("erred", None)
                _end_turn(lp, conv, _failed(conv, lp, None, ""))
        elif lp.get("busy") and conv is not None:
            if time.time() - float(conv.get("turn_started") or time.time()) > float(lim["minutes"]) * 60:
                conv["_limit"] = f"time limit of {lim['minutes']:g} min per message (Settings > Assistant)"
            elif int(conv.get("turn_steps") or 0) > int(lim["steps"]):
                conv["_limit"] = f"limit of {lim['steps']} steps per message (Settings > Assistant)"
            if conv.get("_limit"):
                _expire(conv, "the answer was stopped at a limit")
                _kill(proc.pid)
                return
        elif time.time() - lp["used"] > float(lim["idle_minutes"]) * 60:
            _end_proc(lp)
        time.sleep(0.5)


def _warm_conv(conv: dict[str, Any]) -> dict[str, Any] | None:
    sig = _proc_sig(conv.get("account") or "default", _conv_model(conv))
    with _lock:
        lp = _proc_of(conv["id"])
        if lp is not None and (lp.get("busy") or (lp["sig"] == sig and not lp.get("closing"))):
            return lp
        if lp is not None:
            _end_proc(lp)
        new = _start_proc(sig, conv.get("session_id"), float(conv.get("cost_usd") or 0))
        _attach(new, conv)
        return new


def _warm_spare(sig: tuple[str, str, str]) -> dict[str, Any]:
    with _lock:
        spares = [lp for lp in _procs.values() if lp.get("cid") is None and _alive(lp) and not lp.get("closing")]
        keep = next((lp for lp in spares if lp["sig"] == sig), None)
        for lp in spares:
            if lp is not keep:
                _end_proc(lp)
        if keep is not None:
            keep["used"] = time.time()
        return keep or _start_proc(sig)


def shutdown() -> None:
    """end every process of the chat (Studio stops; the tests, between two)"""
    with _lock:
        live = list(_procs.values())
    for lp in live:
        _end_proc(lp, kill=True)
    for lp in live:
        try:
            lp["proc"].wait(10)
        except (OSError, subprocess.SubprocessError):
            pass


atexit.register(shutdown)


def _turn(conv: dict[str, Any], text: str, ctx: dict[str, str]) -> None:
    """the user's message into the conversation and to its process"""
    cid = conv["id"]
    with _lock:
        mine = _proc_of(cid)
        if conv.get("status") in ACTIVE or (mine is not None and mine.get("busy")):
            raise RuntimeError("Claude is still answering - wait for it, or stop it.")
        _expire(conv, "not confirmed before the next message")
        sig = _proc_sig(conv.get("account") or "default", _conv_model(conv))
        lp = mine if mine is not None and mine["sig"] == sig and not mine.get("closing") else None
        if lp is not None:
            lp["conv"] = conv
            conv["_proc_cost"] = float(lp.get("cost") or 0)
        if mine is not None and lp is None:
            _end_proc(mine)                     # another model or account: another process
        if lp is None and not conv.get("session_id"):
            lp = next((x for x in _procs.values() if x.get("cid") is None and _alive(x) and not x.get("closing")
                       and x["sig"] == sig), None)
            if lp is not None:
                _attach(lp, conv)
        if lp is None:
            lp = _start_proc(sig, conv.get("session_id"), float(conv.get("cost_usd") or 0))
            _attach(lp, conv)
        conv["turn_cold"] = time.time() - float(lp.get("started") or 0) < 25
        conv["messages"] = int(conv.get("messages") or 0) + 1
        conv.update(status="running", error=None, stop_requested=False, server_pid=os.getpid(), context=ctx,
                    turn_started=time.time(), turn_steps=0, turn_text=text, turn_cost=0.0, model_choice=sig[1],
                    pid=lp["proc"].pid, connection=ctx.get("connection") or conv.get("connection") or "")
        _entry(conv, "user", text, ctx={k: v for k, v in ctx.items() if k != "view_context"})
        lp["busy"] = True
        _turns.add(cid)
        try:
            _save(conv)
            try:
                _send(lp, _prompt(conv, lp, text, ctx))
            except OSError:                     # it ended between two messages: one more, started now
                lp["busy"] = False
                lp = _start_proc(sig, conv.get("session_id"), float(conv.get("cost_usd") or 0))
                _attach(lp, conv)
                lp["busy"] = True
                conv["pid"], conv["turn_cold"] = lp["proc"].pid, True
                _send(lp, _prompt(conv, lp, text, ctx))
        except Exception:
            lp["busy"] = False
            _turns.discard(cid)
            conv.update(status="failed", error="The message could not be started - send it again.")
            conv.pop("pid", None)
            raise


# ---- the API the Chat view calls (apps/chat.py wraps these as tools) ---------------------------------------------
def info() -> dict[str, Any]:
    """what the view needs before a conversation: on or off (and why), limits, the accounts, the policy summary"""
    ok, why = enabled()
    acc = ca.accounts_info()
    out = {"enabled": ok, "reason": why, "server_off": not server_mode.assistant_enabled(), "limits": limits(), **acc,
           "chosen_kind": ca.account_kind(acc["chosen"]), "models": ca.models_of(acc["chosen"]),
           "model_default": ca.model_for(acc["chosen"]) if acc["chosen_available"] else ""}
    try:
        rows = policy_table()
        out["policy_counts"] = {p: sum(1 for r in rows.values() if r["policy"] == p) for p in POLICIES}
    except (OSError, ValueError):
        out["policy_counts"] = {}
    return out


# ---- Ask Claude from a view, when there is no host chat (the Workspace / browser view) -----------------------------
# A view's Ask Claude (S2.sendPrompt) hands its question here when Claude's own chat can't take it: the question is kept
# a few minutes under an id, and the Chat view (opened in the Workspace, or in the browser) takes it and sends it as the
# user's message - so the URL of a browser view carries the id only, never the question.
HANDOFF_MAX = 200_000
_HANDOFF_TTL = 600
_handoffs: dict[str, tuple[float, str]] = {}


def handoff_check() -> None:
    """RuntimeError with the reason (and where to fix it) when a question can't be answered in the Chat now: no
    Claude Code, assistants off, the account not set up, or the model server not answering / without its model."""
    ok, why = enabled()
    if not ok:
        raise RuntimeError(why)
    account = ca.chosen_account()
    ok, why = ca.available(account)
    if not ok:
        raise RuntimeError(f"Settings > Assistant > Claude account: {why}")
    ca.endpoint_ready(account, ca.model_for(account))


def handoff_put(text: str) -> dict[str, Any]:
    handoff_check()
    text = (text or "").strip()
    if not text:
        raise ValueError("Nothing to ask.")
    if len(text) > HANDOFF_MAX:
        text = text[:HANDOFF_MAX] + "\n… (cut)"
    hid = uuid.uuid4().hex
    now = time.time()
    with _lock:
        for k in [k for k, (t, _) in _handoffs.items() if now - t > _HANDOFF_TTL]:
            _handoffs.pop(k, None)
        while len(_handoffs) >= 20:
            _handoffs.pop(next(iter(_handoffs)))
        _handoffs[hid] = (now, text)
    return {"id": hid, "account": account_label_now(), "message": "Asking in the Chat"}


def account_label_now() -> str:
    return ca.account_label(ca.chosen_account())


def handoff_take(hid: str) -> str:
    """The question kept under ``hid`` (once); '' when it is gone (taken, or older than 10 minutes)."""
    with _lock:
        got = _handoffs.pop(str(hid or ""), None)
    return got[1] if got and time.time() - got[0] <= _HANDOFF_TTL else ""


def _pick(model: str | None, account: str) -> str:
    v = str(model or "").strip()
    if v.lower() in ("", "default"):
        return ""
    have = ca.models_of(account)
    hit = next((m for m in have if m.lower() == v.lower()), "")
    if not hit:
        raise ValueError(f"model is default, {', '.join(have)}")
    return hit


def start(text: str, context: dict[str, Any] | None = None, model: str = "") -> dict[str, Any]:
    """a new conversation with its first message, on the account chosen in Settings"""
    _check_enabled()
    text = (text or "").strip()
    if not text:
        raise ValueError("Write a message first.")
    account = ca.chosen_account()
    ok, why = ca.available(account)
    if not ok:
        raise RuntimeError(f"Settings > Assistant > Claude account: {why}")
    ctx = _ctx(context)
    cid = f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    d = _path(cid)
    conv: dict[str, Any] = {"id": cid, "title": _short(text, 70), "account": account, "account_label": ca.account_label(account),
                            "status": "idle", "created": _now(), "cost_usd": 0.0, "steps": 0, "seconds": 0.0, "messages": 0,
                            "rev": 0, "entries": [], "actions": [], "_dir": str(d)}
    pick = _pick(model, account)
    if pick:
        conv["model_pick"] = pick
    d.mkdir(parents=True, exist_ok=True)
    with _lock:
        _convs[cid] = conv
    _turn(conv, text, ctx)
    return {**_public(conv), "message": f"Asked on {ca.account_label(account)}"}


def send(chat_id: str, text: str, context: dict[str, Any] | None = None) -> dict[str, Any]:
    _check_enabled()
    conv = _get(chat_id)
    text = (text or "").strip()
    if not text:
        raise ValueError("Write a message first.")
    if conv.get("status") in ACTIVE:
        raise RuntimeError("Claude is still answering - wait for it, or stop it.")
    lim = limits()
    for have, most, what in ((float(conv.get("cost_usd") or 0), float(lim["total_usd"]), f"the budget of ${lim['total_usd']:g}"),
                             (float(conv.get("seconds") or 0) / 60, float(lim["total_minutes"]), f"{lim['total_minutes']:g} minutes"),
                             (int(conv.get("steps") or 0), int(lim["total_steps"]), f"{lim['total_steps']} steps")):
        if have >= most:
            raise RuntimeError(f"This conversation has reached {what} per conversation - start a new one.")
    ok, why = ca.available(conv.get("account") or "default")
    if not ok:
        raise RuntimeError(f"This conversation runs on {ca.account_label(conv.get('account'))}, and a conversation never "
                           f"changes account: {why}")
    _turn(conv, text, _ctx(context))
    return {**_public(conv, len(conv["entries"]) - 1), "message": "Sent"}


def status(chat_id: str, wait_ms: int = 0, log_from: int = 0) -> dict[str, Any]:
    conv = _get(chat_id)
    deadline = time.time() + min(max(int(wait_ms or 0), 0), 20000) / 1000
    stamp = (conv.get("status"), len(conv.get("entries") or []), conv.get("rev"))
    while conv.get("status") in ACTIVE and time.time() < deadline:
        time.sleep(0.25)
        conv = _get(chat_id)
        if (conv.get("status"), len(conv.get("entries") or []), conv.get("rev")) != stamp:
            break
    return {**_public(conv, log_from), "message": f"{conv['id']}: {conv.get('status')}"}


def load(chat_id: str) -> dict[str, Any]:
    conv = _get(chat_id)
    with _lock:
        _conv_model(conv)
    return {**_public(conv), "message": conv.get("title") or conv["id"]}


def listing(limit: int = 100) -> dict[str, Any]:
    rows = [_summary(c) for c in _all()][: max(1, min(int(limit or 100), 500))]
    return {"chats": rows, "message": f"{len(rows)} conversation(s)"}


def stop(chat_id: str) -> dict[str, Any]:
    conv = _get(chat_id)
    if conv.get("status") not in ACTIVE:
        return {**_public(conv, len(conv.get("entries") or [])), "stopped": False, "message": "Claude is not answering."}
    with _lock:
        conv["stop_requested"] = True
        _expire(conv, "the answer was stopped")
        lp = _proc_of(chat_id)
    if lp is not None:
        _end_proc(lp, kill=True)
    elif conv.get("pid"):
        _kill(int(conv["pid"]))
    return {**_public(conv, len(conv.get("entries") or [])), "stopped": True, "message": "Stopping…"}


def confirm(chat_id: str, action_id: str, ok: bool = True) -> dict[str, Any]:
    """the user's answer to a card: ``ok`` runs it (in the turn that asked when it still waits, else now)"""
    conv = _get(chat_id)
    with _lock:
        a = next((x for x in conv.get("actions") or [] if x.get("id") == action_id), None)
        if a is None:
            raise LookupError("No such action in this conversation.")
        if a.get("status") != "pending":
            raise ValueError(f"This action is {a.get('status')} already.")
        ev = _waiters.get((chat_id, action_id))
        if not ok:
            a.update(status="cancelled", message="Declined.", by="user", done=_now())
        else:
            a["status"] = "confirmed"
        if ev is None:
            a["tell"] = True                 # the turn waits no more: Claude hears it with the next message
        conv["rev"] = int(conv.get("rev") or 0) + 1
        _save(conv)
    if ev is not None:
        ev.set()
    elif ok:
        _execute(conv, a, "user")
    return {**_public(conv, len(conv.get("entries") or [])), "action": _action_public(a),
            "message": a.get("message") or ("Confirmed" if ok else "Declined")}


def set_model(chat_id: str, model: str = "") -> dict[str, Any]:
    conv = _get(chat_id)
    pick = _pick(model, conv.get("account") or "default")
    if conv.get("status") in ACTIVE:
        raise RuntimeError("Claude is answering - change the model after the answer.")
    with _lock:
        conv["model_pick"] = pick
        now = _conv_model(conv)
        conv["rev"] = int(conv.get("rev") or 0) + 1
        _save(conv)
    try:
        if warm_enabled() and enabled()[0]:
            _warm_conv(conv)
    except (RuntimeError, LookupError, ValueError, OSError):
        pass
    return {**_summary(conv), "message": f"The next message runs on {now or 'Claude Code’s default model'}"}


def warm(chat_id: str | None = None, model: str = "") -> dict[str, Any]:
    """start Claude Code ahead of the next message (nothing is sent to Claude)"""
    if not warm_enabled() or not enabled()[0]:
        return {"warm": False, "message": "Not started ahead"}
    try:
        if chat_id:
            conv = _get(chat_id)
            if conv.get("status") in ACTIVE:
                return {"warm": True, "message": "Claude is answering"}
            if not ca.available(conv.get("account") or "default")[0]:
                return {"warm": False, "message": "Its account is not on this PC"}
            _warm_conv(conv)
        else:
            account = ca.chosen_account()
            if not ca.available(account)[0]:
                return {"warm": False, "message": "The account is not on this PC"}
            _warm_spare(_proc_sig(account, _pick(model, account) or ca.model_for(account)))
    except (RuntimeError, LookupError, ValueError, OSError) as exc:
        return {"warm": False, "message": _short(exc, 300)}
    return {"warm": True, "message": "Claude Code is starting"}


def rename(chat_id: str, title: str) -> dict[str, Any]:
    conv = _get(chat_id)
    title = _short(title or "", 100)
    if not title:
        raise ValueError("A title, please.")
    with _lock:
        conv["title"] = title
        _save(conv)
    return {**_summary(conv), "message": "Renamed"}


def delete(chat_id: str) -> dict[str, Any]:
    conv = _get(chat_id)
    if conv.get("status") in ACTIVE:
        raise RuntimeError("Claude is still answering - stop it first.")
    with _lock:
        lp = _proc_of(chat_id)
        if lp is not None:
            lp["conv"] = None
            _end_proc(lp)
        _convs.pop(chat_id, None)
    shutil.rmtree(_path(chat_id), ignore_errors=True)
    return {"deleted": True, "id": chat_id, "message": "Deleted"}
