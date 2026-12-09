"""In-app Claude for the chat panels (SQL Editor, Notebook, Workload), via headless Claude Code.

The SQL Editor can answer questions without going through the Claude chat:
this module keeps one Claude Code process per editor running in print mode
with streaming input (``claude -p --input-format stream-json``), using the
user's own Claude login, and drops each answer into the editor's inbox (the
same one ``sql_editor_reply`` uses).

The headless session gets no built-in tools (no shell, no file access) and
one MCP server: this package started with ``--serve-readonly``, which offers
only schema lookups and read-only queries (the Query Grid's read-only guard).
Each editor keeps one Claude session, so follow-up questions have context.

The account and model are Studio's one LLM setup (``claude_accounts``: Settings -> Assistant -> Claude account,
the PC's claude_accounts.json), shared with the Chat view.

Settings (environment variables, all optional):
  SINGLESTORE_MCP_CLAUDE            path to the claude executable (or a JSON list: a command and its arguments)
  SINGLESTORE_MCP_ASSISTANT_MODEL   model for the "balanced" profile (default sonnet)
  SINGLESTORE_MCP_ASSISTANT_EFFORT  effort for the "balanced" profile (default medium)
  SINGLESTORE_MCP_ASSISTANT_TIMEOUT seconds before an answer is abandoned (default 300)
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable

from . import connections as _connections
from . import sas_guide
from .paths import data_dir

READONLY_SERVER = "singlestore_ro"
SKILL_FILE = Path(__file__).parent / "skills" / "singlestore-sql" / "SKILL.md"
# Speed/quality profiles the editor offers: (model, effort).
PROFILES = {
    "fast": ("haiku", None),
    "balanced": (None, None),  # filled from the environment below
    "thorough": ("opus", "high"),
}
DEFAULT_PROFILE = "balanced"
_MAX_CONCURRENT = 3
_SYSTEM_PROMPT = """\
You are the assistant inside the SQL Editor of a SingleStore MCP app. The user \
types questions in the editor's chat panel; your reply is shown there as plain \
text, and every ```sql fenced block gets "Replace editor", "Insert at cursor" \
and "Copy" buttons. The user is working in a SQL editor, so the SQL is the \
main deliverable:
- Every answer must include the SQL behind it in a ```sql block, ready to run \
in the editor - also when you computed the answer yourself with read_query: \
then give the query (combined into one statement where reasonable) that \
produces what you report, so the user can run it and see the result.
- Put each SQL statement in its own ```sql block (fence tag exactly `sql`); \
write SQL keywords in UPPERCASE. Don't fence anything that isn't SQL.
- Keep the prose short: a few sentences or "- " bullets. The panel only \
renders plain text, **bold**, `inline code` and ```sql blocks, so never use \
Markdown tables or headings.
- Write SingleStore SQL (MySQL-compatible, with SingleStore extensions). \
Database and table names are case-sensitive.
- Unless the question says the editor tab runs SAS (PROC SQL, FedSQL or FedSQL \
in CAS): then every SQL block is in that dialect - never SingleStore SQL - and \
follows the SAS guide that comes with the question (the latest guide wins when \
the tab's language changes). The editor wraps the SQL itself, so give bare \
statements; a whole SAS program (proc …; … quit;) only when the user asks for \
SAS code or the task needs one.
- You can inspect the database with the singlestore_ro tools: list_databases, \
list_tables, describe_table and read_query (read-only statements only). Check \
table and column names before using them, and test the SQL you suggest when \
that is cheap. Tables can be very large: prefer aggregates, LIMIT and \
information_schema metadata over scanning full tables more than once.
- You cannot change data or schema yourself. If the user wants a change, give \
the statement in a ```sql block for them to review and run."""


# ------------------------------------------------------------------ claude CLI


def find_claude() -> str | None:
    """Path of the Claude Code executable, or None if it isn't installed (or the assistants are off: server mode)."""
    from . import server_mode

    if not server_mode.assistant_enabled():
        return None
    configured = os.environ.get("SINGLESTORE_MCP_CLAUDE")
    if configured:
        if configured.lstrip().startswith("["):  # a command with its arguments (claude_accounts.cli_command)
            return configured
        return configured if Path(configured).exists() else None
    found = shutil.which("claude")
    if not found:
        return None
    # The npm install puts a claude.cmd wrapper on PATH; call the native
    # binary behind it so arguments don't go through cmd.exe quoting.
    path = Path(found)
    if path.suffix.lower() in (".cmd", ".bat", ".ps1", ""):
        native = path.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if native.exists():
            return str(native)
    return found


