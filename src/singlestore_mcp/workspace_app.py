"""Standalone SingleStore Workspace: the workspace in a browser window, without Claude.

    pythonw -m singlestore_mcp.workspace_app [--database SASDP] [--view sql] [--browser]

Starts the app server (the same in-process "browser view" the MCP server
uses for "Open in browser") on 127.0.0.1 and opens the workspace in an Edge
app window (or the default browser with --browser). A second launch reuses
the running server and just opens another window. The server shuts down a
few minutes after the last window closes (each page says so when it closes; one that is only silent, because
the browser froze it in the background, keeps the server for up to 12 hours). Time asleep doesn't count.

Its address (port and token) is kept in ``workspace.json`` and reused by the
next start, so a window left open while the server was replaced (newer code)
reconnects by itself. "Reset browser links" (Connections) gives it a new token.

Reads the same SINGLESTORE_* environment variables as the MCP server. The
editor's chat works through the in-editor assistant (Claude Code); "send to
the Claude chat" isn't available here.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from . import fileio
from .paths import data_dir

log = logging.getLogger("singlestore_mcp.desktop")

DEFAULT_PORT = 8790
IDLE_SHUTDOWN_SECONDS = 300
SILENT_PAGE_SECONDS = 12 * 3600  # an open window not heard for this long: the browser is gone without saying so
SLEEP_GAP_SECONDS = 10  # the 1 s loop came back this much later: the computer slept
LOG_MAX_BYTES = 1_000_000  # desktop-studio.log rolls over at this size (3 files kept)
_EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


def code_fingerprint() -> str:
    """Changes whenever a file of this package changes (so a running server can be replaced)."""
    import hashlib

    h = hashlib.sha1()
    root = Path(__file__).parent
    for p in sorted(root.rglob("*")):
        if p.suffix in (".py", ".html", ".js", ".css", ".json", ".md") and "__pycache__" not in p.parts:
            st = p.stat()
            h.update(f"{p.relative_to(root)}:{st.st_mtime_ns}:{st.st_size}".encode())
    return h.hexdigest()[:12]


def _stop(state: dict) -> None:
    """Stop a running workspace server (outdated code): ask it, then end the process."""
    base = f"http://127.0.0.1:{state['port']}/{state['token']}"
    try:
        urllib.request.urlopen(f"{base}/shutdown", timeout=2).read()
    except OSError:
        pass
    for _ in range(30):
        time.sleep(0.2)
        try:
            urllib.request.urlopen(f"{base}/ping", timeout=1)
        except OSError:
            return
    try:
        os.kill(int(state["pid"]), 9)
    except (OSError, ValueError, KeyError):
        pass
    time.sleep(0.5)


def _state_file() -> Path:
    return data_dir() / "workspace.json"


def _previous() -> dict:
    """The address the last workspace server used (kept after it stopped), or {}."""
    try:
        state = json.loads(_state_file().read_text(encoding="utf-8"))
        port, token = state.get("port"), state.get("token")
        if isinstance(port, int) and isinstance(token, str) and len(token) >= 16:
            return {"port": port, "token": token}
    except (OSError, ValueError, AttributeError):
        pass
    return {}


class _StateStore:
    """Keeps a new token (Reset browser links) in workspace.json."""

    def __init__(self, state: dict) -> None:
        self.state = state

    def load(self) -> None:
        return None

    def save(self, port: int, token: str) -> None:
        self.state.update(port=port, token=token)
        fileio.write_text(_state_file(), json.dumps(self.state))


def _running() -> dict | None:
    """The state of a workspace server that's already running, if any."""
    try:
        state = json.loads(_state_file().read_text(encoding="utf-8"))
        url = f"http://127.0.0.1:{state['port']}/{state['token']}/ping"
        with urllib.request.urlopen(url, timeout=2) as res:
            return state if res.status == 200 else None
    except (OSError, ValueError, KeyError):
        return None


def _workspace_url(state: dict, args: dict) -> str:
    query = urllib.parse.urlencode({"tool": "sql_editor", "args": json.dumps(args)})
    return f"http://127.0.0.1:{state['port']}/{state['token']}/?{query}"


