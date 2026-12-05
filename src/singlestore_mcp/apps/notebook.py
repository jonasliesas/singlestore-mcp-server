"""Notebook app: SQL and Python cells on a Jupyter kernel, saved as .ipynb.

SAS cells and "Python in SAS" cells don't use the kernel: they run in the Workspace's SAS Compute session of the
active SAS Viya connection (``singlestore_mcp.sas_cell`` / ``singlestore_mcp.sas_python``: PROC PYTHON; the SQL
Editor's SAS runs' session, queue, pre-warm and Stop), so WORK tables and macro variables are shared between them
and the SQL Editor, and they also work where local kernels are off (server mode). They're saved as ``%%sas`` /
``%%sas_python`` cells.

SQL cells run in the notebook's kernel (``_s2_sql`` in notebook_bridge's
startup code), so each result becomes a pandas DataFrame (``df`` or a named
variable) that Python cells can use. Python cells run as-is. Statements that
change data or schema ask for confirmation first, like the SQL Editor.

Files are standard Jupyter notebooks in the SQL folder (or on SAS Viya by a sas-content:// or sas-server://
ref, see singlestore_mcp.viya_files); SQL cells are stored
as ``%%sql`` cells (``%%sql name <<`` when the result is named), the
convention SingleStore Notebooks and Jupyter use.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from mcp.types import CallToolResult, ToolAnnotations

from .. import assistant, fileio, notebook_kernel, sas_cell, sas_python, sas_rest, sas_runs, sas_viya, server_mode, viya_files
from ..notebook_bridge import split_statements
from ._core import APP_ONLY, CONTROLS_JOB, STARTS_JOB, apps, register_app, tool_result, with_browser_link
from .query_grid import ReadOnlyViolation, check_read_only
from .sql_editor import _relative, _sql_path, deliver_reply, sql_dir

URI = "ui://singlestore/notebook.html"
READ_ONLY = ToolAnnotations(readOnlyHint=True)
RUNS_CODE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
_SUFFIX = ".ipynb"
_MAX_FILE_BYTES = 20_000_000
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

register_app(URI, "notebook.html", name="Notebook", description="SQL and Python notebook on a Jupyter kernel", external_images=True)


@apps.tool(resource_uri=URI, title="SingleStore Notebook", annotations=READ_ONLY)
def notebook(name: str | None = None, database: str | None = None) -> CallToolResult:
    """Open a SingleStore notebook: SQL and Python cells on a Jupyter kernel.

    SQL cell results become pandas DataFrames for the Python cells; Python has
    pandas, matplotlib and `conn` (a SingleStore connection). Notebooks are
    .ipynb files in the user's SQL folder. It's also the Notebook view of the
    SingleStore Workspace (sql_editor with view="notebook").

    The result includes ``browser_url``: post it as a clickable link under the app.

    Args:
        name: Notebook file to open (e.g. "sales.ipynb", or a SAS Viya ref "sas-content://<connection>/<path>");
            omit for a new notebook.
        database: Database for SQL cells (case-sensitive).
    """
    kernels = server_mode.notebooks_enabled()
    env = notebook_kernel.environment_status() if kernels else {"state": "off", "packages": [], "log": []}
    data: dict[str, Any] = {"name": name, "database": database, "environment": env, "features": server_mode.features()}
    summary = f"Notebook opened{f' ({name})' if name else ''}{f' on database {database}' if database else ''}."
    if not kernels:
        summary += " Local kernels are off here: only SAS, Python in SAS and text cells run."
    elif data["environment"]["state"] != "ready":
        summary += " The notebook Python environment isn't installed yet; the app offers to install it."
    summary = with_browser_link(summary, data, "notebook", {"name": name, "database": database})
    return tool_result(summary, data)


# ------------------------------------------------------------------ environment and kernel


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def notebook_environment() -> CallToolResult:
    """Status of the notebook Python environment (and install progress)."""
    st = notebook_kernel.environment_status()
    return tool_result(st["state"], st)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
def notebook_environment_install() -> CallToolResult:
    """Create the notebook Python environment (ipykernel, pandas, matplotlib, singlestoredb) with uv."""
    st = notebook_kernel.setup()
    return tool_result(st["state"], st)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def notebook_packages() -> CallToolResult:
    """Packages installed in the notebook Python environment (name, version, summary, core)."""
    pkgs = notebook_kernel.list_packages()
    return tool_result(f"{len(pkgs)} package(s)", {"packages": pkgs, "python": str(notebook_kernel.kernel_python())})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
def notebook_packages_install(packages: str) -> CallToolResult:
    """Install packages (space-separated names with optional version pins) into the notebook environment."""
    st = notebook_kernel.install_packages(packages.split())
    return tool_result(st["state"], st)


# Starts a process, so not read-only; a repeat finds the same kernel (safe to re-send after a reconnect).
@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                                                              idempotentHint=True))
def notebook_kernel_start(notebook_id: str) -> CallToolResult:
    """Start the notebook's Python kernel ahead of the first cell (no code runs)."""
    st = notebook_kernel.start(notebook_id)
    return tool_result(st["state"], st)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def notebook_kernel_state(notebook_id: str) -> CallToolResult:
    """The notebook kernel's state: stopped, starting, idle, busy, error or dead."""
    st = notebook_kernel.kernel_state(notebook_id)
    return tool_result(st["state"], st)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