def _workdir() -> Path:
    # A neutral folder, so the assistant doesn't pick up a project's CLAUDE.md;
    # Claude Code keeps the editor sessions under this folder's project entry.
    return data_dir("assistant")


def _mcp_config(workdir: Path) -> Path:
    config = {
        "mcpServers": {
            READONLY_SERVER: {
                "command": sys.executable,
                "args": ["-m", "singlestore_mcp.assistant", "--serve-readonly"],
            }
        }
    }
    path = workdir / "mcp-readonly.json"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return path


def _profile(name: str | None, account: str | None = None) -> tuple[str | None, str | None]:
    """(model, effort) of a profile on the account (Settings -> Assistant; the SINGLESTORE_MCP_ASSISTANT_* variables
    win): balanced - the Settings model and effort; fast / thorough - their alias, or the account's own model on a
    model server (Claude's aliases mean nothing there)."""
    from . import claude_accounts as ca

    account = account or ca.chosen_account()
    if name == "balanced" or name not in PROFILES:
        return ca.model_for(account) or None, ca.effort_for(account)
    alias, effort = PROFILES[name]
    return ca.model_for(account, alias) or None, ca.effort_for(account, effort) if effort else None


_NOTEBOOK_PROMPT = """\
You are the assistant inside a SingleStore notebook app. The notebook has \
SQL cells (run against SingleStore; each result becomes the pandas DataFrame \
`df`, or a named variable if the cell sets one) and Python cells (an IPython \
kernel with pandas as pd, matplotlib (inline charts), and `conn`, a \
singlestoredb connection). Your reply is shown in the notebook's chat panel as \
plain text; every ```sql block gets an "Insert SQL cell" button and every \
```python block an "Insert Python cell" button. So:
- Answer with ready-to-run cells: SQL in ```sql blocks (no %%sql line), \
Python in ```python blocks that use `df` / named results, pandas and \
matplotlib. Keep each block to one cell's worth of code.
- Keep the prose short: a few sentences or "- " bullets. The panel only \
renders plain text, **bold**, `inline code` and fenced code blocks, so never \
use Markdown tables or headings.
- Write SingleStore SQL. Database and table names are case-sensitive.
- You can inspect the database with the singlestore_ro tools: list_databases, \
list_tables, describe_table and read_query (read-only statements only). Check \
names before using them and test SQL when that is cheap; tables can be very \
large. You can't run Python yourself; write it carefully.
- You cannot change data or schema yourself; give such statements as SQL \
cells for the user to review and run.
- There are also SAS cells: SAS code (DATA steps, PROCs, PROC SQL) that runs \
in the Workspace's SAS Compute session (the same session as the SQL Editor's \
SAS runs and the Python in SAS cells: WORK tables and macro variables are \
shared with them); put it in ```sas blocks (no %%sas line), which get an \
"Insert SAS cell" button. The libref S2 is the automatic SingleStore library \
(SAS/ACCESS to SingleStore, the active SingleStore connection's database), so \
`set s2.mytable;` reads a table and `data s2.newtable; ... run;` writes one.
- With SAS Viya, let Viya read SingleStore directly: in SAS cells through the \
S2 library (DATA steps, PROC SQL, or other PROCs on s2.tables; SAS/ACCESS pushes \
work such as WHERE clauses and PROC SQL down to SingleStore), and in CAS through \
a SingleStore-backed caslib (SAS Data Connector to SingleStore), not by \
uploading data. Never move SingleStore data through local Python/pandas into \
Viya (no reading it into a DataFrame and then df_to_sas / swat upload): the \
round trip through this machine is slow and unnecessary. In Python, \
sas_session() is the saspy session, cas_session() a swat CAS connection (also \
for DLPy) and sasctl_session() a sasctl session, all signed in with the user's \
Viya sign-in; sas_to_df / df_to_sas exist only for small, local results.
- There are also "Python in SAS" cells: Python that runs on the SAS server as \
PROC PYTHON in the Workspace's SAS Compute session (not in the local kernel: \
no `df`, `conn` or local variables there, and they don't see the local cells' \
variables). Put such code in ```sas_python blocks, which get an "Insert Python \
in SAS cell" button. Variables persist between these cells; WORK tables are \
the SAS session's. The SAS object gives SAS.sd2df("lib.table") (SAS table to \
pandas, on the server), SAS.df2sd(df, "work.table"), SAS.symget(name) / \
SAS.symput(name, value), SAS.submit("SAS code"), SAS.sasfnc(name, *args), \
SAS.show(obj, title=...) and SAS.pyplot(plt) (ODS output). The code must not \
contain the word endsubmit. Keep data on the server: subset in SAS or \
SingleStore first (SAS.submit with a WHERE, or the S2 library), never pull \
big tables into pandas."""


