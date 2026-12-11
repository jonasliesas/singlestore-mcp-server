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
  (``claude-account:<name>``), never in the file. Settings > Assistant > LLM servers adds, tests and removes them
  (``endpoint_save`` / ``endpoint_key`` / ``endpoint_delete`` / ``check_account``): an LLM on this PC (``reach`` pc,
  localhost) or an external server (``reach`` network, https).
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
# where a model server is (as the migration app's ``reach``, the two Studio offers): pc - on this PC (localhost; Ollama,
# LM Studio, vLLM); network - a server elsewhere (the company's network, an own GPU), reached over https
REACHES = ("pc", "network")
REACH_LABEL = {"pc": "LLM on this PC", "network": "LLM on an external server"}
_LOCAL = re.compile(r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/|$)", re.I)
_URL = re.compile(r"https?://[^\s/?#@]+(:\d+)?(/[^\s?#]*)?")
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,99}")
LOGIN =re.compile(r"not logged in|please run /login|invalid api key|authentication_error|oauth token|/login", re.I)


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
    endpoint = _base_url(raw.get("endpoint"))
    reach = str(raw.get("reach") or "").strip().lower()
    reach = reach if reach in REACHES else ("pc" if _LOCAL.match(endpoint) else "network")
    return {"account": name, "label": str(raw.get("label") or name), "kind": kind, "reach": reach,
            "endpoint": endpoint, "models": models, "model": model,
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
    if spec["reach"] == "pc" and _server():
        return False, PC_ON_SERVER
    if spec["credential"] == "keyring" and not _key_of(account):
        return False, (f"{spec['label']} needs an API key, and the credential store has none: set it in Settings > "
                       "Assistant > LLM servers - nothing was sent.")
    return True, ""


PC_ON_SERVER = ("An LLM on this PC can't be used when Studio runs on a server (localhost there is the server, not your "
                "PC): use an external server (https) instead - nothing was sent.")


def _server() -> bool:
    from . import server_mode

    return server_mode.enabled()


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
    hint = (" - is it started (e.g. `ollama serve`)?" if spec["reach"] == "pc"
            else " - is the server up, the address right, or the VPN on?")
    raise RuntimeError(f"The server of {spec['label']} ({spec['endpoint']}) does not answer"
                       + (f" ({last})" if last else "") + hint + " Nothing was sent.")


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


def _same(a: str, b: str) -> bool:
    a, b = a.lower(), b.lower()
    return a == b or f"{a}:latest" == b or a == f"{b}:latest"


# ---- model servers from Settings (as the migration app's Connect > LLM) -----------------------------------------
# Settings > Assistant > LLM servers adds, changes, tests and removes the endpoint accounts of claude_accounts.json
# (the same file and format as the migration app's, so one PC keeps one list). The address and model names go in the
# file; an API key only in the credential store (``claude-account:<name>``: the OS keyring, or in server mode the
# Studio's encrypted secrets file with the hub's key) - never in the file, never back to the page or a log.
def _write(change: Any) -> None:
    from . import fileio

    path = accounts_file()
    try:
        data = json.loads(fileio.read_text(path))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        data = {}
    except ValueError as exc:
        raise RuntimeError(f"{path} could not be read ({exc}) - nothing was changed.") from exc
    change(data)
    fileio.write_json(path, data, indent=2)
    _ready.clear()


def _base_url(endpoint: Any) -> str:
    """the server's base address, as Claude Code's ANTHROPIC_BASE_URL wants it: without a trailing / or /v1 (Claude
    Code and the model check add /v1/... themselves - an OpenAI-style http://host:11434/v1 would become /v1/v1/...)"""
    ep = str(endpoint or "").strip().rstrip("/")
    return ep[:-3].rstrip("/") if ep.lower().endswith("/v1") else ep


def _check_url(endpoint: str, reach: str) -> str:
    ep = _base_url(endpoint)
    if not _URL.fullmatch(ep):
        raise ValueError("The address is a URL such as http://localhost:11434 (this PC) or https://llm.example.com "
                         "(an external server), without a user name or password in it.")
    local = bool(_LOCAL.match(ep))
    if reach == "pc" and not local:
        raise ValueError("An LLM on this PC is reached at localhost (http://localhost:<port>); a server elsewhere is an "
                         "external server.")
    if reach == "network" and ep.lower().startswith("http://") and not local:
        raise ValueError("An external server is reached over https (http:// only for localhost): the prompts and the "
                         "API key would otherwise cross the network unencrypted.")
    return ep


def endpoint_save(account: str, endpoint: str, model: str, *, reach: str = "pc", label: str = "",
                  models: list[str] | str | None = None, kind: str = "open", needs_key: bool = False,
                  key: str | None = None, chat_actions: str = "") -> dict[str, Any]:
    """Add or change a model server on this PC (Settings > Assistant > LLM servers): ``reach`` pc (an LLM on this PC,
    localhost) or network (an external server, https); ``model`` the default model as the server names it, ``models``
    others it offers; ``kind`` open (not a Claude model: every action in the chat is a card the user confirms) or
    claude (a Claude model behind a gateway). ``needs_key``: the server wants an API key / token - ``key`` (when given)
    goes to the credential store, never to the file; '' or None keeps the stored one. Returns the account's row."""
    name = str(account or "").strip().lower()
    if name in ACCOUNTS or not ACCOUNT_NAME.fullmatch(name):
        raise ValueError("The server's name: lower case letters, digits, - and _ (up to 32; not default or company).")
    reach = reach if reach in REACHES else ""
    if not reach:
        raise ValueError(f"Where the LLM runs: {' or '.join(REACHES)}.")
    if reach == "pc" and _server():
        raise ValueError(PC_ON_SERVER)
    ep = _check_url(endpoint, reach)
    names = [m.strip() for m in (models.split(",") if isinstance(models, str) else models or []) if str(m).strip()]
    model = str(model or "").strip() or (names[0] if names else "")
    if not model:
        raise ValueError("Name the model as the server names it (e.g. qwen3:8b, llama3.1, gpt-oss:20b).")
    if any(not _MODEL_NAME.fullmatch(m) for m in [model, *names]):
        raise ValueError("A model name has letters, digits and . _ : / @ - only (as the server names it).")
    kind = kind if kind in MAY_DEFAULT else "open"
    mode = _chat_mode(chat_actions) if chat_actions else MAY_DEFAULT[kind]["chat_actions"]
    label = " ".join(str(label or "").split())[:60] or name
    if needs_key and key is not None and len(key) > 4000:
        raise ValueError("The API key is too long.")

    def change(data: dict[str, Any]) -> None:
        old = data.get(name) if isinstance(data.get(name), dict) else {}
        data[name] = {**{k: v for k, v in old.items() if k not in ("env", "key", "api_key", "token")},
                      "label": label, "kind": kind, "reach": reach, "endpoint": ep,
                      "models": list(dict.fromkeys([model, *names])), "model": model,
                      "credential": "keyring" if needs_key else "none",
                      "may": {**(old.get("may") if isinstance(old.get("may"), dict) else {}), "chat_actions": mode}}
    _write(change)
    if needs_key and key:
        endpoint_key(name, key)
    elif not needs_key:
        _forget_key(name)
    return endpoint_row(name)


def endpoint_key(account: str, key: str = "") -> dict[str, Any]:
    """Keep (or, empty, forget) a model server's API key in the credential store - never in a file."""
    from .connections import set_password

    if account not in endpoint_accounts():
        raise ValueError(f"No LLM server {account!r} on this PC.")
    key = str(key or "").strip()
    if key:
        set_password(_KEY_PREFIX + account, key)
    else:
        _forget_key(account)
    _ready.clear()
    return endpoint_row(account)


def _forget_key(account: str) -> None:
    from .connections import delete_password

    delete_password(_KEY_PREFIX + account)


def endpoint_delete(account: str) -> dict[str, Any]:
    """Remove a model server from this PC, its key too. Settings that name it go back to this PC's Claude login."""
    from . import settings_store

    if account not in endpoint_accounts():
        raise ValueError(f"No LLM server {account!r} on this PC.")
    _write(lambda data: data.pop(account, None))
    _forget_key(account)
    moved = False
    if chosen_account() == account and not settings_store.overridden(_ACCOUNT_SETTING):
        settings_store.set_many({_ACCOUNT_SETTING: "default"})
        moved = True
    return {"account": account, "removed": True, "chosen_reset": moved}


_ACCOUNT_SETTING = "assistant.account"


def endpoint_row(account: str) -> dict[str, Any]:
    """A model server for the page: name, label, where, address, models, whether a key is needed and set - never the
    key itself."""
    spec = endpoint_accounts()[account]
    ok, why = available(account)
    needs = spec["credential"] == "keyring"
    return {"account": account, "label": spec["label"], "kind": spec["kind"], "reach": spec["reach"],
            "reach_label": REACH_LABEL[spec["reach"]], "endpoint": spec["endpoint"], "model": spec["model"],
            "models": spec["models"], "needs_key": needs, "has_key": bool(_key_of(account)) if needs else False,
            "chat_actions": spec["may"]["chat_actions"], "available": ok, "why": why}


def check_account(account: str | None = None) -> dict[str, Any]:
    """Test connection (Settings): a model server - does it answer and have the model (GET /v1/models, else Ollama's
    /api/tags; nothing is sent to the model); this PC's login or the company's account - Claude Code is installed and
    the account is set up (no model call, no cost). Never raises: ``ok`` and a message."""
    account = account or chosen_account()
    t0 = time.time()
    spec = endpoint_accounts().get(account)
    if spec:
        ok, why = available(account)
        if not ok:
            return {"ok": False, "account": account, "message": why, "server_models": []}
        try:
            names = endpoint_models(account)
        except RuntimeError as exc:
            return {"ok": False, "account": account, "message": str(exc), "server_models": []}
        has = any(_same(spec["model"], n) for n in names)
        _ready[(account, spec["model"])] = time.time() if has else 0
        return {"ok": has, "account": account, "model": spec["model"], "server_models": names[:50],
                "seconds": round(time.time() - t0, 2),
                "message": (f"{spec['label']} answers ({round(time.time() - t0, 2)} s) and has {spec['model']}." if has
                            else f"{spec['label']} answers, but has no model {spec['model']} (it has: "
                                 f"{', '.join(names[:12]) or 'none'}) - pull it there or pick one of those.")}
    from .assistant import find_claude

    if account not in ACCOUNTS:
        return {"ok": False, "account": account, "message": f"This PC has no account {account!r}.", "server_models": []}
    if not find_claude():
        return {"ok": False, "account": account, "server_models": [], "message": (
            "Claude Code (the `claude` command) isn't installed or isn't on PATH for Studio - install it "
            "(npm install -g @anthropic-ai/claude-code) and log in once (`claude`, then /login).")}
    ok, why = available(account)
    if not ok:
        return {"ok": False, "account": account, "message": why, "server_models": []}
    return {"ok": True, "account": account, "server_models": [], "message": (
        f"Claude Code is installed and {account_label(account)} is set up. Its sign-in is checked at the first "
        "question (no model call was made now)." if account == "company" else
        "Claude Code is installed. It answers on this PC's own Claude login: if it isn't signed in, run `claude` "
        "once in a terminal and /login (no model call was made now).")}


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
            "company_env_var": bool(os.environ.get(COMPANY_ENV_VAR)),
            "servers": [endpoint_row(a) for a in endpoint_accounts()], "server_mode": _server()}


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
