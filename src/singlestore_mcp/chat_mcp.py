"""The Chat's bridge to Studio's tools: a small MCP server over stdio that the Claude Code CLI of a conversation
starts (``--mcp-config``, see chat.py). It holds no tool logic and imports nothing of Studio: each call is one POST to
the Studio process (``SINGLESTORE_MCP_CHAT_BRIDGE`` = ``http://127.0.0.1:<port>/chat-bridge/<turn token>``), where the
tool runs - in Studio's own process, behind the chat's policy (chat_tools.csv), the same function a view calls.

Three tools, not one per Studio tool (Studio has ~250; their schemas would fill every conversation's context):
``tools`` (the catalog: name, arguments, policy, what it does), ``help`` (one tool's whole description) and ``call``
(run one by name with a JSON object of arguments).

JSON-RPC 2.0 by hand (initialize, tools/list, tools/call, ping), standard library only, so it starts in a moment.
Ported from the migration app (sas-to-singlestore-ddl, app/chat_mcp.py).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

SERVER = {"name": "studio", "version": "1"}
TIMEOUT = float(os.environ.get("SINGLESTORE_MCP_CHAT_BRIDGE_TIMEOUT") or 3900)  # a confirmation waited for, then the tool
TOOLS = [
    {"name": "tools",
     "description": "SAS SpeedyStore Studio's tools (what its views call): name, arguments, policy (read / do / "
                    "confirm) and what each does. `filter`: only the tools whose name or description holds this text "
                    "(e.g. 'pipeline', 'schema_explorer', 'security').",
     "inputSchema": {"type": "object", "properties": {"filter": {"type": "string"}}}},
    {"name": "help",
     "description": "One Studio tool's whole description: its arguments with defaults and its policy.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "call",
     "description": "Run one of Studio's tools by name, as its views do. `arguments`: a JSON object. A tool of policy "
                    "'confirm' is shown to the user as a card and runs only when they confirm; a refusal says why - "
                    "do not work around it.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}},
                     "required": ["name"]}},
]


def post(body: dict) -> dict:
    """one call to Studio: {"text", "isError"}"""
    url = os.environ.get("SINGLESTORE_MCP_CHAT_BRIDGE") or ""
    if not url:
        return {"text": "Studio's tools are not available in this turn (no Studio process).", "isError": True}
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1: never through a proxy
    try:
        with opener.open(req, timeout=TIMEOUT) as res:
            got = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"text": f"Studio refused the call (HTTP {exc.code}): this chat turn has ended, or Studio was "
                        "restarted.", "isError": True}
    except (OSError, ValueError) as exc:
        return {"text": f"Studio did not answer ({type(exc).__name__}): is it still running?", "isError": True}
    return got if isinstance(got, dict) else {"text": str(got), "isError": False}


def handle(msg: dict) -> dict | None:
    """the answer to one JSON-RPC message, or None for a notification"""
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion") or "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": SERVER}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in ("tools", "help", "call"):
            got = {"text": f"No such tool: {name}", "isError": True}
        else:
            got = post({"op": name, "name": args.get("name"), "arguments": args.get("arguments"),
                        "filter": args.get("filter")})
        result = {"content": [{"type": "text", "text": str(got.get("text") or "")}], "isError": bool(got.get("isError"))}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> int:
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        for one in msg if isinstance(msg, list) else [msg]:
            out = handle(one) if isinstance(one, dict) else None
            if out is not None:
                sys.stdout.write(json.dumps(out) + "\n")
                sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