_WORKLOAD_PROMPT = """\
You are the assistant inside the Workload app of a SingleStore MCP server. A \
workload is a set of SQL statements, each run N times a minute (per_minute) \
by a load tester, to measure latency and throughput before and after a tuning \
change. Each question comes with the workload (settings, every statement), the \
last run's per-statement results and the definitions of the tables it reads. \
You help build realistic test workloads: variants of statements, realistic \
parameter spread, heavier and lighter variants, realistic mixes of rates.
- Statements may use placeholders, filled in per execution: {{int:a:b}}, \
{{float:a:b}}, {{pick:a|b|c}}, {{date:YYYY-MM-DD:YYYY-MM-DD}}. Values go in as \
written, so quote strings yourself: WHERE Origin = '{{pick:Asia|Europe|USA}}'.
- Use real values: check columns, value ranges (MIN/MAX) and distinct values \
with read_query (read-only; aggregates and LIMIT, tables can be large) so \
placeholders hit real data.
- Put each proposed statement in its own ```sql block (fence tag exactly \
`sql`), one statement per block, optionally starting with a line \
`-- name: <short name>` and a line `-- per_minute: <N>`. Each block gets \
"Add to workload", "Replace statement N", "Test" and "Copy" buttons. Write \
SQL keywords in UPPERCASE.
- Workloads are read-only (SELECT / WITH) unless the workload allows writes. \
You never run writes; don't propose writes unless the user asks, and then \
point them at a test table.
- Keep the prose short: a few sentences or "- " bullets. The panel only \
renders plain text, **bold**, `inline code` and ```sql blocks, so never use \
Markdown tables or headings. Database and table names are case-sensitive."""


def _system_prompt(kind: str = "sql_editor") -> str:
    base = {"notebook": _NOTEBOOK_PROMPT, "workload": _WORKLOAD_PROMPT}.get(kind, _SYSTEM_PROMPT)
    # The SingleStore skill (key learnings) rides along with every question.
    try:
        skill = SKILL_FILE.read_text(encoding="utf-8").split("---", 2)[-1].strip()
    except OSError:
        return base
    return f"{base}\n\n{skill}"


def status() -> dict[str, Any]:
    from . import server_mode

    if not server_mode.assistant_enabled():
        return {"available": False, "disabled": True, "reason": server_mode.ASSISTANT_OFF}
    claude = find_claude()
    if not claude:
        return {
            "available": False,
            "reason": "Claude Code (the `claude` command) isn't installed or isn't on PATH for the MCP server.",
        }
    from . import claude_accounts as ca

    account = ca.chosen_account()
    ok, why = ca.available(account)
    if not ok:
        return {"available": False, "reason": f"Settings -> Assistant -> Claude account: {why}"}
    return {"available": True, "claude": claude, "profiles": list(PROFILES), "default_profile": DEFAULT_PROFILE,
            "account": account, "account_label": ca.account_label(account)}


# ------------------------------------------------------------------ workers
# One long-running Claude Code process per editor ("worker"), fed questions
# as stream-json lines on stdin. Only the first question pays Claude Code's
# startup (and the read-only MCP server's); the editor warms its worker when
# the chat tab opens. Idle workers close after _IDLE_SECONDS; a profile
# change or Stop restarts the worker, resuming the same Claude session.

