"""A stand-in for the Claude Code CLI of the Chat (singlestore_mcp/chat.py): ``claude -p --input-format stream-json``
is started once, reads one JSON line per user message on stdin and prints that turn's stream-json events. Ported from
the migration app's tests/fake_claude.py (its chat modes). Never calls Claude.

The mode is read per message from FAKE_CLAUDE_CTL (a JSON file {"mode", "call"}), else FAKE_CLAUDE_MODE:
``chat`` (answers in Markdown with what the user said), ``chat_slow`` (steps until it is stopped), ``chat_nosession``
(a resumed session is gone: exit 1 at the start), ``chat_tool`` (calls the Studio tool of the control file's ``call``
- {"name", "arguments"} - through the process's MCP server, as the CLI would: initialize, tools/list, tools/call).
FAKE_CLAUDE_STARTED: one line per process started; FAKE_CLAUDE_ARGS / FAKE_CLAUDE_PROMPT: the arguments and the last
prompt; FAKE_CLAUDE_ENVFILE: the ANTHROPIC_* / CLAUDE_CODE_* environment it got.
"""

import json
import os
import subprocess
import sys
import time


def out(ev):
    print(json.dumps(ev), flush=True)


def mcp_call(argv, call):
    with open(argv[argv.index("--mcp-config") + 1], encoding="utf-8") as f:
        spec = next(iter(json.load(f)["mcpServers"].values()))
    p = subprocess.Popen([spec["command"], *spec["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         encoding="utf-8", env={**os.environ, **spec.get("env", {})})

    def ask(i, method, params):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())["result"]

    ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake", "version": "0"}})
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    names = [t["name"] for t in ask(2, "tools/list", {})["tools"]]
    res = ask(3, "tools/call", {"name": "call", "arguments": call})
    p.stdin.close()
    p.wait(timeout=20)
    return names, res


def control():
    ctl = {}
    if os.environ.get("FAKE_CLAUDE_CTL"):
        try:
            with open(os.environ["FAKE_CLAUDE_CTL"], encoding="utf-8") as f:
                ctl = json.load(f)
        except (OSError, ValueError):
            ctl = {}
    return (ctl.get("mode") or os.environ.get("FAKE_CLAUDE_MODE", "chat"),
            ctl.get("call") or json.loads(os.environ.get("FAKE_CLAUDE_CALL") or "null"))


def chat(argv):
    resumed = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    mode, _ = control()
    if mode == "chat_nosession" and resumed:
        print(f"No conversation found with session ID: {resumed}", file=sys.stderr)
        out({"type": "result", "subtype": "error_during_execution", "is_error": True, "num_turns": 0, "total_cost_usd": 0, "result": None})
        return 1
    if os.environ.get("FAKE_CLAUDE_STARTED"):
        with open(os.environ["FAKE_CLAUDE_STARTED"], "a", encoding="utf-8") as f:
            f.write(json.dumps(argv) + "\n")
    cost = 0.0
    for line in sys.stdin:
        if not line.strip():
            continue
        prompt = json.loads(line)["message"]["content"]
        mode, call = control()
        if os.environ.get("FAKE_CLAUDE_PROMPT"):
            with open(os.environ["FAKE_CLAUDE_PROMPT"], "w", encoding="utf-8") as f:
                f.write(prompt)
        if os.environ.get("FAKE_CLAUDE_ARGS"):
            with open(os.environ["FAKE_CLAUDE_ARGS"], "w", encoding="utf-8") as f:
                json.dump(argv, f)
        out({"type": "system", "subtype": "init", "model": "fake-" + (argv[argv.index("--model") + 1] if "--model" in argv else "model"),
             "session_id": resumed or "s-chat-1", "cwd": os.getcwd(),
             "mcp_servers": [{"name": "studio", "status": "connected"}] if "--mcp-config" in argv else []})
        said = prompt.split("</studio-context>")[-1].strip()
        if mode == "chat_slow":
            for _ in range(600):
                out({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "mcp__studio__tools", "input": {"filter": "x"}}]}})
                time.sleep(0.2)
            return 0
        answer = f"**You said:** {said}\n\n| table | rows |\n|---|---|\n| orders | 17 |\n\nSee [the schema](app:schema)."
        if mode == "chat_tool":
            out({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "mcp__studio__call", "input": call}]}})
            names, res = mcp_call(argv, call)
            text = " ".join(c.get("text", "") for c in res.get("content", []))
            out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": bool(res.get("isError")),
                                                          "content": [{"type": "text", "text": text}]}]}})
            answer = f"Studio answered ({'refused' if res.get('isError') else 'ok'}; tools: {', '.join(names)}): {text[:300]}"
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
        cost += 0.01
        out({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "total_cost_usd": round(cost, 4), "result": answer})
    return 0


def main():
    if os.environ.get("FAKE_CLAUDE_ENVFILE"):
        with open(os.environ["FAKE_CLAUDE_ENVFILE"], "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in os.environ.items() if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))
                       or k in ("SINGLESTORE_PASSWORD", "MY_API_TOKEN")}, f)
    if "--input-format" in sys.argv:
        return chat(sys.argv[1:])
    print("fake_claude: only the chat's stream-json mode", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
