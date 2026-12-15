"""SAS SpeedyStore Studio as an HTTP app on a server: one process per user, started by the hub.

    python -m singlestore_mcp.studio_server --stdin-config      # started by the hub (singlestore_mcp.hub)
    python -m singlestore_mcp.studio_server                     # one user, settings from the environment

The same Workspace as ``workspace_app`` (the in-process browser view of the MCP server), without Claude, stdio,
an Edge window or the restart supervisor. Server mode (``server_mode``) is switched on: notebooks and the Claude
assistants are off unless switched on, secrets go to the encrypted file store (no OS keyring), and the file
browser's "This computer" is the user's own Studio folder (``HOME``).

Started by the hub, it reads one JSON line from stdin before anything else::

    {"token": "<path token>", "secret_key": "<Fernet key>", "user": "<SAS user id>",
     "public_base": "/studio/", "sas_client": {"id": "...", "secret": "..."},
     "gateway": {"url": "http://127.0.0.1:<broker port>", "key": "<this Studio's key>", "max_kernels": 3},
     "seed": {"viya": {...}, "singlestore": {...}}}

so nothing secret is in its command line or environment (another process of the same OS user could read those).
It then prints ``STUDIO-READY <port>`` and serves until its stdin closes (the hub stopped it or went away).
The hub reaches it on 127.0.0.1:<port>/<token>/ only; the user's browser never sees the port or token.

Environment (the hub sets these): SINGLESTORE_MCP_HOME (state), HOME / USERPROFILE (the user's files),
SINGLESTORE_MCP_SQL_DIR, SINGLESTORE_STUDIO_BIND (default 127.0.0.1), SINGLESTORE_STUDIO_PORT (default 0: any),
SINGLESTORE_MCP_NOTEBOOKS / SINGLESTORE_MCP_ASSISTANT (default off). Standalone (no --stdin-config):
SINGLESTORE_STUDIO_TOKEN (default: a new one, printed), SINGLESTORE_STUDIO_PUBLIC_BASE,
SINGLESTORE_STUDIO_ALLOWED_HOSTS / _ORIGINS (comma-separated; behind your own reverse proxy),
SINGLESTORE_MCP_SECRET_KEY (Fernet key of the secrets file; default: a key file in the state folder).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from typing import Any


def _csv(name: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in os.environ.get(name, "").split(",") if x.strip())


# The hub's group rules for this user (SAS groups for Studio / notebooks), re-checked after each Viya token renewal.
_access: dict[str, Any] = {"rules": None, "viya_url": "", "name": "", "timer": None}


def report_access(data: dict[str, Any]) -> None:
    """Tell the hub (over stdout, which only the hub reads) what the last group check found."""
    print("STUDIO-ACCESS " + json.dumps(data), flush=True)


def recheck_access(viya_url: str, access_token: str) -> dict[str, Any] | None:
    """After a token renewal: the user's groups with the new token; notebooks follow at once, the hub stops this
    Studio if app access is gone. A failed check changes nothing (identities may be down for a moment)."""
    from . import sas_viya, server_mode
    from .hub import access

    rules = _access["rules"]
    if not rules or viya_url.rstrip("/") != str(_access["viya_url"]).rstrip("/"):
        return None
    verify = next((bool(c.get("ssl_verify", True)) for c in sas_viya.saved() if c.get("url", "").rstrip("/") == viya_url.rstrip("/")), True)

    def get(path: str) -> tuple[int, Any]:
        return sas_viya._http("GET", viya_url.rstrip("/") + path, verify=verify,
                              headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"})

    try:
        groups = access.fetch_groups(get, server_mode.user() or "")
    except Exception:  # noqa: BLE001 - identities down / network: keep the access the user has
        report_access({"check": "failed"})
        return None
    result = access.decide(server_mode.user() or "", access.Rules.from_json(rules), groups)
    server_mode.set_notebooks(result.notebooks)
    report_access(result.to_json())
    return result.to_json()


def _renew_now_and_then(every_s: float) -> None:
    """Renew the hub's Viya sign-in before it expires even without SAS work, so the group re-check runs at least
    once per token lifetime."""
    from . import sas_viya

    def run() -> None:
        while True:
            time.sleep(every_s)
            try:
                sas_viya.token(min_valid=int(every_s) + 60, name=_access["name"] or None)
            except Exception:  # noqa: BLE001 - signed out of SAS / offline: nothing to re-check with
                pass

    if _access["timer"] is None:
        _access["timer"] = threading.Thread(target=run, name="access-renew", daemon=True)
        _access["timer"].start()


def apply_access(acc: dict[str, Any], viya_name: str = "") -> None:
    from . import server_mode

    server_mode.set_notebooks(bool(acc.get("notebooks")))
    if acc.get("rules"):
        _access.update(rules=acc["rules"], viya_url=acc.get("viya_url") or "", name=viya_name)
        server_mode.set_token_hook(recheck_access)
        _renew_now_and_then(float(os.environ.get("SINGLESTORE_STUDIO_ACCESS_CHECK_S", "600") or 600))


def apply_seed(seed: dict[str, Any]) -> dict[str, Any]:
    """Put the hub's sign-in and defaults into this user's state: the SAS Viya connection with the user's token
    (from the hub's SAS Logon sign-in), and a default SingleStore connection (host/port/database, no password)
    if the user has none of that name yet. With a shared SingleStore user (``shared``) the hub owns that
    connection: it is kept up to date (address, user, the shared password if given). Returns what was done (no
    secrets)."""
    from . import connections, sas_viya

    done: dict[str, Any] = {}
    if "collector" in seed:  # the Studio repository (None: the hub's collector isn't running)
        from . import remote

        c = seed["collector"] or {}
        remote.configure(c.get("url"), c.get("token"), c.get("source"))
        done["collector"] = remote.configured()
    viya = seed.get("viya") or {}
    if isinstance(seed.get("access"), dict):  # the user's notebook flag + group rules (from the hub's sign-in check)
        apply_access(seed["access"], str(viya.get("name") or ""))
        done["notebooks"] = bool(seed["access"].get("notebooks"))
    if viya.get("url") and viya.get("name"):
        name, url = str(viya["name"]), str(viya["url"]).rstrip("/")
        values = {"name": name, "url": url, "client_id": viya.get("client_id") or "vscode",
                  "ssl_verify": bool(viya.get("ssl_verify", True))}
        if viya.get("compute_context"):
            values["compute_context"] = viya["compute_context"]
        existing = next((c for c in sas_viya.saved() if c["name"] == name), None)
        if existing is None:
            sas_viya.save_connection(values)
        elif existing["url"] != url or existing["client_id"] != values["client_id"]:
            sas_viya.save_connection({**existing, **values}, original_name=name)
        tokens = viya.get("tokens") or {}
        if tokens.get("access_token"):
            sas_viya._store(name, tokens, values["client_id"], "SAS Logon (Studio sign-in)", url)
            done["viya_token"] = True
        if not sas_viya.active_name() or viya.get("activate"):
            sas_viya.activate(name)
        done["viya"] = name
    s2 = seed.get("singlestore") or {}
    if s2.get("host") and s2.get("name"):
        name = str(s2["name"])
        values = {"name": name, "host": s2["host"], "port": int(s2.get("port") or 3306),
                  "user": s2.get("user") or "", "database": s2.get("database") or None,
                  "ssl_disabled": bool(s2.get("ssl_disabled"))}
        existing = next((p for p in connections.profiles() if p.name == name and not p.builtin), None)
        if existing is None:
            fresh = not [p for p in connections.profiles() if not p.builtin]
            connections.save(values, password=s2.get("password") or None)
            if fresh:
                connections.activate(name)
            done["singlestore"] = name
        elif s2.get("shared"):
            # The shared user (STUDIO_DEFAULT_S2_USER): the hub owns this connection, so a changed address, user or
            # password reaches every user at their next sign-in. The user's other connections stay as they are.
            if (existing.host, existing.port, existing.user, existing.database) != \
                    (values["host"], values["port"], values["user"], values["database"]) or s2.get("password"):
                keep = {**existing.__dict__, "ssl_disabled": existing.ssl_disabled or bool(s2.get("ssl_disabled"))}
                connections.save({**keep, **{k: v for k, v in values.items() if k != "ssl_disabled"}},
                                 password=s2.get("password") or None, original_name=name)
                done["singlestore"] = name
    return done


def _quiet(fn: Any) -> None:
    try:
        fn()
    except Exception:  # noqa: BLE001 - the app shows connection problems itself
        pass


def _watch_stdin(view: Any) -> None:
    """The hub keeps stdin open while this process should run: EOF (stopped, or the hub died) ends it."""
    def run() -> None:
        try:
            while sys.stdin.readline():
                pass
        except (OSError, ValueError):
            pass
        view.shutdown_requested = True

    threading.Thread(target=run, name="studio-stdin", daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SAS SpeedyStore Studio, server mode (one user).")
    parser.add_argument("--stdin-config", action="store_true", help="read the hub's settings (one JSON line) from stdin")
    opts = parser.parse_args(argv)
    os.environ["SINGLESTORE_MCP_SERVER_MODE"] = "1"
    os.environ.setdefault("SINGLESTORE_MCP_SAS_IMPORT", "0")  # never another tool's sign-in from the server's folders

    from . import server_mode

    cfg: dict[str, Any] = {}
    if opts.stdin_config:
        line = sys.stdin.readline()
        cfg = json.loads(line) if line.strip() else {}
    token = cfg.get("token") or os.environ.get("SINGLESTORE_STUDIO_TOKEN") or None
    key = cfg.get("secret_key") or os.environ.get("SINGLESTORE_MCP_SECRET_KEY") or None
    server_mode.set_secret_key(key)
    server_mode.set_user(cfg.get("user") or os.environ.get("SINGLESTORE_STUDIO_USER") or None)
    server_mode.set_admin(bool(cfg.get("admin")))  # the hub's word: the Workspace shows its Admin button (the hub checks again)
    sas_client = cfg.get("sas_client") or {}
    server_mode.set_sas_client(sas_client.get("id"), sas_client.get("secret"))
    server_mode.set_gateway(cfg.get("gateway"))  # STUDIO_NOTEBOOKS=gateway: the hub's kernel broker + this Studio's key
    public_base = cfg.get("public_base") or os.environ.get("SINGLESTORE_STUDIO_PUBLIC_BASE") or None
    bind = os.environ.get("SINGLESTORE_STUDIO_BIND", "127.0.0.1")
    port = int(os.environ.get("SINGLESTORE_STUDIO_PORT", "0") or 0)

    # Importing the server registers every tool and app page; no MCP client needed.
    from . import server_impl
    from .apps._core import set_browser_url_factory
    from .apps.browser_view import BrowserView
    from .server_impl import mcp

    seed_report: dict[str, Any] = {}
    if cfg.get("seed"):
        try:
            seed_report = apply_seed(cfg["seed"])
        except Exception as exc:  # noqa: BLE001 - the user can still set things up in Connections
            print(f"studio: couldn't apply the hub's settings: {type(exc).__name__}", file=sys.stderr, flush=True)

    from .db import db

    threading.Thread(target=lambda: _quiet(db.warm), name="db-warm", daemon=True).start()
    from .browser_address import new_token

    token = token or new_token()
    view = BrowserView(mcp, port=port, token=token, bind=bind, public_base=public_base,
                       allowed_hosts=_csv("SINGLESTORE_STUDIO_ALLOWED_HOSTS"), allowed_origins=_csv("SINGLESTORE_STUDIO_ALLOWED_ORIGINS"))
    view.extra_routes["hub/seed"] = lambda body: {"ok": True, "done": apply_seed(body)}
    view.url("sql_editor", {})  # starts the HTTP server
    server_impl.browser_view = view
    set_browser_url_factory(view.url)
    # No "Reset browser links" here: the address is the hub's business (set_browser_reset is left unset).
    from . import alerts, metrics_store

    alerts.start()
    metrics_store.start()
    from . import viya_probe

    viya_probe.start()
    print(f"STUDIO-READY {view.port}", flush=True)
    if not opts.stdin_config:
        base = public_base or f"http://{bind}:{view.port}/{token}/"
        print(f"Studio: {base}", flush=True)
        if seed_report:
            print(f"Studio: applied {sorted(seed_report)}", flush=True)
    else:
        _watch_stdin(view)
    try:
        idle = float(os.environ.get("SINGLESTORE_STUDIO_IDLE_MINUTES", "0") or 0) * 60
        while not view.shutdown_requested and not (idle and time.time() - view.last_activity > idle):
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        alerts.stop(timeout=2.0)
        metrics_store.stop(timeout=2.0)
        view.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