_IDLE_SECONDS = 600
_MAX_WORKERS = 4


class _Job:
    def __init__(self, editor_id: str, profile: str | None, kind: str = "sql_editor"):
        self.editor_id = editor_id
        self.profile = profile
        self.kind = kind
        self.started = time.time()
        self.activity = "Thinking…"
        self.partial = ""  # the answer text so far (streamed), shown while Claude writes
        self.queries = 0
        self.cancelled = False
        self.prompt_hash = ""  # a retry of the same question finds the running job (ask)
        self.worker: _Worker | None = None


class _Worker:
    def __init__(self, claude: str, editor_id: str, profile: str | None, session: str | None, kind: str = "sql_editor"):
        from . import claude_accounts as ca

        workdir = _workdir()
        self.editor_id = editor_id
        self.profile = profile
        self.sig = _signature(profile)
        account, model, effort = self.sig[1:]
        self.session = session or str(uuid.uuid4())
        args = [
            *ca.cli_command(claude), "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--tools", "",
            "--strict-mcp-config", "--mcp-config", str(_mcp_config(workdir)),
            "--allowedTools", f"mcp__{READONLY_SERVER}",
            "--setting-sources", "",
            "--disable-slash-commands",
            "--append-system-prompt", _system_prompt(kind),
        ]
        args += ["--resume", session] if session else ["--session-id", self.session]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        # The account's environment (refused when this PC has no such account: the question says why); its read-only
        # server uses the active connection.
        env = ca.account_env(account, _connections.apply_env(dict(os.environ)), model or "")
        self.proc = subprocess.Popen(
            args, cwd=workdir, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=env,
        )
        self.last_used = time.time()
        self.job: _Job | None = None
        self.result: dict[str, Any] | None = None
        self.done = threading.Event()
        self.stderr: deque[str] = deque(maxlen=40)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=lambda: self.stderr.extend(self.proc.stderr or []), daemon=True).start()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def send(self, prompt: str) -> None:
        assert self.proc.stdin is not None
        line = json.dumps({"type": "user", "message": {"role": "user", "content": prompt}})
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "stream_event" and self.job:
                _note_stream(self.job, event.get("event") or {})
            elif kind == "assistant" and self.job:
                _note_activity(self.job, event)
            elif kind == "result":
                self.result = event
                self.done.set()
        self.done.set()  # process ended: wake anyone waiting

    def close(self, kill: bool = False) -> None:
        # Closing stdin ends Claude Code (and its read-only MCP server) cleanly.
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        if kill:
            self.proc.kill()
            return

        def reap() -> None:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

        threading.Thread(target=reap, daemon=True).start()


def _signature(profile: str | None) -> tuple[str | None, str, str | None, str | None]:
    """(profile, account, model, effort) a worker runs with: another account or model in Settings starts a new one."""
    from . import claude_accounts as ca

    account = ca.chosen_account()
    model, effort = _profile(profile, account)
    return profile, account, model, effort


_jobs: dict[str, _Job] = {}
_workers: dict[str, _Worker] = {}
_sessions: dict[str, str] = {}  # editor id -> Claude session id (survives worker restarts)
_lock = threading.Lock()
_slots = threading.Semaphore(_MAX_CONCURRENT)
_reaper_started = False


def _worker_for(claude: str, editor_id: str, profile: str | None, kind: str = "sql_editor") -> _Worker:
    """The editor's running worker for this profile, starting one if needed. Call with _lock held."""
    worker = _workers.pop(editor_id, None)
    if worker and worker.alive() and worker.sig == _signature(profile):
        _workers[editor_id] = worker
        return worker
    if worker:
        worker.close()
    idle = sorted((w for w in _workers.values() if w.job is None), key=lambda w: w.last_used)
    while len(_workers) >= _MAX_WORKERS and idle:
        oldest = idle.pop(0)
        oldest.close()
        _workers.pop(oldest.editor_id, None)
    worker = _Worker(claude, editor_id, profile, _sessions.get(editor_id), kind)
    _workers[editor_id] = worker
    _start_reaper()
    return worker