def notebook_kernel_control(notebook_id: str, action: str) -> CallToolResult:
    """Interrupt, restart or shut down the notebook's kernel (action: interrupt | restart | shutdown)."""
    if action == "interrupt":
        data = {"interrupted": notebook_kernel.interrupt(notebook_id)}
    elif action == "restart":
        data = notebook_kernel.restart(notebook_id)
    elif action == "shutdown":
        data = {"stopped": notebook_kernel.shutdown(notebook_id)}
    else:
        raise ValueError("action must be interrupt, restart or shutdown")
    return tool_result(action, data)


# ------------------------------------------------------------------ running cells


def sql_cell_code(sql: str, database: str | None, name: str | None) -> str:
    return f"_s2_sql({sql!r}, database={database!r}, name={name!r})"


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=RUNS_CODE)
def notebook_run(
    notebook_id: str,
    cell_type: str,
    source: str,
    database: str | None = None,
    name: str | None = None,
    confirmed: bool = False,
) -> CallToolResult:
    """Run one notebook cell in its kernel; returns a run id to poll with notebook_poll.

    cell_type "sql": a SingleStore statement whose result becomes a DataFrame
    (``df``, and ``name`` if given). Statements that change data or schema
    come back with ``needs_confirmation`` unless ``confirmed``.
    cell_type "python": Python code, run as-is.
    cell_type "sas": SAS code through saspy in the kernel's own SAS session (kept for older callers; the app runs
    SAS cells with notebook_sas_cell in the Workspace's SAS session).
    """
    if cell_type == "sql":
        sql = source.strip()
        if not sql:
            raise ValueError("The SQL cell is empty.")
        if name and not _NAME_RE.match(name):
            raise ValueError(f"{name!r} isn't a valid Python variable name.")
        if not confirmed:
            statements = split_statements(sql)
            for stmt in statements:
                try:
                    check_read_only(stmt)
                except ReadOnlyViolation as exc:
                    reason = str(exc).split(": ", 1)[-1].split(". Use run_sql")[0]
                    if len(statements) > 1:
                        reason = f"{len(statements)} statements, including {stmt.split(None, 1)[0].upper()}"
                    return tool_result("Needs confirmation", {"needs_confirmation": True, "reason": reason})
        code = sql_cell_code(sql, database, name)
    elif cell_type == "python":
        code = source
    elif cell_type == "sas":
        if not source.strip():
            raise ValueError("The SAS cell is empty.")
        # SAS code (DATA steps, PROCs) in the notebook's SAS Viya session; S2 = its SingleStore database.
        code = f"_s2_sas_cell({source!r}, database={database!r})"
    else:
        raise ValueError("cell_type must be sql, python or sas")
    run_id = notebook_kernel.execute(notebook_id, code, database)
    return tool_result(f"Running ({run_id})", {"run_id": run_id})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def notebook_poll(run_id: str, after: int = 0, cleared: int = 0) -> CallToolResult:
    """New output of a running (or finished) cell since output index ``after``."""
    data = notebook_kernel.poll(run_id, after, cleared)
    return tool_result("done" if data["done"] else "running", data)


