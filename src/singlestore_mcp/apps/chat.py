"""Chat view: a conversation with Claude inside Studio (the engine is ``singlestore_mcp/chat.py``).

The conversations on the left, the open one on the right: the user's messages with the Workspace context they were
sent with, Claude's answer streamed as Markdown, its tool calls as one-line steps, Studio's actions as cards (a
"confirm" action waits for the user here), Stop, cost and steps. Account and model come from Settings > Assistant
(the same setup as Ask Claude); a conversation shows the account it runs on and the model Claude Code reported.

These tools are the user's own controls: chat_tools.csv classes every one of them "never" for the chat itself.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ToolAnnotations

from .. import chat as engine
from ._core import APP_ONLY, CONTROLS_JOB, STARTS_JOB, apps, register_app, tool_result, with_browser_link

URI = "ui://singlestore/chat.html"
READ_ONLY = ToolAnnotations(readOnlyHint=True)
CHANGES = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
# Confirming a card runs a Studio action: never sent again by itself after a dropped connection.
RUNS = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)
DELETES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True)
# Keeps a question in memory for the Chat view (nothing runs; each call keeps one more)
HANDS_OFF = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False)

register_app(URI, "chat.html", name="Chat",
             description="A conversation with Claude inside Studio: it knows what is open in the Workspace and runs "
                         "Studio's own actions, asking you first for anything that changes the cluster")

_F = TypeVar("_F", bound=Callable[..., Any])


def _plain(fn: _F) -> _F:
    """the engine's refusals (RuntimeError: no account, still answering, a limit) as their own words in the view"""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except RuntimeError as exc:
            raise ToolError(str(exc)) from exc
    return wrapper  # type: ignore[return-value]


def _result(d: dict[str, Any]) -> CallToolResult:
    return tool_result(str(d.get("message") or ""), d)


@apps.tool(resource_uri=URI, title="Chat", annotations=READ_ONLY)
def studio_chat(handoff: str = "") -> CallToolResult:
    """Open the Chat view: a conversation with Claude inside SAS SpeedyStore Studio (Claude Code headless, on the
    account and model chosen in Settings > Assistant). It knows what is open in the Workspace and runs Studio's own
    tools; anything that changes the cluster is a card the user confirms there.

    The result includes ``browser_url``, which opens this view full-window in the user's browser: post it
    as a clickable link right under the app.

    Args:
        handoff: Leave empty. (A view's Ask Claude opens the Chat with the id of its question, which the Chat then
            sends as the user's first message of a new conversation.)
    """
    d = engine.info()
    d["chats"] = engine.listing(50)["chats"] if d["enabled"] or engine.chats_dir().is_dir() else []
    if handoff:
        d["prompt"] = engine.handoff_take(handoff)
        d["handoff_gone"] = not d["prompt"]
    summary = (f"Chat: {len(d['chats'])} conversation(s); account {d['chosen_label']}" if d["enabled"]
               else f"Chat is off: {d['reason']}")
    return tool_result(with_browser_link(summary, d, "studio_chat", {}), d)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=HANDS_OFF)
@_plain
def chat_handoff(text: str) -> CallToolResult:
    """Ask Claude from a view without a host chat: checks that the Chat can answer now (Claude Code, the account, the
    model server) - refused with the reason otherwise - and keeps the question for the Chat view, which sends it."""
    return _result(engine.handoff_put(text))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def chat_handoff_take(handoff: str) -> CallToolResult:
    """The question a view handed to the Chat (once); empty when it is gone."""
    text = engine.handoff_take(handoff)
    return tool_result("taken" if text else "gone", {"prompt": text})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def chat_info() -> CallToolResult:
    """Whether the chat can run here (and why not), its limits, the Claude accounts of this PC (names only) and the
    account and model a new conversation gets."""
    d = engine.info()
    return tool_result("on" if d["enabled"] else d["reason"], d)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def chat_list(limit: int = 100) -> CallToolResult:
    """The conversations, newest first: title, account, state, cost."""
    return _result(engine.listing(limit))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def chat_load(chat_id: str) -> CallToolResult:
    """A whole conversation, as it is kept on disk."""
    return _result(engine.load(chat_id))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
@_plain
def chat_status(chat_id: str, wait_ms: int = 0, log_from: int = 0) -> CallToolResult:
    """A conversation's state and its lines from ``log_from`` on; waits up to ``wait_ms`` (20 s) for a change while
    Claude answers."""
    return _result(engine.status(chat_id, wait_ms, log_from))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=STARTS_JOB)
@_plain
def chat_start(text: str, context: dict[str, Any] | None = None, model: str = "") -> CallToolResult:
    """Start a conversation with its first message. ``context``: what is open in the Workspace (view, connection,
    database, table, view_context). ``model``: this conversation's own pick (default: the Settings model)."""
    return _result(engine.start(text, context, model))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=STARTS_JOB)
@_plain
def chat_send(chat_id: str, text: str, context: dict[str, Any] | None = None) -> CallToolResult:
    """The next message of a conversation (the same Claude Code session continues). Refused while Claude answers or
    at a limit of the conversation."""
    return _result(engine.send(chat_id, text, context))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=CONTROLS_JOB)
def chat_stop(chat_id: str) -> CallToolResult:
    """Stop the running answer of a conversation (the conversation stays and can go on)."""
    return _result(engine.stop(chat_id))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=RUNS)
def chat_confirm(chat_id: str, action_id: str, ok: bool = True) -> CallToolResult:
    """The user's answer to an action card: ``ok`` runs it, anything else declines it. Only from the chat's card."""
    return _result(engine.confirm(chat_id, action_id, ok))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=CHANGES)
@_plain
def chat_model(chat_id: str, model: str = "") -> CallToolResult:
    """The model of a conversation's next messages: one of its account's models, or default (the Settings model)."""
    return _result(engine.set_model(chat_id, model))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=CONTROLS_JOB)
def chat_warm(chat_id: str | None = None, model: str = "") -> CallToolResult:
    """Start Claude Code ahead of the next message (nothing is sent to Claude)."""
    return _result(engine.warm(chat_id, model))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=CHANGES)
def chat_rename(chat_id: str, title: str) -> CallToolResult:
    """Give a conversation another title."""
    return _result(engine.rename(chat_id, title))


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=DELETES)
@_plain
def chat_delete(chat_id: str) -> CallToolResult:
    """Delete a conversation and its folder (the view asks first)."""
    return _result(engine.delete(chat_id))