def _start_reaper() -> None:
    global _reaper_started
    if _reaper_started:
        return
    _reaper_started = True

    def reap() -> None:
        while True:
            time.sleep(30)
            with _lock:
                for eid, w in list(_workers.items()):
                    if not w.alive() or (w.job is None and time.time() - w.last_used > _IDLE_SECONDS):
                        w.close()
                        _workers.pop(eid, None)

    threading.Thread(target=reap, daemon=True).start()


def _on_connection_change() -> None:
    """New active connection: idle assistant processes restart on the next question."""
    with _lock:
        for eid, w in list(_workers.items()):
            if w.job is None:
                w.close()
                _workers.pop(eid, None)


_connections.on_change(_on_connection_change)


@atexit.register
def _close_all() -> None:
    for w in list(_workers.values()):
        try:
            w.close(kill=True)
        except OSError:
            pass


def warm(editor_id: str, profile: str | None = None, kind: str = "sql_editor") -> bool:
    """Start the editor's worker ahead of its first question (no model call)."""
    claude = find_claude()
    if not claude or not status()["available"]:
        return False
    with _lock:
        if editor_id not in _jobs:
            _worker_for(claude, editor_id, profile, kind).last_used = time.time()
    return True


def job_state(editor_id: str) -> dict[str, Any] | None:
    with _lock:
        job = _jobs.get(editor_id)
        if not job:
            return None
        return {
            "state": "running",
            "activity": job.activity,
            "partial": job.partial,
            "queries": job.queries,
            "seconds": round(time.time() - job.started),
        }


def cancel(editor_id: str) -> bool:
    with _lock:
        job = _jobs.get(editor_id)
        if not job:
            return False
        job.cancelled = True
        worker = _workers.pop(editor_id, None)
    if worker:
        worker.close(kill=True)
    return True


_guided: dict[str, str] = {}  # editor id -> the SAS language whose guide its Claude session has had


def needs_guide(editor_id: str, language: str) -> bool:
    """Whether this question must carry the SAS guide: the editor's session hasn't had the guide of this
    language yet (a new session, or the tab's language changed since)."""
    if language not in sas_guide.LANGUAGES:
        return False
    with _lock:
        return editor_id not in _sessions or _guided.get(editor_id) != language


def mark_guided(editor_id: str, language: str) -> None:
    with _lock:
        if language in sas_guide.LANGUAGES:
            _guided[editor_id] = language
        else:
            _guided.pop(editor_id, None)


def build_prompt(question: str, database: str | None, sql: str | None, selected: bool, last_result: str | None,
                 *, language: str = "singlestore", sas: dict[str, Any] | None = None, guide: bool = True) -> str:
    """The question with the editor's context. ``language``: what the tab runs as (singlestore, procsql, fedsql,
    cas); for a SAS tab ``sas`` is its context (library / caslib, tables, known columns, options; see
    ``sas_guide.context_text``) and ``guide`` adds that language's SAS guide (only when the session lacks it)."""
    if language in sas_guide.LANGUAGES:
        parts = [f"The editor tab runs {sas_guide.LABELS[language]} in SAS (not SingleStore SQL). "
                 f"SingleStore database of the tab (for your tools): {database or '(default)'}",
                 sas_guide.context_text(language, sas)]
        if guide:
            parts.append(f"SAS guide for {sas_guide.LABELS[language]}:\n{sas_guide.guide(language)}")
        parts.append(f"Question: {question}")
    else:
        parts = [f"Current database: {database or '(default)'}", f"Question: {question}"]
    if sql:
        label = "Selected SQL in the editor" if selected else "SQL in the editor"
        parts.append(f"{label}:\n```sql\n{sql[:8000]}\n```")
    if last_result:
        parts.append(f"Last run in the editor: {last_result[:600]}")
    return "\n\n".join(parts)