# ------------------------------------------------------------------ Python in SAS (PROC PYTHON in SAS Compute)


def _pysas_answer(run: sas_runs.Run, wait_ms: int | None) -> CallToolResult:
    """The cell's outputs once the run is done within ``wait_ms``, else its status (queued / running, what it waits
    for, whether Python still has to start in the session, stopping / cancel_failed after Stop). For a Python in
    SAS cell or a SAS cell (``run.source["kind"]``)."""
    sas_kind = run.source.get("kind") == "sas"
    run.done.wait(None if wait_ms is None else max(0, int(wait_ms)) / 1000)
    seconds = round(((run.ended or time.time()) - run.created), 1)
    if not run.done.is_set():
        info = {**run.info(), "seconds": seconds, "python_started": True if sas_kind else bool(run.source.get("python_started")),
                "kind": "sas" if sas_kind else "sas_python"}
        w = info.get("waiting_for") or {}
        text = ("Waiting for the SAS session to start" if w.get("warming") else
                f"Waiting for the SAS run in {w['tab']}" if w.get("tab") else
                "Waiting for the SAS session" if run.state == "queued" else "Running in SAS Compute")
        return tool_result(text, info)
    base = {"run_id": run.id, "running": False, "done": True, "connection": run.conn, "seconds": seconds}
    if run.error is not None:
        msg = str(run.error) or type(run.error).__name__
        outs = [{"output_type": "error", "ename": "SAS" if isinstance(run.error, sas_rest.SasError) else type(run.error).__name__,
                 "evalue": msg, "traceback": []}]
        return tool_result(f"Error: {msg}", {**base, "status": "error", "outputs": outs})
    res = run.result or {}
    if sas_kind:
        if res.get("stopped") and "library" not in res:  # stopped before it reached SAS (sas_runs' own result)
            outs = [{"output_type": "stream", "name": "stderr", "text": f"{res.get('note') or 'Stopped.'}\n"}]
            return tool_result("Stopped", {**base, "status": "aborted", "outputs": outs})
        status = "aborted" if res.get("stopped") else "ok" if res.get("ok") else "error"
        text = {"ok": "Ran in SAS Compute", "aborted": "Stopped", "error": "Error"}[status]
        if res.get("first_error"):
            text += f": {res['first_error']}"[:300]
        return tool_result(text, {**base, "status": status, "outputs": sas_cell.outputs(res), "kind": "sas"})
    if res.get("stopped") and "stdout" not in res:  # stopped before it reached SAS (sas_runs' own result)
        outs = [{"output_type": "stream", "name": "stderr", "text": f"{res.get('note') or 'Stopped.'}\n"}]
        return tool_result("Stopped", {**base, "status": "aborted", "outputs": outs})
    status = "aborted" if res.get("stopped") else "ok" if res.get("ok") else "error"
    data = {**base, "status": status, "outputs": sas_python.outputs(res), "python": res.get("python")}
    text = {"ok": "Ran in SAS Compute", "aborted": "Stopped", "error": "Error"}[status]
    if res.get("error"):
        text += f": {res['error']['ename']}: {res['error']['evalue']}"[:300]
    elif res.get("sas_errors"):
        text += f": {res['sas_errors'][0]}"[:300]
    return tool_result(text, data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=RUNS_CODE)
def notebook_sas_python(source: str, notebook_id: str | None = None, run_id: str | None = None,
                        connection: str | None = None, wait_ms: int | None = None) -> CallToolResult:
    """Run a "Python in SAS" cell: the code as PROC PYTHON in the Workspace's SAS Compute session of the SAS Viya
    connection (default: the active one) - the SQL Editor's session, queue, pre-warm and Stop (sas_stop), so
    Python variables persist between cells and WORK tables are the session's; Restart SAS session
    (sas_session_reset) clears both. Doesn't need a local kernel. Code containing "endsubmit" is refused.

    ``run_id`` (chosen by the app, so Stop works at once) names the run; ``wait_ms``: how long to wait for the
    result (default: until done); a run still going answers ``running`` (``python_started`` false: Python
    still has to start in the session, ~8 s) and the app asks again with notebook_sas_python_status. Done:
    ``outputs`` (nbformat: stdout, the SAS log / ODS output, a Python exception) and ``status`` ok / error /
    aborted."""
    sas_python.prepare(source)  # refuse an empty cell / endsubmit before anything starts
    if connection:
        sas_viya.settings(connection)  # LookupError for an unknown connection
    compute, _ = sas_rest.sessions(connection)
    source_info = {"tab": "Notebook (Python in SAS)", "tab_id": notebook_id,
                   "python_started": sas_python.python_started(compute)}

    def work(run: sas_runs.Run) -> dict[str, Any]:
        c, _ = sas_rest.sessions(run.conn)
        return sas_python.run(c, source, ctl=run)

    run = sas_runs.start(run_id, connection, "compute", source_info, source, work)
    return _pysas_answer(run, wait_ms)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=RUNS_CODE)
