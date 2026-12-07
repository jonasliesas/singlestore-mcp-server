"""The LLM setup of Studio's Claude: which account and model the Chat view and the in-view assistants (Ask Claude in
the SQL Editor, Notebook, Query History and Workload) run on - one setup for all of them.

Ported from the migration app (sas-to-singlestore-ddl, ``app/claude_jobs.py``), same file format, so one PC can keep
the same accounts for both:

- **Accounts** live in ``SINGLESTORE_MCP_HOME/claude_accounts.json`` (each user's own; never in the repo):
  ``default`` - this PC's own Claude Code login (no entry needed);
  ``company`` - the company's account, by environment variables, e.g. Microsoft Foundry
  ``{"company": {"label": "Foundry", "env": {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": "<res>",
  "ANTHROPIC_DEFAULT_OPUS_MODEL": "<deployment>", ...}}}`` (sign in with ``az login``; no key in the file).
  ``SINGLESTORE_MCP_CLAUDE_COMPANY_ENV`` (a JSON object) overrides that ``env`` (like the app's SAS2S2_CLAUDE_COMPANY_ENV);
  any other name with an ``endpoint`` - a model server Claude Code is pointed at (``ANTHROPIC_BASE_URL``: Ollama on
  this PC, a server in the company's network); its key, if it needs one, in the credential store
  (``claude-account:<name>``), never in the file.
- **The account in use** is the Settings choice ``assistant.account``; a conversation keeps the account it started on.
- **The model**: a conversation's own pick, else the Settings choice ``assistant.model`` (``default``: the account's
  ``model`` in claude_accounts.json, else Claude Code's own). On an endpoint account Claude's aliases mean nothing:
  its own models (``models``) and default model (``model``).

Nothing here prints or logs an account's variables or keys: ``accounts_info`` gives names and labels only.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .paths import data_dir

ACCOUNTS = ("default", "company")
ACCOUNT_LABEL = {"default": "this PC's own Claude login", "company": "the company's account"}
MODELS = ("opus", "sonnet", "haiku")
COMPANY_ENV_VAR = "SINGLESTORE_MCP_CLAUDE_COMPANY_ENV"
ACCOUNT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
# the app's actions in the chat per account kind: on - the policy table; ask - every action is a card the user
# confirms (also the policy's "do"); off - read only (and say what it would do)
CHAT_ACTIONS = ("off", "ask", "on")
MAY_DEFAULT = {"claude": {"chat_actions": "on"}, "open": {"chat_actions": "ask"}}
# what a process on another account must not inherit: another endpoint or another login
_OTHER_LOGIN = re.compile(r"^(ANTHROPIC_|CLAUDE_CODE_|CLAUDECODE$|CLAUDE_AGENT_SDK_)", re.I)
# the Studio's own secrets never reach a Claude Code process (its own login variables stay)
_SECRET = re.compile(r"TOKEN|PASSWORD|SECRET|_KEY$|PASSWD|CREDENTIAL", re.I)
_KEEP = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")
_KEY_PREFIX = "claude-account:"
LOGIN = re.compile(r"not logged in|please run /login|invalid api key|authentication_error|oauth token|/login", re.I)


def accounts_file() -> Path:
    return data_dir() / "claude_accounts.json"


def _data() -> dict[str, Any]:
    try:
        got = json.loads(accounts_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _chat_mode(v: Any) -> str:
    if v is True:
        return "on"
    if v is False or v is None:
        return "off"
    v = str(v).strip().lower()
    return v if v in CHAT_ACTIONS else "off"


def _spec(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    kind = str(raw.get("kind") or "open").strip().lower()
    kind = kind if kind in MAY_DEFAULT else "open"
    models = [str(m).strip() for m in raw.get("models") or [] if str(m).strip()]
    model = str(raw.get("model") or "").strip() or (models[0] if models else "")
    if model and model not in models:
        models.insert(0, model)
    may = dict(MAY_DEFAULT[kind])
    if isinstance(raw.get("may"), dict) and "chat_actions" in raw["may"]:
        may["chat_actions"] = _chat_mode(raw["may"]["chat_actions"])
    return {"account": name, "label": str(raw.get("label") or name), "kind": kind,
            "endpoint": str(raw.get("endpoint") or "").strip().rstrip("/"), "models": models, "model": model,
            "credential": "keyring" if raw.get("credential") == "keyring" else "none", "may": may}


def endpoint_accounts() -> dict[str, dict[str, Any]]:
    """{name: spec} of the accounts reached by an endpoint (names other than default / company)"""
    out = {}
    for name, raw in _data().items():
        if name in ACCOUNTS or not isinstance(raw, dict) or not raw.get("endpoint") or not ACCOUNT_NAME.fullmatch(str(name)):
            continue
        out[str(name)] = _spec(str(name), raw)
    return out


def account_names() -> tuple[str, ...]:
    return (*ACCOUNTS, *endpoint_accounts())


def account_label(account: str | None) -> str:
    account = account or "default"
    if account == "company":
        label = (_data().get("company") or {}).get("label") if isinstance(_data().get("company"), dict) else None
        return f"the company's account ({label})" if label else ACCOUNT_LABEL["company"]
    if account in ACCOUNT_LABEL:
        return ACCOUNT_LABEL[account]
    spec = endpoint_accounts().get(account)
    return spec["label"] if spec else f"the account {account} (not on this PC)"


def account_kind(account: str | None) -> str:
    """claude, or open for an endpoint account whose model is not Claude's"""
    spec = endpoint_accounts().get(account or "")
    return spec["kind"] if spec else "claude"