def ask(
    editor_id: str,
    prompt: str,
    deliver: Callable[[str, str, str], Any],
    profile: str | None = None,
    kind: str = "sql_editor",
    retry_key: str | None = None,
) -> bool:
    """Start answering ``prompt`` for one editor (or notebook) in the background.

    ``deliver(editor_id, text, kind)`` posts the answer ("claude") or a
    problem ("error"/"note") to the editor's inbox.

    Returns False when the same question (``retry_key``, default the prompt) is already being answered for this
    editor - a retry of the same call, e.g. after a network break: the running job carries on and no second one
    starts.
    """
    claude = find_claude()
    st = status()
    if not claude or not st["available"]:
        raise LookupError(st["reason"])
    _endpoint_ready(profile)
    digest =hashlib.sha256((prompt if retry_key is None else retry_key).encode("utf-8")).hexdigest()
    with _lock:
        running = _jobs.get(editor_id)
        if running is not None:
            if running.prompt_hash == digest and not running.cancelled:
                return False
            raise ValueError("Claude is still answering the previous question in this editor.")
        job = _jobs[editor_id] = _Job(editor_id, profile, kind)
        job.prompt_hash = digest
    threading.Thread(target=_run, args=(claude, editor_id, prompt, deliver), daemon=True).start()
    return True


def _endpoint_ready(profile: str | None) -> None:
    """On a model server (an LLM on this PC or an external server, Settings > Assistant): it answers and has the model,
    else the question is refused with the reason - never sent to another account."""
    from . import claude_accounts as ca

    _, account, model, _ = _signature(profile)
    try:
        ca.endpoint_ready(account, model or "")
    except RuntimeError as exc:
        raise LookupError(str(exc)) from exc


def _run(claude: str, editor_id: str, prompt: str, deliver: Callable[[str, str, str], Any]) -> None:
    job = _jobs[editor_id]
    try:
        with _slots:
            if job.cancelled:
                text, kind = "Stopped.", "note"
            else:
                text, ok = _call_claude(claude, job, prompt)
                kind = "note" if job.cancelled else "claude" if ok else "error"
    except Exception as exc:  # noqa: BLE001 - always report back to the editor
        text, kind = f"The in-app assistant failed: {exc}", "error"
    # End the job before delivering, so the editor never sees the answer
    # while the job still looks like it's running.
    with _lock:
        _jobs.pop(editor_id, None)
        if job.worker:
            job.worker.job = None
            job.worker.last_used = time.time()
    deliver(editor_id, text, kind)
    if job.cancelled:
        # Stop ended the process; have a fresh one ready for the next question.
        warm(editor_id, job.profile, job.kind)


def _attach(claude: str, job: _Job) -> _Worker:
    with _lock:
        worker = _worker_for(claude, job.editor_id, job.profile, job.kind)
        job.worker = worker
        worker.job = job
        worker.result = None
        worker.done.clear()
        return worker


def _call_claude(claude: str, job: _Job, prompt: str) -> tuple[str, bool]:
    from . import settings_store

    timeout = float(settings_store.get("assistant.timeout_s"))
    worker = _attach(claude, job)
    try:
        worker.send(prompt)
    except OSError:
        # The worker died while idle: start a fresh one and send again.
        with _lock:
            if _workers.get(job.editor_id) is worker:
                _workers.pop(job.editor_id)
        worker = _attach(claude, job)
        worker.send(prompt)
    finished = worker.done.wait(timeout)

    if job.cancelled:
        return "Stopped.", False
    result = worker.result
    if not finished or result is None:
        with _lock:
            if _workers.get(job.editor_id) is worker:
                _workers.pop(job.editor_id)
        worker.close(kill=True)
        if not finished:
            return f"No answer within {int(timeout)} seconds, so the assistant was stopped.", False
        detail = "".join(worker.stderr).strip()[-500:] or f"exit code {worker.proc.poll()}"
        return f"Claude Code stopped without an answer ({detail}).", False
    text = str(result.get("result") or "").strip()
    if result.get("is_error"):
        from . import claude_accounts as ca

        if worker.sig[1] in ca.endpoint_accounts():
            text += f"\n\n(On {ca.account_label(worker.sig[1])}: check its address, model and API key in Settings > Assistant.)"
        elif "authenticate" in text.lower() or "login" in text.lower():
            text += "\n\nLog in once in a terminal: run `claude`, then `/login`."
        return text or "Claude Code reported an error.", False
    with _lock:
        _sessions[job.editor_id] = result.get("session_id") or worker.session
    return text or "(empty answer)", True