def notebook_sas_cell(source: str, notebook_id: str | None = None, run_id: str | None = None,
                      connection: str | None = None, wait_ms: int | None = None, database: str | None = None) -> CallToolResult:
    """Run a SAS cell (DATA steps, PROCs, macro code) in the Workspace's SAS Compute session of the SAS Viya
    connection (default: the active one) - the session, queue, pre-warm and Stop (sas_stop) of the SQL Editor's SAS
    runs and the Python in SAS cells, so WORK tables and macro variables are shared with them; Restart SAS session
    (sas_session_reset) clears them. Doesn't need a local kernel. The automatic SingleStore library (S2) is the
    session's (the active SingleStore connection's database); ``database``: the notebook's, only named in the note.

    ``run_id`` / ``wait_ms`` / ``running`` as notebook_sas_python (ask again with notebook_sas_python_status). Done:
    ``outputs`` (the notebook's SAS output: error / warning counts, ODS output, the log) and ``status`` ok / error /
    aborted."""
    sas_cell.prepare(source)  # refuse an empty cell before anything starts
    if connection:
        sas_viya.settings(connection)  # LookupError for an unknown connection
    source_info = {"tab": "Notebook (SAS)", "tab_id": notebook_id, "kind": "sas"}

    def work(run: sas_runs.Run) -> dict[str, Any]:
        c, _ = sas_rest.sessions(run.conn)
        return sas_cell.run(c, source, ctl=run, database=database)

    run = sas_runs.start(run_id, connection, "compute", source_info, source, work)
    return _pysas_answer(run, wait_ms)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def notebook_sas_python_status(run_id: str, wait_ms: int = 0) -> CallToolResult:
    """A running Python in SAS cell (notebook_sas_python) or SAS cell (notebook_sas_cell): its outputs once done
    (waits up to ``wait_ms``, at most 25 s), else its status."""
    return _pysas_answer(sas_runs.get(run_id), min(max(0, int(wait_ms)), 25_000))


# ------------------------------------------------------------------ files


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def notebook_files() -> CallToolResult:
    """The .ipynb notebooks in the SQL folder, newest first."""
    root = sql_dir()
    files = []
    if root.is_dir():
        for path in root.rglob(f"*{_SUFFIX}"):
            if path.is_file() and ".ipynb_checkpoints" not in path.parts:
                st = path.stat()
                files.append({"name": _relative(path.resolve()), "size": st.st_size, "modified": round(st.st_mtime)})
    files.sort(key=lambda f: f["modified"], reverse=True)
    return tool_result(f"{len(files)} notebook(s)", {"folder": str(root), "files": files[:500]})