def chat_actions(account: str | None) -> str:
    spec = endpoint_accounts().get(account or "")
    return spec["may"]["chat_actions"] if spec else "on"


def company_env() -> dict[str, str]:
    """the company account's variables: SINGLESTORE_MCP_CLAUDE_COMPANY_ENV (JSON object), else ``env`` of ``company``
    in claude_accounts.json; {} when this PC has none"""
    raw = os.environ.get(COMPANY_ENV_VAR)
    try:
        got = json.loads(raw) if raw else (_data().get("company") or {}).get("env") or {}
    except (ValueError, AttributeError):
        return {}
    return {str(k): str(v) for k, v in got.items()} if isinstance(got, dict) else {}


def available(account: str | None) -> tuple[bool, str]:
    """(usable on this PC, why not)"""
    account = account or "default"
    if account == "default":
        return True, ""
    if account == "company":
        return (True, "") if company_env() else (False, (
            f"This PC has no company account: write its variables to {accounts_file()} as "
            "{\"company\": {\"env\": {...}}} (README, Claude accounts) - nothing was sent."))
    spec = endpoint_accounts().get(account)
    if not spec:
        return False, f"This PC has no Claude account {account!r} ({accounts_file()}) - nothing was sent."
    if spec["credential"] == "keyring" and not _key_of(account):
        return False, f"{spec['label']} needs a key, and this PC's credential store has none - nothing was sent."
    return True, ""


def models_of(account: str | None) -> list[str]:
    spec = endpoint_accounts().get(account or "")
    return list(spec["models"]) if spec else list(MODELS)


def account_model(account: str | None) -> str:
    """the account's default model on this PC (``model`` of its entry), '' for none"""
    spec = endpoint_accounts().get(account or "")
    if spec:
        return spec["model"]
    got = _data().get(account or "default")
    v = str(got.get("model") or "").strip().lower() if isinstance(got, dict) else ""
    return v if v in MODELS else ""


def _key_of(account: str) -> str:
    from .connections import get_password

    return get_password(_KEY_PREFIX + account) or ""


# ---- the choice in Settings ---------------------------------------------------------------------------------------
def chosen_account() -> str:
    from . import settings_store

    v = str(settings_store.get("assistant.account") or "").strip().lower()
    return v or "default"


def model_for(account: str | None, pick: str | None = None) -> str:
    """the model a process on ``account`` runs: ``pick`` (a conversation's own, or a profile's alias) when the account
    offers it, else the Settings choice assistant.model (default: the account's own model), else '' (Claude Code's)"""
    from . import settings_store

    account = account or "default"
    have = models_of(account)
    if pick:
        hit = next((m for m in have if m.lower() == str(pick).lower()), "")
        if hit:
            return hit
    if account in endpoint_accounts():
        return account_model(account)
    choice = str(settings_store.get("assistant.model") or "").strip()
    if choice and choice.lower() != "default":
        return choice
    return account_model(account)


def effort_for(account: str | None, effort: str | None = None) -> str | None:
    """--effort for a Claude model (an open model's server has none)"""
    from . import settings_store

    if account_kind(account) == "open":
        return None
    return effort or settings_store.get("assistant.effort") or None