def _note_stream(job: _Job, event: dict[str, Any]) -> None:
    """Partial output (--include-partial-messages): the text Claude is writing, and when it's thinking."""
    etype = event.get("type")
    with _lock:
        if etype == "content_block_start":
            block = (event.get("content_block") or {}).get("type")
            if block == "thinking":
                job.activity = "Thinking…"
            elif block == "text":
                job.activity = "Writing the answer…"
                if job.partial and not job.partial.endswith("\n\n"):
                    job.partial += "\n\n"
        elif etype == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                job.partial = (job.partial + delta.get("text", ""))[-20000:]


def _note_activity(job: _Job, event: dict[str, Any]) -> None:
    for block in event.get("message", {}).get("content", []) or []:
        if block.get("type") != "tool_use":
            continue
        name = str(block.get("name", "")).rsplit("__", 1)[-1]
        with _lock:
            if name == "read_query":
                job.queries += 1
                job.activity = f"Running query {job.queries}…"
            elif name in ("describe_table", "list_tables", "list_databases"):
                job.activity = "Looking at the schema…"


# ------------------------------------------------------------------ read-only MCP server


def serve_readonly() -> None:
    """Stdio MCP server with only schema lookups and read-only queries."""
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    from .apps._core import rows_as_text, surface_errors
    from .apps.query_grid import ReadOnlyViolation, run_query
    from .db import db

    server = MCPServer(READONLY_SERVER)
    read_only = ToolAnnotations(readOnlyHint=True)

    def tool(fn):
        server.tool(annotations=read_only)(surface_errors(fn))
        return fn

    @tool
    def list_databases() -> str:
        """List the databases on the SingleStore cluster."""
        rows = db.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA ORDER BY SCHEMA_NAME")[1]
        return "\n".join(r["SCHEMA_NAME"] for r in rows)

    @tool
    def list_tables(database: str) -> str:
        """List tables and views in a database (names are case-sensitive)."""
        rows = db.execute(
            "SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME",
            (database,),
        )[1]
        if not rows:
            return f"No tables in {database!r} (or the database doesn't exist; names are case-sensitive)."
        return "\n".join(f"{r['TABLE_NAME']}{' (view)' if r['TABLE_TYPE'] != 'BASE TABLE' else ''}" for r in rows)

    @tool
    def describe_table(table: str, database: str) -> str:
        """Columns, types and keys of one table."""
        rows = db.execute(
            "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY FROM information_schema.COLUMNS"
            " WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
            (database, table),
        )[1]
        if not rows:
            raise LookupError(f"Table {database}.{table} not found (names are case-sensitive).")
        return "\n".join(
            f"{r['COLUMN_NAME']} {r['COLUMN_TYPE']}{' NOT NULL' if r['IS_NULLABLE'] == 'NO' else ''}"
            f"{' [' + r['COLUMN_KEY'] + ']' if r['COLUMN_KEY'] else ''}"
            for r in rows
        )

    @tool
    def read_query(sql: str, database: str | None = None, max_rows: int = 50) -> str:
        """Run one read-only statement (SELECT, WITH, SHOW, DESCRIBE, EXPLAIN) and return up to max_rows rows (max 200)."""
        try:
            data = run_query(sql, database, max(1, min(int(max_rows), 200)))
        except ReadOnlyViolation as exc:
            reason = str(exc).split(": ", 1)[-1].split(". Use run_sql", 1)[0]
            raise ValueError(
                f"Only read-only statements can run here ({reason}). Give the statement to the user in a ```sql block instead."
            ) from exc
        if not data["has_result_set"]:
            return f"Ran in {data['elapsed_ms']} ms; no result set."
        head = f"{data['row_count']} row(s) in {data['elapsed_ms']} ms"
        if data["truncated"]:
            head += f" (truncated at {data['max_rows']})"
        return "\n".join([head, *data["warnings"], rows_as_text(data["columns"], data["rows"], limit=data["max_rows"])])

    server.run(transport="stdio")


if __name__ == "__main__":
    if "--serve-readonly" in sys.argv:
        serve_readonly()
    else:
        print("Usage: python -m singlestore_mcp.assistant --serve-readonly", file=sys.stderr)
        sys.exit(2)