def _parse_notebook(text: str, label: str) -> dict[str, Any]:
    try:
        nb = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{label} isn't a valid notebook: {exc}") from exc
    if not isinstance(nb, dict) or not isinstance(nb.get("cells"), list):
        raise ValueError(f"{label} isn't a Jupyter notebook.")
    return nb


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def notebook_open(name: str) -> CallToolResult:
    """Read one .ipynb notebook from the SQL folder, or from SAS Viya by its ref (``sas-content://<connection>/…``
    or ``sas-server://…``, see viya_files_browse with kind="notebook"); a Viya notebook's ``version`` (ETag) is
    what notebook_save checks before overwriting."""
    if viya_files.is_ref(name):
        res = viya_files.read(name)
        nb = _parse_notebook(res["text"], res["display"])
        return tool_result(f"Opened {res['display']}", {
            "name": res["name"], "path": res["ref"], "notebook": nb, "folder": None, "version": res["version"],
            "location": res["location"], "connection": res["connection"], "display": res["display"]})
    path = _sql_path(name, _SUFFIX)
    if not path.is_file():
        raise LookupError(f"{_relative(path)} doesn't exist in {sql_dir()}.")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError(f"{_relative(path)} is larger than {_MAX_FILE_BYTES // 1_000_000} MB.")
    try:
        nb = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise ValueError(f"{_relative(path)} isn't a valid notebook: {exc}") from exc
    if not isinstance(nb, dict) or not isinstance(nb.get("cells"), list):
        raise ValueError(f"{_relative(path)} isn't a Jupyter notebook.")
    return tool_result(f"Opened {_relative(path)}", {"name": _relative(path), "path": str(path), "notebook": nb, "folder": str(sql_dir())})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
def notebook_save(name: str, notebook: dict[str, Any], overwrite: bool = False, expected_version: str | None = None,
                  use_active: bool = False) -> CallToolResult:
    """Save a notebook (nbformat 4 JSON) as a .ipynb file in the SQL folder, or on SAS Viya by its ref.

    SAS Viya (``name`` a ``sas-content://`` / ``sas-server://`` ref; SAS Content stores it as
    ``application/x-ipynb+json``): ``expected_version`` is the version the notebook opened; a newer one on Viya
    answers ``conflict`` (nothing written), an existing file on Save as ``exists``, a ref of another connection
    ``connection_mismatch`` (``use_active`` saves it to the same path on the active connection) - as the SQL
    Editor's Save does.
    """
    if not isinstance(notebook.get("cells"), list):
        raise ValueError("Not a notebook: missing cells.")
    text = json.dumps(notebook, indent=1, ensure_ascii=False) + "\n"
    if viya_files.is_ref(name):
        if not name.lower().endswith(_SUFFIX):
            name += _SUFFIX
        res = viya_files.write(name, text, expected=expected_version, overwrite=overwrite, use_active=use_active,
                               suffix=_SUFFIX)
        if res.get("saved"):
            return tool_result(f"Saved {res['display']}", {**res, "path": res["ref"], "folder": None, "exists": False})
        what = ("is on another SAS Viya connection" if res.get("connection_mismatch")
                else "changed on SAS Viya since it was opened" if res.get("conflict") else "already exists")
        return tool_result(f"{name} {what}; nothing saved.", {**res, "path": res.get("ref", name)})
    path = _sql_path(name, _SUFFIX)
    if len(text.encode("utf-8")) > _MAX_FILE_BYTES:
        raise ValueError(f"The notebook is larger than {_MAX_FILE_BYTES // 1_000_000} MB (large outputs or images?).")
    if path.exists() and not overwrite:
        return tool_result(f"{_relative(path)} already exists.", {"name": _relative(path), "exists": True, "saved": False})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    fileio.replace(tmp, path)
    return tool_result(f"Saved {_relative(path)}", {"name": _relative(path), "path": str(path), "saved": True, "exists": False, "folder": str(sql_dir())})


# ------------------------------------------------------------------ assistant


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=STARTS_JOB)
def notebook_ask(notebook_id: str, question: str, context: str = "", profile: str | None = None) -> CallToolResult:
    """Ask the in-app assistant about the notebook; the reply arrives in the notebook's inbox (sql_editor_inbox)."""
    if not notebook_id.strip() or not question.strip():
        raise ValueError("notebook_id and question are required")
    prompt = f"{context.strip()[:12000]}\n\nQuestion: {question.strip()}" if context.strip() else f"Question: {question.strip()}"
    started = assistant.ask(notebook_id, prompt, deliver_reply, profile, kind="notebook")
    return tool_result("Claude is answering in the notebook.", {"started": True, "already_running": not started})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=CONTROLS_JOB)
def notebook_assistant_warm(notebook_id: str, profile: str | None = None) -> CallToolResult:
    """Start the notebook's assistant process ahead of the first question (no model call)."""
    return tool_result("ok", {"warm": assistant.warm(notebook_id, profile, kind="notebook")})