# ---- the process environment -------------------------------------------------------------------------------------
def account_env(account: str, base: dict[str, str], model: str = "") -> dict[str, str]:
    """``base`` for a Claude Code process on ``account``: default - as it is; company - no endpoint or login of another
    account, then the company's variables; an endpoint account - its address, key and model. Refused (RuntimeError)
    when this PC has no such account"""
    account = account or "default"
    ok, why = available(account)
    if not ok:
        raise RuntimeError(why)
    if account == "default":
        return dict(base)
    env = {k: v for k, v in base.items() if not _OTHER_LOGIN.match(k)}
    if account == "company":
        env.update(company_env())
        return env
    spec = endpoint_accounts()[account]
    key = _key_of(account) if spec["credential"] == "keyring" else ""
    env.update(ANTHROPIC_BASE_URL=spec["endpoint"], ANTHROPIC_AUTH_TOKEN=key or "none", ANTHROPIC_API_KEY="",
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    m = model or spec["model"]
    if m:
        for var in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
            env[var] = m
    return env


def process_env(account: str, model: str = "", **extra: str) -> dict[str, str]:
    """The environment of a chat process: Studio's own without its secrets (passwords, tokens, keys - Claude's own
    login variables stay), then the account's (``account_env``) and ``extra``."""
    env = {k: v for k, v in os.environ.items() if not _SECRET.search(k) or k in _KEEP}
    env = account_env(account, env, model)
    env.update(PYTHONIOENCODING="utf-8", **extra)
    return env


# ---- an endpoint's server ----------------------------------------------------------------------------------------
_ready: dict[tuple[str, str], float] = {}


def endpoint_models(account: str, timeout: float = 5.0) -> list[str]:
    spec = endpoint_accounts().get(account)
    if not spec:
        raise RuntimeError(f"This PC has no account {account} with an endpoint.")
    key = _key_of(account) if spec["credential"] == "keyring" else ""
    head = {"Authorization": f"Bearer {key}"} if key else {}
    last = ""
    for path, pick in (("/v1/models", lambda d: [m.get("id") for m in d.get("data") or []]),
                       ("/api/tags", lambda d: [m.get("name") or m.get("model") for m in d.get("models") or []])):
        try:
            req = urllib.request.Request(spec["endpoint"] + path, headers=head)
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - the PC's own account
                got = json.loads(r.read().decode("utf-8", "replace") or "{}")
            names = [str(n) for n in pick(got if isinstance(got, dict) else {}) if n]
            if names:
                return names
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last = str(getattr(exc, "reason", "") or exc)[:160]
    raise RuntimeError(f"The server of {spec['label']} ({spec['endpoint']}) does not answer"
                       + (f" ({last})" if last else "") + " - nothing was sent.")


def endpoint_ready(account: str, model: str) -> None:
    """before a process starts on an endpoint account: its server answers and has the model (else refused - never
    another account instead). A good answer holds 60 s"""
    if account not in endpoint_accounts():
        return
    if not model:
        raise RuntimeError(f"{account_label(account)} names no model in {accounts_file()} - nothing was sent.")
    if time.time() - _ready.get((account, model), 0) < 60:
        return
    names = endpoint_models(account)
    same = lambda a, b: a.lower() == b.lower() or f"{a.lower()}:latest" == b.lower() or a.lower() == f"{b.lower()}:latest"  # noqa: E731
    if not any(same(model, n) for n in names):
        raise RuntimeError(f"Model {model} is not on the server of {account_label(account)} - nothing was sent.")
    _ready[(account, model)] = time.time()


# ---- for the views -----------------------------------------------------------------------------------------------
def accounts_info() -> dict[str, Any]:
    """The accounts of this PC for Settings and the Chat view: names, labels, kind, models, whether usable - never
    an account's variables or keys."""
    rows = []
    for a in account_names():
        ok, why = available(a)
        rows.append({"account": a, "label": account_label(a), "kind": account_kind(a), "available": ok,
                     "why": why if not ok else "", "models": models_of(a), "model": account_model(a)})
    chosen = chosen_account()
    return {"accounts": rows, "chosen": chosen, "chosen_label": account_label(chosen),
            "chosen_available": available(chosen)[0], "file": str(accounts_file()),
            "company_env_var": bool(os.environ.get(COMPANY_ENV_VAR))}


def cli_command(claude: str) -> list[str]:
    """the command of a Claude Code executable: SINGLESTORE_MCP_CLAUDE may be a JSON list (a script and its
    interpreter - the tests' fake CLI)"""
    if claude.lstrip().startswith("["):
        try:
            got = json.loads(claude)
            return [str(x) for x in got] if isinstance(got, list) else [claude]
        except ValueError:
            return [claude]
    return [claude]