def _open_window(url: str, use_browser: bool) -> None:
    edge = next((p for p in _EDGE_PATHS if Path(p).exists()), None) or shutil.which("msedge")
    if edge and not use_browser:
        # --app: its own window without tabs or address bar, like a desktop app.
        subprocess.Popen([edge, f"--app={url}"], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    else:
        webbrowser.open(url)


def _free_port(preferred: int) -> int:
    """``preferred`` if nothing listens there, else any free port (checked with an exclusive bind)."""
    import socket

    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
            except OSError:
                continue
    raise OSError("No free port")


def _start_log() -> None:
    """``logs/desktop-studio.log`` in the data folder (3 x 1 MB): start and stop, sleeps, windows, the network's ups and
    downs, slow calls, and Python errors and crashes (pythonw has no console to show them)."""
    import faulthandler
    import sys
    from logging.handlers import RotatingFileHandler

    folder = data_dir("logs")
    handler = RotatingFileHandler(folder / "desktop-studio.log", maxBytes=LOG_MAX_BYTES, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root = logging.getLogger("singlestore_mcp")
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    # stderr and crash dumps get a file of their own that never rotates: a rollover closes the log's stream, and a
    # stderr pointing at it would then fail every write ("I/O operation on closed file"), a crash dump could land in
    # whatever file reused its descriptor. Started afresh when it's grown over the log's size.
    err_path = folder / "desktop-studio.stderr.log"
    try:
        fresh = err_path.stat().st_size > LOG_MAX_BYTES
    except OSError:
        fresh = False
    err = open(err_path, "w" if fresh else "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - open for the process' life
    if sys.stderr is None:  # pythonw: uncaught errors in threads and the server would vanish
        sys.stderr = err
    try:
        faulthandler.enable(err)
    except (OSError, ValueError, AttributeError):
        pass

    def unhandled(args: threading.ExceptHookArgs) -> None:
        log.error("error in thread %s", getattr(args.thread, "name", "?"), exc_info=(args.exc_type, args.exc_value, args.exc_traceback))  # type: ignore[arg-type]

    threading.excepthook = unhandled


class _IdleTimer:
    """Seconds without a request, not counting time the computer slept. Open pages can't ping during a sleep, so by
    the wall clock every sleep over five minutes looked like "all windows closed" and the server stopped on resume,
    before its page could ping it. After a sleep the count starts again."""

    def __init__(self, now: float) -> None:
        self._start = self._last = now

    def idle(self, now: float, last_activity: float) -> float:
        if now - self._last > SLEEP_GAP_SECONDS:
            log.info("the computer slept for %.0f s", now - self._last)
            self._start = now
        self._last = now
        return now - max(self._start, last_activity)


def _warm_database() -> None:
    try:
        from .db import db

        db.warm()
    except Exception:  # noqa: BLE001 - the app shows connection problems itself
        pass


_SPLASH = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>SAS SpeedyStore Studio</title>
<!--S2:FAVICON-->
<style>:root{color-scheme:light dark}html,body{height:100%;margin:0;background:light-dark(#fff,#1e1e1e)}</style>
</head><body><!--S2:SPLASH-->
<script>
const target = __TARGET__, ping = target.split("?")[0] + "ping", t0 = Date.now();
S2Splash.status("Starting the server…");
(function poll() {
  fetch(ping + "?t=" + Date.now(), { mode: "no-cors", cache: "no-store" })
    // #s2-continue: the host page carries on with the logo as it is (no second intro).
    .then(() => location.replace(target + "#s2-continue"))
    .catch(() => {
      if (Date.now() - t0 > 90000) S2Splash.status("The workspace didn't start. Close this window and try the shortcut again.");
      else setTimeout(poll, 250);
    });
})();
</script></body></html>"""


def _splash_module():
    """apps/splash.py loaded on its own: importing the apps package loads the whole server (seconds), and this page
    must show at once."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("_s2_splash", Path(__file__).with_name("apps") / "splash.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _splash(target: str) -> Path:
    """A local "Starting…" page that switches to ``target`` once the server answers."""
    path = data_dir() / "starting.html"
    path.write_text(_splash_module().expand(_SPLASH).replace("__TARGET__", json.dumps(target)), encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="Open the SingleStore Workspace in a browser window.")
    parser.add_argument("--database", help="database to start in")
    parser.add_argument("--view", default="sql", choices=["sql", "notebook", "schema", "pipelines", "cluster", "history", "security", "config", "alerts", "workload", "connections"])
    parser.add_argument("--port", type=int, default=None, help=f"default: the last one used, else {DEFAULT_PORT}")
    parser.add_argument("--browser", action="store_true", help="open in the default browser instead of an Edge app window")
    parser.add_argument("--no-open", action="store_true", help="start the server and print the URL, without opening a window")
    opts = parser.parse_args()
    args = {k: v for k, v in {"database": opts.database, "view": None if opts.view == "sql" else opts.view}.items() if v}

    build = code_fingerprint()
    state = _running()
    if state and state.get("build") == build:
        if not opts.no_open:
            _open_window(_workspace_url(state, args), opts.browser)
        return
    _start_log()
    if state:
        log.info("replacing the running server (older code)")
        _stop(state)  # running an older version of the code: replace it

    # Start-up work runs in parallel: the window opens at once on a "Starting…"
    # page, the database connections open in the background, and the server
    # code loads meanwhile (the slowest part: the MCP SDK). The page switches
    # to the workspace as soon as the server answers.
    # The last server's address again (open windows reconnect), unless another port is asked for.
    previous = _previous()
    preferred = opts.port or previous.get("port") or DEFAULT_PORT
    token = previous.get("token") if previous.get("port") == preferred else None
    token = token or secrets.token_urlsafe(24)
    port = _free_port(preferred)
    state = {"port": port, "token": token, "pid": os.getpid(), "build": build}
    if opts.no_open:
        pass
    else:
        _open_window(_splash(_workspace_url(state, args)).as_uri(), opts.browser)
    threading.Thread(target=_warm_database, name="db-warm-early", daemon=True).start()

    # Importing the server registers every tool and app page; no MCP client needed.
    from . import server_impl
    from .apps._core import set_browser_reset, set_browser_url_factory
    from .apps.browser_view import BrowserView
    from .server_impl import mcp

    store = _StateStore(state)
    try:
        view = BrowserView(mcp, port=port, token=token, store=store)
        view.url("sql_editor", {})  # starts the HTTP server
    except OSError:  # the port was taken in the meantime: use any free port (the splash can't follow; reopen)
        view = BrowserView(mcp, port=0, token=token, store=store)
        state["port"] = urllib.parse.urlsplit(view.url("sql_editor", {})).port
        if not opts.no_open:
            _open_window(_workspace_url(state, args), opts.browser)
    view.allow_shutdown = True
    # Browser links and "Reset browser links" in this process use this view (not a second server on an MCP slot).
    server_impl.browser_view = view
    set_browser_url_factory(view.url)
    set_browser_reset(view.rotate_token)
    from . import alerts

    alerts.start()  # background alert checks while the workspace server runs
    from . import viya_probe

    viya_probe.start()  # the SAS Viya probe, when Settings → Monitoring has it on (off by default)
    from . import metrics_store

    metrics_store.start()  # metrics history for the Cluster Monitor (SINGLESTORE_MCP_METRICS=0 turns it off)
    from . import saved_sql

    # A full-text test cut off by a stop or crash: set the event trace back (in the background: needs the cluster).
    threading.Thread(target=saved_sql.recover, name="capture-recover", daemon=True).start()
    fileio.write_text(_state_file(), json.dumps(state))
    log.info("started: pid %s, port %s, build %s", os.getpid(), state["port"], build)
    if opts.no_open:
        print(_workspace_url(state, args), flush=True)

    timer = _IdleTimer(time.time())
    try:
        while not view.shutdown_requested:
            # (the timer is asked every time: it notices sleeps by its own gaps)
            idle = timer.idle(time.time(), view.last_activity) >= IDLE_SHUTDOWN_SECONDS
            if idle and not view.open_pages(SILENT_PAGE_SECONDS):
                log.info("stopping: no window open for %d s", IDLE_SHUTDOWN_SECONDS)
                break
            time.sleep(1)
        else:
            log.info("stopping: asked to (a newer server replaces this one)")
    except BaseException:
        log.exception("stopped by an error")
        raise
    finally:
        # The file stays (its port and token are reused by the next start); only the pid goes.
        try:
            kept = json.loads(_state_file().read_text(encoding="utf-8"))
            if kept.get("pid") == os.getpid():
                kept.pop("pid", None)
                fileio.write_text(_state_file(), json.dumps(kept))
        except (OSError, ValueError, AttributeError):
            pass
        from . import assistant

        alerts.stop(timeout=2.0)
        metrics_store.stop(timeout=2.0)
        assistant._close_all()


if __name__ == "__main__":
    main()
