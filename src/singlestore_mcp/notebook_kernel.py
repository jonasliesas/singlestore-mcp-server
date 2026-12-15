"""Python kernels for the Notebook app.

Notebook code runs in a real IPython (Jupyter) kernel inside its own Python
environment, so the MCP server needs no data-science packages:

* ``setup()`` creates the environment once with uv (or use an existing
  Python via SINGLESTORE_MCP_NOTEBOOK_PYTHON) and installs ipykernel,
  jupyter_client, pandas, matplotlib and singlestoredb.
* Each open notebook gets one kernel, run by ``notebook_bridge.py`` in that
  environment and driven over JSON lines.
* A cell run returns a run id at once; the app polls ``poll()`` for output as
  it arrives (stdout, tables, charts, errors).

Kernels close after 30 idle minutes, and when the MCP server exits (the
bridge sees stdin close).

Server mode with ``STUDIO_NOTEBOOKS=gateway`` (``server_mode.notebooks_mode()``): kernels run behind the hub's kernel
broker on Jupyter Enterprise Gateway instead (``notebook_gateway.GatewayKernel``, same events as the bridge), and
package installs / listing run in a short-lived kernel of the user (``pip install --target`` into the user's own
folder, ``STUDIO_PIP_MODE``).
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .paths import data_dir

# What SingleStore's example notebooks expect besides the kernel itself.
PACKAGES = ["ipykernel", "jupyter_client", "pandas", "matplotlib", "singlestoredb",
            "sqlalchemy", "sqlalchemy-singlestoredb", "ibis-framework", "scikit-learn",
            # SAS: SAS cells (saspy), CAS (swat), DLPy, model management (sasctl), optimization (sasoptpy)
            "saspy", "swat", "sas-dlpy", "sasctl", "sasoptpy"]
PYTHON_VERSION = "3.12"
# The tested versions of PACKAGES and everything they pull in, from uv.lock's notebook group (scripts/lock_notebook.py):
# the desktop and the server image install these, and the packages the app itself uses get the app's version.
CONSTRAINTS = Path(__file__).with_name("notebook_constraints.txt")
_IDLE_SECONDS = 1800
_MAX_KERNELS = 8
_MAX_RUNS = 200
_BRIDGE = Path(__file__).with_name("notebook_bridge.py")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _uv() -> str | None:
    """uv: on PATH, or where its installers put it (a shortcut started before the next sign-in
    doesn't see a PATH change made by a fresh uv install)."""
    found = shutil.which("uv")
    if found:
        return found
    exe = "uv.exe" if os.name == "nt" else "uv"
    candidates = [Path.home() / ".local" / "bin" / exe, Path.home() / ".cargo" / "bin" / exe]
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Links" / exe)
    return next((str(c) for c in candidates if c.exists()), None)


def _env_dir() -> Path:
    return data_dir() / "notebook-env"


def kernel_python() -> Path | None:
    configured = os.environ.get("SINGLESTORE_MCP_NOTEBOOK_PYTHON")
    if configured:
        return Path(configured)
    exe = _env_dir() / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return exe if exe.exists() and (_env_dir() / ".s2-ready").exists() else None


# ------------------------------------------------------------------ environment setup

_setup = {"state": "idle", "log": [], "started": None}
_setup_lock = threading.Lock()


def _gateway() -> bool:
    """Server mode, kernels behind the kernel gateway (STUDIO_NOTEBOOKS=gateway)."""
    from . import server_mode

    return server_mode.enabled() and server_mode.notebooks_mode() == "gateway"


def environment_status() -> dict[str, Any]:
    if _gateway():
        from . import server_mode

        with _setup_lock:
            state, log = _setup["state"], _setup["log"][-12:]
        mode = server_mode.pip_settings()[0]
        return {"state": "installing" if state == "installing" else "ready", "python": "kernel gateway",
                "packages": PACKAGES, "missing": [], "log": log, "kernels": "gateway", "pip_mode": mode,
                "note": server_mode.PIP_OFF if mode == "off" else None}
    py = kernel_python()
    with _setup_lock:
        state = _setup["state"]
        log = _setup["log"][-12:]
    if py and state not in ("installing",):
        return {"state": "ready", "python": str(py), "packages": PACKAGES, "missing": _missing_packages(), "log": log}
    return {"state": "missing" if state == "idle" else state, "log": log, "packages": PACKAGES,
            "folder": str(_env_dir()), "uv": bool(_uv())}


def _stamp() -> Path:
    return _env_dir() / ".s2-ready"


def _missing_packages() -> list[str]:
    """Packages added to PACKAGES since the environment was created (per its stamp)."""
    if os.environ.get("SINGLESTORE_MCP_NOTEBOOK_PYTHON"):
        return []
    try:
        have = set(_stamp().read_text(encoding="utf-8").split(","))
    except OSError:
        return []
    return [p for p in PACKAGES if p not in have] if have != {"ok"} else [p for p in PACKAGES[5:]]


def _check_enabled() -> None:
    from . import server_mode

    if not server_mode.notebooks_enabled():
        raise server_mode.FeatureOff(server_mode.NOTEBOOKS_OFF)


def _shared_environment() -> bool:
    """Server mode: the notebook environment is the server's, shared by every user (STUDIO_NOTEBOOK_PYTHON)."""
    from . import server_mode

    return server_mode.enabled()


def setup() -> dict[str, Any]:
    """Create the notebook environment, or add missing packages, in the background (idempotent)."""
    _check_enabled()
    if _gateway():
        return environment_status()  # the image's environment, on the gateway
    if _shared_environment() and not kernel_python():
        raise LookupError("The notebook Python environment isn't installed on this server (the Studio admin sets "
                          "STUDIO_NOTEBOOK_PYTHON).")
    with _setup_lock:
        if _setup["state"] == "installing" or (kernel_python() and not _missing_packages()):
            return environment_status()
        _setup.update(state="installing", log=["Starting…"], started=time.time())
    threading.Thread(target=_install, daemon=True).start()
    return environment_status()


# One requirement per word: a name with optional [extras] and version pins.
# No options (nothing starting with "-"), so the box can't pass flags to uv.
_REQUIREMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?((==|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!_-]+(,(==|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!_-]+)*)?$")


def install_packages(specs: list[str]) -> dict[str, Any]:
    """Install packages into the notebook environment in the background (progress via environment_status)."""
    _check_enabled()
    if _gateway():
        from . import server_mode

        if server_mode.pip_settings()[0] == "off":
            raise server_mode.FeatureOff(server_mode.PIP_OFF)
    elif _shared_environment():
        from . import server_mode

        raise server_mode.FeatureOff("On this server the notebook environment is shared by every user: packages are "
                              "installed by the Studio admin (in the image), not from a notebook.")
    specs =[x.strip() for x in specs if x.strip()]
    if not specs:
        raise ValueError("Name at least one package.")
    bad = [x for x in specs if not _REQUIREMENT.match(x)]
    if bad:
        raise ValueError(f"Not a package name: {', '.join(bad)} (use names like pandas, plotly==5.24 or scikit-learn>=1.5).")
    if not _gateway() and not kernel_python():
        raise LookupError("The notebook Python environment isn't installed yet.")
    with _setup_lock:
        if _setup["state"] == "installing":
            raise ValueError("Another install is still running.")
        _setup.update(state="installing", log=["Starting…"], started=time.time())
    threading.Thread(target=_install_gateway if _gateway() else _install, args=(specs,), daemon=True).start()
    return environment_status()


_LIST_SCRIPT = r"""
import json, importlib.metadata as md
out = {}
for d in md.distributions():
    name = d.metadata.get("Name")
    if name and name.lower() not in out:
        out[name.lower()] = {"name": name, "version": d.version, "summary": (d.metadata.get("Summary") or "")[:200]}
print(json.dumps(sorted(out.values(), key=lambda p: p["name"].lower())))
"""


def list_packages() -> list[dict[str, str]]:
    """Installed distributions in the notebook environment: name, version, summary."""
    core = {p.lower().replace("_", "-") for p in PACKAGES}
    if _gateway():
        _check_enabled()
        from . import notebook_gateway

        pkgs = notebook_gateway.list_packages(_LIST_SCRIPT)
        for p in pkgs:
            p["core"] = p["name"].lower().replace("_", "-") in core
        return pkgs
    py = kernel_python()
    if not py:
        raise LookupError("The notebook Python environment isn't installed yet.")
    proc = subprocess.run([str(py), "-c", _LIST_SCRIPT], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60, creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError(f"Couldn't list packages: {proc.stderr.strip()[-300:]}")
    pkgs = json.loads(proc.stdout)
    for p in pkgs:
        p["core"] = p["name"].lower().replace("_", "-") in core
    return pkgs


def _log(line: str) -> None:
    with _setup_lock:
        _setup["log"].append(line.rstrip()[:300])
        del _setup["log"][:-200]


def _install(extra: list[str] | None = None) -> None:
    """Create/complete the environment, or (``extra``) install the user's packages into it."""
    uv = _uv()
    env = _env_dir()
    try:
        if not uv:
            raise RuntimeError("uv isn't on PATH. Install uv, or set SINGLESTORE_MCP_NOTEBOOK_PYTHON to a Python with "
                               + ", ".join(PACKAGES) + ".")
        env.parent.mkdir(parents=True, exist_ok=True)
        py = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if extra:
            target = kernel_python() or py
            steps = [([uv, "pip", "install", "--python", str(target), *extra], "Installing " + " ".join(extra) + "…")]
        else:
            steps = [] if py.exists() else [([uv, "venv", str(env), "--python", PYTHON_VERSION, "--seed"], "Creating the Python environment…")]
            pins = ["-c", str(CONSTRAINTS)] if CONSTRAINTS.exists() else []
            steps.append(([uv, "pip", "install", "--python", str(py), *pins, *PACKAGES], "Installing " + ", ".join(PACKAGES) + "…"))
        for cmd, label in steps:
            _log(label)
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
            assert proc.stdout is not None
            for line in proc.stdout:
                if line.strip():
                    _log(line)
            if proc.wait() != 0:
                raise RuntimeError(f"{label.rstrip('…')} failed (exit code {proc.returncode}).")
        if not extra:
            _stamp().write_text(",".join(PACKAGES), encoding="utf-8")
        _log("Done." + (" Restart the kernel (↻) to use the new packages." if extra else ""))
        with _setup_lock:
            _setup["state"] = "idle"
    except Exception as exc:  # noqa: BLE001 - shown in the app
        _log(f"Error: {exc}")
        with _setup_lock:
            _setup["state"] = "error"


def _install_gateway(specs: list[str]) -> None:
    """The user's packages, installed on the kernel gateway (their own --target folder)."""
    from . import notebook_gateway

    try:
        notebook_gateway.install(specs, _log)
        _log("Done. Restart the kernel to use the new packages.")
        with _setup_lock:
            _setup["state"] = "idle"
    except Exception as exc:  # noqa: BLE001 - shown in the app
        _log(f"Error: {exc}")
        with _setup_lock:
            _setup["state"] = "error"


# ------------------------------------------------------------------ kernels and runs


def _kernel_env(python: Path) -> dict[str, str]:
    """Environment for the kernel: the notebook environment comes first on PATH,
    as if activated, so `!pip install`, `!pip3`, `!python` and `%pip` all use
    the kernel's own Python instead of whatever Python is first on the system PATH."""
    from . import connections

    # SINGLESTORE_* of the active saved connection (conn, %sql, connection_url use them).
    env = connections.apply_env(dict(os.environ))
    active = connections.active()
    if active and active.auth != "password" and not active.builtin:
        # Tokens expire (Entra ID: about an hour); the kernel asks the server's Python for a fresh one.
        env["SINGLESTORE_MCP_TOKEN_CMD"] = json.dumps([sys.executable, "-m", "singlestore_mcp.connections", "token", active.name])
    else:
        env.pop("SINGLESTORE_MCP_TOKEN_CMD", None)
    # SAS cells: the SAS Viya address and compute context, and a command that prints a fresh Viya token.
    from . import sas_viya

    for key in [k for k in env if k.startswith("SINGLESTORE_MCP_SAS_")]:
        env.pop(key)
    env.update(sas_viya.kernel_env())
    if _shared_environment():
        _server_kernel_env(env, active)
    scripts = python.parent
    env_root = scripts.parent
    env["PATH"] = str(scripts) + os.pathsep + env.get("PATH", "")
    if (env_root / "pyvenv.cfg").exists():
        env["VIRTUAL_ENV"] = str(env_root)
    env.pop("PYTHONHOME", None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    # Hugging Face's cache falls back to copies without symlinks on Windows
    # (no Developer Mode); it works, so the warning is only noise.
    env.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    # Hugging Face's newer "Xet" downloads stall on some corporate networks
    # (proxies / TLS inspection); plain HTTPS downloads work everywhere.
    env.setdefault("HF_HUB_DISABLE_XET", "1")
    return env


# Never into a kernel on the server: the user's code runs there.
_SERVER_SECRET_ENV = ("SINGLESTORE_MCP_SECRET_KEY", "SINGLESTORE_STUDIO_TOKEN", "ANTHROPIC_API_KEY")
_SERVER_SECRET_PREFIXES = ("ANTHROPIC_FOUNDRY_", "STUDIO_")


def _server_kernel_env(env: dict[str, str], active: Any) -> None:
    """Server mode (STUDIO_NOTEBOOKS=local): fresh tokens come from this Studio's own token service (the user's own
    connections only; the secrets file's key stays in the Studio), and nothing of the server's goes in."""
    from . import kernel_tokens

    for key in [k for k in env if k in _SERVER_SECRET_ENV or k.startswith(_SERVER_SECRET_PREFIXES)]:
        env.pop(key)
    env[kernel_tokens.ENV] = kernel_tokens.start()
    if env.get("SINGLESTORE_MCP_TOKEN_CMD") and active is not None:
        env["SINGLESTORE_MCP_TOKEN_CMD"] = json.dumps(kernel_tokens.command("s2", active.name))
    if env.get("SINGLESTORE_MCP_SAS_TOKEN_CMD"):
        env["SINGLESTORE_MCP_SAS_TOKEN_CMD"] = json.dumps(kernel_tokens.command("sas", env.get("SINGLESTORE_MCP_SAS_CONNECTION", "")))


def _gateway_prelude() -> str:
    """Gateway kernels: the active connections' settings (no secrets) and token commands via the hub's relay."""
    from . import connections, notebook_gateway, sas_viya

    env = connections.apply_env({})
    env.update(sas_viya.kernel_env())
    active = connections.active()
    s2 = active.name if active is not None and not active.builtin else None
    return notebook_gateway.prelude(notebook_gateway.kernel_settings(env), "__RELAY__", s2,
                                    env.get("SINGLESTORE_MCP_SAS_CONNECTION") or None)


def _kernel_cwd() -> str | None:
    """Where a kernel starts: on the server the user's own folder (My files); on a laptop as before."""
    return str(Path.home()) if _shared_environment() else None


class _Run:
    def __init__(self, run_id: str, kernel: "_Kernel") -> None:
        self.id = run_id
        self.kernel = kernel
        self.outputs: list[dict[str, Any]] = []
        self.cleared = 0  # bumps when the cell cleared its output (clear_output)
        self.done = False
        self.status: str | None = None
        self.execution_count: int | None = None
        self.started = time.time()


class _Kernel:
    def __init__(self, notebook_id: str, python: Path) -> None:
        self.notebook_id = notebook_id
        self.ready = threading.Event()
        self.error: str | None = None
        self.last_used = time.time()
        self.busy_runs: set[str] = set()
        self.proc = subprocess.Popen(
            [str(python), str(_BRIDGE)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW, env=_kernel_env(python),
            cwd=_kernel_cwd(),
        )
        self.stderr: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=lambda: self.stderr.extend(self.proc.stderr or []), daemon=True).start()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def send(self, msg: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            _dispatch(self, msg)
        _ended(self)  # bridge ended

    def close(self) -> None:
        try:
            self.send({"op": "shutdown"})
            self.proc.stdin and self.proc.stdin.close()
        except OSError:
            pass

        def reap() -> None:
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

        threading.Thread(target=reap, daemon=True).start()


def _dispatch(k: Any, msg: dict[str, Any]) -> None:
    """One bridge event (local bridge or gateway kernel) into the kernel's state and its runs."""
    event = msg.get("event")
    if event == "ready":
        k.ready.set()
    elif event == "error" and "id" not in msg:
        k.error = msg.get("message")
        k.ready.set()
    elif event == "restarted":
        k.error = None
    run = _runs.get(msg.get("id", ""))
    if not run:
        return
    with _lock:
        if event == "output":
            run.outputs.append(msg["output"])
        elif event == "clear":
            run.outputs.clear()
            run.cleared += 1
        elif event == "done":
            run.done, run.status, run.execution_count = True, msg.get("status"), msg.get("execution_count")
            k.busy_runs.discard(run.id)
            k.last_used = time.time()


def _ended(k: Any) -> None:
    """The kernel ended: finish anything still waiting."""
    with _lock:
        for rid in list(k.busy_runs):
            run = _runs.get(rid)
            if run and not run.done:
                detail = "".join(k.stderr).strip()[-400:]
                run.outputs.append({"output_type": "error", "ename": "KernelDied",
                                    "evalue": "The Python kernel stopped." + (f" {detail}" if detail else ""), "traceback": []})
                run.done, run.status = True, "error"
        k.busy_runs.clear()
    k.ready.set()


def _max_kernels() -> int:
    if _gateway():
        from . import server_mode

        return max(1, int((server_mode.gateway() or {}).get("max_kernels") or _MAX_KERNELS))
    return _MAX_KERNELS


def _new_kernel(notebook_id: str, python: Path | None) -> Any:
    if _gateway():
        from . import notebook_gateway

        return notebook_gateway.GatewayKernel(notebook_id, _dispatch, _ended, code_before=_gateway_prelude())
    assert python is not None
    return _Kernel(notebook_id, python)


_kernels: dict[str, Any] = {}
_runs: dict[str, _Run] = {}
_lock = threading.Lock()
_ids = itertools.count(1)
_reaper_started = False


def _kernel_for(notebook_id: str) -> Any:
    _check_enabled()
    python = None if _gateway() else kernel_python()
    if not python and not _gateway():
        raise LookupError("The notebook Python environment isn't installed yet.")
    with _lock:
        k = _kernels.get(notebook_id)
        if k and k.alive():
            return k
        if k:
            k.close()
        idle = sorted((x for x in _kernels.values() if not x.busy_runs), key=lambda x: x.last_used)
        while len(_kernels) >= _max_kernels() and idle:
            old = idle.pop(0)
            old.close()
            _kernels.pop(old.notebook_id, None)
        k = _new_kernel(notebook_id, python)
        _kernels[notebook_id] = k
        _start_reaper()
        return k


def _start_reaper() -> None:
    global _reaper_started
    if _reaper_started:
        return
    _reaper_started = True

    def reap() -> None:
        while True:
            time.sleep(60)
            with _lock:
                for nid, k in list(_kernels.items()):
                    if not k.alive() or (not k.busy_runs and time.time() - k.last_used > _IDLE_SECONDS):
                        k.close()
                        _kernels.pop(nid, None)
                old = sorted(_runs.values(), key=lambda r: r.started)[:-_MAX_RUNS]
                for r in old:
                    if r.done:
                        _runs.pop(r.id, None)

    threading.Thread(target=reap, daemon=True).start()


def start(notebook_id: str) -> dict[str, Any]:
    """Start the notebook's kernel without running anything (so the first cell is quick)."""
    k = _kernel_for(notebook_id)
    k.last_used = time.time()
    return kernel_state(notebook_id)


def kernel_state(notebook_id: str) -> dict[str, Any]:
    with _lock:
        k = _kernels.get(notebook_id)
    if not k:
        return {"state": "stopped"}
    if not k.alive():
        return {"state": "dead", "error": k.error or "".join(k.stderr).strip()[-400:]}
    if k.error:
        return {"state": "error", "error": k.error}
    if not k.ready.is_set():
        return {"state": "starting"}
    return {"state": "busy" if k.busy_runs else "idle"}


def execute(notebook_id: str, code: str, database: str | None = None) -> str:
    k = _kernel_for(notebook_id)
    # %sql / %%sql magics default to the notebook's database.
    try:
        k.send({"op": "execute", "silent": True, "code": f"_s2_set_database({database!r})"})
    except OSError:
        pass
    run_id = f"r{next(_ids)}"
    run = _Run(run_id, k)
    with _lock:
        _runs[run_id] = run
        k.busy_runs.add(run_id)
        k.last_used = time.time()
    try:
        k.send({"id": run_id, "op": "execute", "code": code})
    except OSError as exc:
        with _lock:
            run.outputs.append({"output_type": "error", "ename": "KernelDied", "evalue": str(exc), "traceback": []})
            run.done, run.status = True, "error"
            k.busy_runs.discard(run_id)
    return run_id


def poll(run_id: str, after: int = 0, cleared: int = 0) -> dict[str, Any]:
    with _lock:
        run = _runs.get(run_id)
        if not run:
            raise LookupError(f"Unknown run {run_id!r} (the server may have restarted).")
        reset = run.cleared != cleared
        outputs = run.outputs[0 if reset else after:]
        return {
            "run_id": run_id,
            "outputs": outputs,
            "reset": reset,
            "count": len(run.outputs),
            "cleared": run.cleared,
            "done": run.done,
            "status": run.status,
            "execution_count": run.execution_count,
            "seconds": round(time.time() - run.started, 1),
        }


def interrupt(notebook_id: str) -> bool:
    with _lock:
        k = _kernels.get(notebook_id)
    if not k or not k.alive():
        return False
    k.send({"op": "interrupt"})
    return True


def restart(notebook_id: str) -> dict[str, Any]:
    with _lock:
        k = _kernels.get(notebook_id)
    if k and k.alive():
        k.send({"op": "restart"})
        return {"state": "restarting"}
    return start(notebook_id)


def shutdown(notebook_id: str) -> bool:
    with _lock:
        k = _kernels.pop(notebook_id, None)
    if k:
        k.close()
    return bool(k)


def close_all() -> None:
    with _lock:
        kernels = list(_kernels.values())
        _kernels.clear()
    for k in kernels:
        k.close()


import atexit  # noqa: E402

atexit.register(close_all)

if __name__ == "__main__":  # pragma: no cover
    # No argument: show the notebook environment's status. "setup": create it now, with progress
    # (the installer's -Notebook option; the app's Install button does the same in the background).
    if sys.argv[1:] != ["setup"]:
        print(json.dumps(environment_status(), indent=2))
        sys.exit(0)
    if kernel_python() and not _missing_packages():
        print("The notebook environment is already installed:", kernel_python())
        sys.exit(0)
    _log = lambda line: print(line.rstrip()[:300], flush=True)  # noqa: E731 - print progress instead of keeping it
    _install()
    sys.exit(0 if kernel_python() else 1)
