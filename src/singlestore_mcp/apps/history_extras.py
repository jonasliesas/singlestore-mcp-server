"""Query History extras: the Trends tab (local durable history) and the Advisor's before/after check.

App-only tools for the Query History page (``query_history.URI``); kept apart from query_history.py.
"""

from __future__ import annotations

import threading
from typing import Any

from mcp.types import CallToolResult, ToolAnnotations

from .. import compare, history_store, remote, saved_sql
from ..db import db
from ._core import APP_ONLY, STARTS_JOB, apps, jsonable, tool_result
from .query_history import URI

READ_ONLY = ToolAnnotations(readOnlyHint=True)
# The comparison runs the user's own SELECT queries (read-only, but real work on the cluster).
RUNS_QUERIES = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_trends(days: int = 30) -> CallToolResult:
    """Daily / hourly query counts, runtime, failures and p95 from the local copy of the history, plus query
    shapes that got slower than the week before."""
    synced = history_store.safe_sync(force=True)
    now = db.execute(f"{history_store.MARKER_PREFIX}trends */ SELECT NOW() AS t")[1][0]["t"]
    data = history_store.trends(days, now=str(jsonable(now)).replace("T", " "))
    data["sync"] = synced
    data["repository"] = remote.view()
    where = "in the shared Studio repository" if data["repository"] else "locally"
    lines = [f"{data['stored']} runs stored {where} for {data['source']} (since {data['oldest']})."]
    for s in data["slower"][:5]:
        lines.append(f"- slower: {s['before_ms'] / 1000:.1f} s -> {s['median_ms'] / 1000:.1f} s ({s['runs']} runs): {s['sample'][:120]}")
    return tool_result("\n".join(lines), data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_trend_runs(bucket: str, failed_only: bool = False) -> CallToolResult:
    """The queries behind one Trends bar (a day "YYYY-MM-DD" or an hour "YYYY-MM-DD HH"), slowest first."""
    data = history_store.bucket_runs(bucket, failed_only)
    return tool_result(f"{data['total']} {'failed ' if failed_only else ''}runs in {bucket}", data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_compare_candidates(table: str, new_table: str, limit: int = 8) -> CallToolResult:
    """The heaviest read-only queries in the history that read ``table`` (database.table), with the table name
    replaced by ``new_table`` (nothing is run)."""
    data = compare.candidates(table, new_table, limit)
    return tool_result(data.get("message") or f"{len(data['queries'])} candidate queries.", data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=RUNS_QUERIES)
def query_history_compare_start(table: str, new_table: str, shapes: list[str], runs: int = 3,
                                timeout_s: float = 120) -> CallToolResult:
    """Run the selected candidate queries against the original and the new table (wrapped in COUNT(*)),
    alternating, ``runs`` times each. Poll query_history_compare_status."""
    data = compare.start(table, new_table, shapes, runs, timeout_s)
    return tool_result(f"Comparison started: {data['total_runs']} runs.", data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_compare_status(job_id: str) -> CallToolResult:
    """Progress and results of a before/after comparison."""
    data = compare.status(job_id)
    return tool_result(_compare_summary(data), data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_compare_cancel(job_id: str) -> CallToolResult:
    """Stop a running comparison (the statement running now is cancelled too)."""
    data = compare.cancel(job_id)
    return tool_result("Stopping the comparison.", data)


# ------------------------------------------------------------------ compare 2-4 statements (Queries list + Saved)
# A statement is named by where the page found it: {"key": event key} (a run, or a group's latest run), {"plan_key": …}
# (a plan cache statement), {"saved": id} (a saved statement) or {"comparison": id, "n": index} (a statement of a saved
# comparison); "stmt" (the list's statement key) is optional. The server reads the full SQL itself, so "Run all" only
# ever runs what the history / Saved tab holds (never SQL the page sends), and Ask Claude
# builds its prompt from the same server-side comparison (never from text the page sends). A is the baseline.

MAX_STATEMENTS = compare.MAX_STATEMENTS
NAMES = "ABCD"
_PAIR_SQL_CHARS = 20_000      # the SQL sent to the page per statement (the diff); longer text is cut
_PAIR_SUMMARY_CHARS = 4_000   # the model-facing text stays small
_ASK_SQL_CHARS = 6_000        # per statement in Ask Claude's prompt
_ASK_PLAN_LINES = 60          # EXPLAIN operator lines per statement in Ask Claude's prompt


def _resolve(ref: dict[str, Any]) -> dict[str, Any]:
    from . import query_history as qh

    ref = ref or {}
    if ref.get("monitor"):
        from . import cluster_monitor

        st = cluster_monitor.shown_statement(str(ref["monitor"]))
        if not st:
            raise LookupError("The Cluster Monitor no longer has that statement (the server restarted?): select it there again.")
        plan = st["kind"] == "plan"
        where = f"{st.get('node') or st.get('node_id')}" + ("" if plan else f", conn {st.get('conn')}")
        return {"from": "monitor", "label": f"Cluster Monitor ({'plan cache' if plan else 'running'}, {where})", "sql": st["sql"],
                "database": st.get("database"), "parameterized": plan,
                "stmt": ref.get("stmt") or st.get("stmt") or history_store.statement_key(st["sql"], st.get("database"), parameterized=plan),
                "truncated": False, "user": st.get("user")}
    if ref.get("editor") is not None:
        return _resolve_editor(ref["editor"])
    if ref.get("comparison"):
        c = saved_sql.comparison(str(ref["comparison"]))
        stmts = (c or {}).get("statements") or []
        n = ref.get("n")
        if not isinstance(n, int) or not 0 <= n < len(stmts):
            raise LookupError("That saved comparison (or its statement) is gone (deleted in another window?).")
        st = stmts[n]
        return {"from": "comparison", "label": f"Saved comparison «{c['name']}»", "sql": st["sql"], "database": st.get("database"),
                "stmt": st.get("stmt") or saved_sql.key_of(st["sql"], st.get("database")),
                "parameterized": bool(st.get("parameterized")), "truncated": bool(st.get("truncated"))}
    if ref.get("saved"):
        item = next((i for i in saved_sql.items() if i["id"] == ref["saved"]), None)
        if not item:
            raise LookupError("That saved statement is gone (removed in another window?).")
        return {"from": "saved", "label": item.get("source") or "Saved", "sql": item["sql"], "database": item.get("database"),
                "stmt": item["stmt"], "parameterized": bool(item.get("parameterized")), "truncated": False}
    if ref.get("plan_key"):
        p = history_store.stored_plan(str(ref["plan_key"]))
        if not p:
            raise LookupError("That statement is no longer in the plan cache or the local copy.")
        text = p.get("text") or ""
        return {"from": "plan", "label": "Plan cache", "sql": text, "database": p.get("database"),
                "stmt": ref.get("stmt") or p.get("stmt") or history_store.statement_key(text, p.get("database"), parameterized=True),
                "parameterized": True, "truncated": (p.get("text_len") or 0) > len(text)}
    if ref.get("key"):
        ev = qh._event(str(ref["key"]))
        sql = ev.get("query_text") or ""
        database = ev.get("context_database") or None
        return {"from": "run", "label": "Query history", "sql": sql, "database": database,
                "stmt": ref.get("stmt") or history_store.statement_key(sql, database), "parameterized": False,
                "truncated": bool(ev.get("query_text_truncated"))}
    raise ValueError("Pick a statement (a run, a plan cache statement or a saved statement).")


_EDITOR_LANG = {"procsql": "PROC SQL (SAS)", "fedsql": "FedSQL (SAS)", "cas": "CAS FedSQL (SAS)", "sas": "SAS code"}


def _resolve_editor(entry_id: Any) -> dict[str, Any]:
    """{"editor": id}: a statement from the SQL Editor's run history, as the server kept it (full text, database and
    connection). Runs as SAS (PROC SQL, FedSQL, CAS, SAS code) aren't SingleStore SQL: refused with the reason."""
    from .. import sql_editor_state as editor_state

    try:
        entry_id = int(entry_id)
    except (TypeError, ValueError):
        raise ValueError("That SQL Editor history entry isn't valid.") from None
    e = editor_state.history_entry(entry_id)  # LookupError when it is gone
    lang = e.get("language")
    if lang:
        raise ValueError(f"It ran as {_EDITOR_LANG.get(lang, lang)}, not as SingleStore SQL, so it isn't compared, saved or replayed here.")
    sql = e.get("sql") or ""
    database = e.get("database") or None
    where = ", ".join(x for x in (e.get("connection"), database) if x)
    return {"from": "editor", "label": f"SQL Editor history #{entry_id}" + (f" ({where})" if where else ""), "sql": sql,
            "database": database, "stmt": saved_sql.key_of(sql, database), "parameterized": False,
            "truncated": bool(e.get("sql_truncated")), "connection": e.get("connection")}


def _resolve_all(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(refs, list) or not 2 <= len(refs) <= MAX_STATEMENTS:
        raise ValueError(f"Pick 2 to {MAX_STATEMENTS} statements to compare.")
    out = []
    for name, ref in zip(NAMES, refs):
        try:
            out.append({"name": name, **_resolve(ref)})
        except (LookupError, ValueError) as exc:
            raise type(exc)(f"{name}: {exc}") from exc
    return out


def _why_not(side: dict[str, Any], what: str) -> str | None:
    """Why a statement can't be EXPLAINed (what="explain") or run (what="run"), or None."""
    from . import query_history as qh

    body = qh._strip(side["sql"])
    if side["truncated"]:
        return "Only the start of its SQL was kept, so it can't be " + ("explained." if what == "explain" else "run.")
    if side["parameterized"] or history_store.PLAN_PARAM.search(history_store.strip_comments(body)):
        return ("Plan cache text: its values are replaced by placeholders (^ strings, @ numbers), so it can't be "
                + ("explained as it is." if what == "explain" else "run."))
    if history_store.origin(body) == "SAS EP":
        return "A SAS Embedded Process call runs a SAS job; it isn't " + ("explained" if what == "explain" else "run") + " here."
    if what == "explain":
        return qh._explain_target(body)[1]
    if not compare.read_only(body):
        return "Only plain reads (SELECT / WITH, no INTO / FOR UPDATE) are run here."
    return None


def _sig(n: dict[str, Any]) -> str:
    table = f" {n['db']}.{n['table']}" if n.get("db") and n.get("table") else f" {n['table']}" if n.get("table") else ""
    return f"{n['op']}{table}"


def _walk(ops: list[dict[str, Any]], fn: Any, depth: int = 0) -> None:
    for n in ops:
        fn(n, depth)
        _walk(n.get("inputs") or [], fn, depth + 1)


def _sigs(ops: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    _walk(ops, lambda n, _d: out.append(_sig(n)))
    return out


def plan_diff(plans: list[list[dict[str, Any]] | None]) -> dict[str, Any] | None:
    """Operators (operator + table) that a plan has more of than all the plans have in common: ``extra`` per plan
    (None for a statement without a plan), marked ``diff`` in the trees. None when fewer than two plans exist."""
    from collections import Counter
    from functools import reduce

    counts = [Counter(_sigs(ops)) if ops is not None else None for ops in plans]
    present = [c for c in counts if c is not None]
    if len(present) < 2:
        return None
    common = reduce(lambda x, y: x & y, present)
    extra: list[list[str] | None] = []
    for ops, c in zip(plans, counts):
        if ops is None or c is None:
            extra.append(None)
            continue
        left = c - common
        extra.append(sorted(left.elements()))

        def mark(n: dict[str, Any], _d: int, left: Counter = left) -> None:
            s = _sig(n)
            if left[s] > 0:
                n["diff"] = True
                left[s] -= 1
        _walk(ops, mark)
    return {"extra": extra, "same": all(not e for e in extra if e is not None),
            "ops": [sum(c.values()) if c is not None else None for c in counts]}


def _explain_side(side: dict[str, Any]) -> dict[str, Any]:
    from . import query_history as qh

    why = _why_not(side, "explain")
    if why:
        return {"tree": None, "error": why}
    target = qh._explain_target(qh._strip(side["sql"]))[0]
    try:
        tree = qh._explain_json(f"EXPLAIN JSON {target}", side["database"])
    except Exception as exc:  # noqa: BLE001 - e.g. a temp table that no longer exists
        return {"tree": None, "error": f"EXPLAIN failed: {str(exc)[:300]}"}
    tree.pop("raw", None)
    return {"tree": tree, "error": None}


def _pct(a: float | None, b: float | None) -> float | None:
    return round((b - a) / a * 100, 1) if a and b is not None else None


_CHANGE_KEYS = ("runs", "avg_ms", "p95_ms", "max_ms", "rows", "failed")


def compare_statements(refs: list[dict[str, Any]]) -> dict[str, Any]:
    """2-4 statements: their SQL, measured figures, plan cache totals and plans (EXPLAIN JSON), A the baseline."""
    resolved = _resolve_all(refs)
    history_store.safe_sync()  # the newest runs too (cheap; at most every 20 s)
    stmts = list(dict.fromkeys(s["stmt"] for s in resolved))

    def read(fn: Any) -> dict[str, Any]:
        try:
            return fn(stmts)
        except Exception:  # noqa: BLE001 - the store is a bonus: compare without it
            return {}
    runs, plans, *explained = db.parallel(lambda: read(history_store.stmt_stats), lambda: read(history_store.stmt_plans),
                                          *[(lambda s=s: _explain_side(s)) for s in resolved])
    sides = []
    for s, ex in zip(resolved, explained):
        sql = s["sql"]
        sides.append({**{k: v for k, v in s.items() if k != "sql"}, "sql": sql[:_PAIR_SQL_CHARS],
                      "sql_cut": len(sql) > _PAIR_SQL_CHARS, "origin": history_store.origin(sql),
                      "stats": runs.get(s["stmt"]), "plan_cache": plans.get(s["stmt"]),
                      "plan": ex, "run_why_not": _why_not(s, "run")})
    base, base_pc = sides[0]["stats"] or {}, sides[0]["plan_cache"] or {}
    change: list[dict[str, Any] | None] = [None]
    for s in sides[1:]:
        st, pc = s["stats"] or {}, s["plan_cache"] or {}
        change.append({**{k: _pct(base.get(k), st.get(k)) for k in _CHANGE_KEYS},
                       "plan_avg_ms": _pct(base_pc.get("avg_ms"), pc.get("avg_ms"))})
    diff = plan_diff([ex["tree"]["operators"] if ex.get("tree") else None for ex in explained])
    data = {"sides": sides, "change": change, "plan_diff": diff, "same_statement": len({s["stmt"] for s in resolved}) == 1}
    with _recent_lock:  # Save comparison keeps these figures as they were shown (no second EXPLAIN)
        _recent[compare_key(refs)] = data
        while len(_recent) > 8:
            _recent.pop(next(iter(_recent)))
    return data


_recent: dict[str, dict[str, Any]] = {}
_recent_lock = threading.Lock()


def _as_shown(refs: list[dict[str, Any]]) -> dict[str, Any]:
    """The comparison of these refs as the page last showed it (no second EXPLAIN), else a fresh one."""
    with _recent_lock:
        data = _recent.get(compare_key(refs))
    return data if data is not None else compare_statements(refs)


def _figures(s: dict[str, Any]) -> str:
    st = s["stats"] or {}
    return (f"{st['runs']} stored runs, avg {st['avg_ms'] / 1000:.2f} s, p95 {st['p95_ms'] / 1000:.2f} s, "
            f"max {st['max_ms'] / 1000:.2f} s, {st['failed']} failed" if st else "no stored runs")


def _plan_diff_lines(d: dict[str, Any], limit: int = 8) -> list[str]:
    pd = d["plan_diff"]
    if not pd:
        return [f"Plan {s['name']}: {s['plan']['error']}" for s in d["sides"] if s["plan"].get("error")]
    if pd["same"]:
        return ["Plans: the same operators."]
    out = ["Plans differ (operators not in all plans):"]
    for s, extra in zip(d["sides"], pd["extra"]):
        out.append(f"- {s['name']}: " + (f"no plan ({s['plan']['error']})" if extra is None
                                          else ", ".join(extra[:limit]) + (" …" if len(extra) > limit else "") if extra else "none"))
    return out


def _many_summary(d: dict[str, Any]) -> str:
    lines = [f"{s['name']} ({s['database'] or '-'}; {_figures(s)}): "
             f"{history_store.mask_secrets(' '.join(s['sql'].split()))[:300]}" for s in d["sides"]]
    for s, ch in zip(d["sides"][1:], d["change"][1:]):
        if ch and ch.get("avg_ms") is not None:
            lines.append(f"{s['name']} vs A: avg {ch['avg_ms']:+.1f}%" + (f", p95 {ch['p95_ms']:+.1f}%" if ch.get("p95_ms") is not None else ""))
    lines += _plan_diff_lines(d)
    return "\n".join(lines)[:_PAIR_SUMMARY_CHARS]


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_compare_statements(refs: list[dict[str, Any]]) -> CallToolResult:
    """2-4 statements side by side (A is the baseline): their full SQL, measured figures from the stored history (runs,
    avg, p95, max, rows, failed), plan cache totals and their plans (EXPLAIN JSON: compiled, not run) with the operators
    not in all plans marked. ``refs``: [{"key": run} | {"plan_key": …} | {"saved": id}, optional "stmt"], A first."""
    data = compare_statements(refs)
    return tool_result(_many_summary(data), data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=RUNS_QUERIES)
def query_history_compare_statements_start(refs: list[dict[str, Any]], runs: int = 3, timeout_s: float = 120) -> CallToolResult:
    """Run 2-4 statements in rotation ``runs`` times each, each in its own database (plain reads only, wrapped in
    COUNT(*) so no rows are sent). Poll query_history_compare_status; stop with query_history_compare_cancel."""
    from . import query_history as qh

    resolved = _resolve_all(refs)
    for s in resolved:
        why = _why_not(s, "run")
        if why:
            raise ValueError(f"{s['name']}: {why}")
    data = compare.start_many([(qh._strip(s["sql"]), s["database"]) for s in resolved], runs, timeout_s)
    return tool_result(f"Started: {', '.join(s['name'] for s in resolved)} {data['runs']}× each.", data)


# --------------------------------------------------------------- Ask Claude about the comparison (in the app)
# The same headless Claude as a single query's Ask Claude (query_history._ask_in_app: one worker, one question at a
# time); the answer is kept under "compare:<hash of the refs>".

def compare_key(refs: list[dict[str, Any]]) -> str:
    import hashlib
    import json

    canon = [{k: ref[k] for k in ("key", "plan_key", "saved", "comparison", "n", "monitor", "editor") if ref.get(k) is not None}
             for ref in (r or {} for r in refs or [])]
    return "compare:" + hashlib.sha256(json.dumps(canon, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _plan_lines(ops: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []

    def line(n: dict[str, Any], depth: int) -> None:
        bits = [_sig(n)]
        if n.get("est_rows") is not None:
            bits.append(f"est_rows={n['est_rows']}")
        if n.get("est_table_rows") is not None:
            bits.append(f"table_rows={n['est_table_rows']}")
        if n.get("condition"):
            bits.append("where " + " and ".join(str(c) for c in n["condition"]))
        if n.get("groups"):
            bits.append("group by " + ", ".join(str(g) for g in n["groups"]))
        if n.get("order"):
            bits.append("order by " + ", ".join(str(o) for o in n["order"]))
        out.append("  " * depth + " ".join(bits)[:300])
    _walk(ops, line)
    return out


def _run_lines(job: dict[str, Any]) -> list[str]:
    q = (job.get("queries") or [None])[0]
    if not q or not q.get("sides"):
        return []
    lines = [f"Run all ({job['runs']}× each, in rotation, wrapped in SELECT COUNT(*) FROM (…); server times): {job['state']}, "
             f"{job['done_runs']} of {job['total_runs']} runs."]
    summary = q.get("summary") or {}
    base = (summary.get("a") or {}).get("median_ms")
    for s in q["sides"]:
        sm = summary.get(s["key"]) or {}
        times = ", ".join(f"{r['ms']} ms" if r.get("ms") is not None else ("timeout" if r.get("timeout") else "error")
                          for r in q.get(s["key"]) or [])
        vs = f" ({_pct(base, sm.get('median_ms')):+.1f}% vs A)" if s["key"] != "a" and base and sm.get("median_ms") is not None else ""
        lines.append(f"- {s['label']}: median {sm.get('median_ms', '-')} ms, avg {sm.get('avg_ms', '-')} ms{vs}; "
                     f"rows {sm.get('rows', '-')}; runs: {times or 'none'}")
    if q.get("rows_match") is not None:
        lines.append("Row counts: " + ("the same for all." if q["rows_match"] else "DIFFER between the statements."))
    lines += [f"- error {e}" for e in (q.get("errors") or [])[:4]]
    return lines


def compare_prompt(d: dict[str, Any], job: dict[str, Any] | None, question: str | None) -> str:
    """Ask Claude's prompt about a comparison (built server-side): every SQL text (masked, capped), the figures, each
    plan (EXPLAIN operator lines) and the plan differences, and the run results."""
    from .. import sas_ep

    names = ", ".join(s["name"] for s in d["sides"])
    default = (f"Give a deep analysis of these {len(d['sides'])} statements ({names}; A is the baseline): why they differ in "
               "speed and resources, what in their plans explains it (operators, joins, shuffles / broadcasts, scans, "
               "filters, sorts), which variant to use and why, and how to make the best one faster still (rewritten SQL, "
               "and table design: shard key, sort key, reference tables, statistics, with the statements to run). "
               "Say what you expect each change to gain.")
    parts = [f"Question: {question.strip() if question and question.strip() else default}",
             f"In SAS SpeedyStore Studio's Query History the user compares {len(d['sides'])} SingleStore statements."
             + (" They are the same statement (only literal values differ, if anything)." if d.get("same_statement") else "")]
    for s, ch in zip(d["sides"], d["change"]):
        vs = ""
        if ch:
            bits = [f"{k.replace('_ms', '')} {ch[k]:+.1f}%" for k in ("avg_ms", "p95_ms", "max_ms") if ch.get(k) is not None]
            vs = f"\nvs A: {', '.join(bits)}" if bits else ""
        pc = s.get("plan_cache") or {}
        pc_line = (f"\nPlan cache: {pc.get('runs')} executions, avg {pc.get('avg_ms')} ms, {pc.get('failed')} failed"
                   if pc.get("runs") else "")
        plan = s["plan"]
        plan_txt = ("EXPLAIN (operators, indented by input):\n```\n" + "\n".join(_plan_lines(plan["tree"]["operators"])[:_ASK_PLAN_LINES]) + "\n```"
                    if plan.get("tree") else f"No plan: {plan.get('error')}")
        sql = sas_ep.masked(s["sql"])
        parts.append(f"## {s['name']} (database {s['database'] or '(none)'}, from {s['label']}{', origin ' + s['origin'] if s.get('origin') else ''})\n"
                     f"```sql\n{sql[:_ASK_SQL_CHARS]}\n```" + (" (SQL cut here)" if len(sql) > _ASK_SQL_CHARS or s.get("sql_cut") else "")
                     + f"\nMeasured (stored query history): {_figures(s)}{vs}{pc_line}\n{plan_txt}")
    parts.append("\n".join(_plan_diff_lines(d, limit=40)))
    if job:
        parts.append("\n".join(_run_lines(job)))
    parts.append("You can check things with the read-only database tools (e.g. row counts, column cardinality, "
                 "information_schema, EXPLAIN). Don't run the slow statements themselves.")
    return "\n\n".join(p for p in parts if p)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=STARTS_JOB)
def query_history_ask_compare(refs: list[dict[str, Any]], question: str | None = None, job_id: str | None = None,
                              profile: str | None = None) -> CallToolResult:
    """Ask Claude, in the app, for a deep analysis of 2-4 compared statements (the comparison is rebuilt here from
    ``refs``; ``job_id``: a Run all job whose results go along). Poll query_history_answer with the returned key."""
    from . import query_history as qh

    _resolve_all(refs)  # still there (and readable) now
    d = _as_shown(refs)
    job = None
    if job_id:
        try:
            job = compare.status(job_id)
        except LookupError:
            job = None
    key = compare_key(refs)
    started = qh._ask_in_app(key, compare_prompt(d, job, question), profile, retry_key=f"{key}\n{question or ''}\n{job_id or ''}")
    return tool_result("Claude is looking at the comparison.", {"started": True, "already_running": not started, "key": key})


# --------------------------------------------------------------- actions on selected rows (Query History, Cluster Monitor)
# The rows the user ticked, named by the same refs as Compare (+ {"monitor": id}, a statement the Cluster Monitor
# showed): their full SQL for Copy, saved (★) in one go, or made into a workload. The server reads the SQL itself.

MAX_SELECTED = 200


def _resolve_many(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each ref resolved ({"error": …} instead when it is gone), in order; run refs read concurrently."""
    if not isinstance(refs, list) or not refs:
        raise ValueError("Select at least one statement.")
    if len(refs) > MAX_SELECTED:
        raise ValueError(f"At most {MAX_SELECTED} statements at a time.")

    def one(ref: dict[str, Any]) -> dict[str, Any]:
        try:
            return _resolve(ref)
        except (LookupError, ValueError) as exc:
            return {"error": str(exc)}
    out: list[dict[str, Any]] = []
    for i in range(0, len(refs), 8):  # at most 8 reads at a time (a run's SQL is one read of the trace)
        out += db.parallel(*[(lambda r=r: one(r)) for r in refs[i:i + 8]])
    return out


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_statements(refs: list[dict[str, Any]]) -> CallToolResult:
    """The full SQL of selected statements (Copy): [{sql, database, label, parameterized} | {error}] in the order given."""
    out = [{k: s.get(k) for k in ("sql", "database", "label", "parameterized", "truncated", "error") if s.get(k) is not None}
           for s in _resolve_many(refs)]
    ok = sum(1 for s in out if "sql" in s)
    return tool_result(f"{ok} statement(s)" + (f", {len(out) - ok} gone" if ok < len(out) else ""), {"statements": out})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True))
def saved_sql_save_many(refs: list[dict[str, Any]], source: str = "") -> CallToolResult:
    """Save (★) the selected statements; those already saved stay as they are. A ref may carry ``stats`` (runs, avg_ms,
    ms, user) to keep with the statement. Returns the counts and the saved keys."""
    have = set(saved_sql.keys())
    saved = already = 0
    failed: list[str] = []
    for ref, s in zip(refs, _resolve_many(refs)):
        if s.get("error") or not (s.get("sql") or "").strip():
            failed.append(s.get("error") or "no SQL")
            continue
        key = saved_sql.key_of(s["sql"], s.get("database"))
        if key in have:
            already += 1
            continue
        stats = (ref or {}).get("stats")
        saved_sql.add(s["sql"], s.get("database"), source or s.get("label") or "", stats=stats if isinstance(stats, dict) else None)
        have.add(key)
        saved += 1
    text = f"{saved} saved, {already} already saved" + (f", {len(failed)} not found" if failed else "")
    return tool_result(text, {"saved": saved, "already": already, "failed": failed[:20], "keys": saved_sql.keys()})


def workload_from_refs(refs: list[dict[str, Any]], name: str, per_minute: float = 6) -> dict[str, Any]:
    """A new saved workload of the selected statements: plain reads with their values (the workload rule); left out,
    with the reason: plan cache text (^ / @ placeholders), cut SQL, SAS EP calls, writes, repeats and statements that
    are gone. An existing workload of that name is never replaced."""
    from .. import workload as wl
    from . import query_history as qh

    name = (name or "").strip()
    try:
        wl.get(name)
    except LookupError:
        pass
    else:
        raise ValueError(f"A workload named {name!r} already exists: pick another name.")
    stmts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for s in _resolve_many(refs):
        head = " ".join((s.get("sql") or "").split())[:120]
        why = s.get("error") or _why_not(s, "run")
        if not why and s["stmt"] in seen:
            why = "the same statement is already in the workload"
        if why:
            skipped.append({"sql": head, "reason": why})
            continue
        seen.add(s["stmt"])
        sql = qh._strip(s["sql"])
        label = " ".join(history_store.strip_comments(sql).split())[:40]
        stmts.append({"id": f"s{len(stmts) + 1}", "name": f"{len(stmts) + 1}. {label}", "sql": sql, "database": s.get("database"),
                      "per_minute": per_minute, "enabled": True})
    if not stmts:
        reasons = "; ".join(sorted({x["reason"] for x in skipped}))
        raise ValueError(f"None of the selected statements can be replayed: {reasons}")
    if len(stmts) > wl.MAX_STATEMENTS:
        skipped += [{"sql": " ".join(x["sql"].split())[:120], "reason": f"a workload has at most {wl.MAX_STATEMENTS} statements"}
                    for x in stmts[wl.MAX_STATEMENTS:]]
        stmts = stmts[:wl.MAX_STATEMENTS]
    w = wl.save({"name": name, "description": "Made from statements selected in the Query History / Cluster Monitor / SQL Editor.",
                 "statements": stmts, "settings": {}})
    return {"workload": w["name"], "statements": len(w["statements"]), "skipped": skipped}


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
def query_history_workload_create(refs: list[dict[str, Any]], name: str) -> CallToolResult:
    """Save a new workload (Workload view) of the selected statements, each 6 times a minute (change it there):
    plain reads only; plan cache text, cut SQL, SAS EP calls and writes are left out with the reason. Nothing runs."""
    d = workload_from_refs(refs, name)
    left = f"; {len(d['skipped'])} left out" if d["skipped"] else ""
    return tool_result(f"Workload {d['workload']!r} saved with {d['statements']} statement(s){left}.",
                       {**d, "skipped": d["skipped"][:50]})


def _compare_summary(job: dict[str, Any]) -> str:
    lines = [f"Comparison {job['table']} vs {job['new_table']}: {job['state']}, {job['done_runs']}/{job['total_runs']} runs."]
    for q in job["queries"]:
        if q.get("sides"):  # statements compared (Run all)
            summary = q.get("summary") or {}
            lines.append("- " + ", ".join(f"{s['label']} {(summary.get(s['key']) or {}).get('median_ms', '-')} ms" for s in q["sides"])
                         + (f"; rows {'match' if q['rows_match'] else 'DIFFER'}" if q.get("rows_match") is not None else "")
                         + (f"; error: {q['errors'][0]}" if q.get("errors") else ""))
            continue
        if q.get("old_median_ms") is not None and q.get("new_median_ms") is not None:
            lines.append(f"- {q['old_median_ms']} ms -> {q['new_median_ms']} ms (x{q.get('speedup')}), rows "
                         f"{'match' if q.get('rows_match') else 'DIFFER'}: {' '.join(q['sql'].split())[:100]}")
        elif q.get("errors"):
            lines.append(f"- error: {q['errors'][0]}: {' '.join(q['sql'].split())[:100]}")
    return "\n".join(lines)


# --------------------------------------------------------------- saved comparisons (Saved tab)
# Kept per user in saved_sql.json with their statements (full SQL), so they can be opened and compared again after
# the history has aged out. Everything saved is the server's own: the statements resolved from the refs, the
# figures of the last comparison of these refs, Run all's job and Claude's in-app answer.

@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=False))
def query_history_comparison_save(refs: list[dict[str, Any]], name: str = "", job_id: str | None = None,
                                  question: str | None = None) -> CallToolResult:
    """Save a comparison of 2-4 statements (Saved tab → Saved comparisons): the statements (full SQL, database), the
    figures and plans as compared, Run all's results (``job_id``) and Claude's answer, if any."""
    from . import query_history as qh

    resolved = _resolve_all(refs)
    key = compare_key(refs)
    data = _as_shown(refs)
    job = None
    if job_id:
        try:
            job = compare.status(job_id)
        except LookupError:
            job = None
        if job and job["state"] == "running":
            raise ValueError("Wait for Run all to finish (or stop it) before saving.")
    with qh._answers_lock:
        answer = qh._answers.get(key)
    statements = [{k: s.get(k) for k in ("name", "sql", "database", "stmt", "from", "label", "parameterized", "truncated")}
                  for s in resolved]
    item = saved_sql.add_comparison(name, statements, data, job, dict(answer) if answer else None, question)
    return tool_result(f"Saved «{item['name']}»", {"comparison": item, "comparisons": saved_sql.comparisons()})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_comparison(id: str) -> CallToolResult:  # noqa: A002 - the app's name
    """One saved comparison in full: its statements, the figures and plans as saved, Run all's results, Claude's answer."""
    c = saved_sql.comparison(id)
    if c is None:
        raise LookupError("That saved comparison is gone (deleted in another window?).")
    return tool_result(f"«{c['name']}»: {len(c['statements'])} statements, saved {c['created']}", c)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(idempotentHint=True))
def query_history_comparison_rename(id: str, name: str) -> CallToolResult:  # noqa: A002
    """Rename a saved comparison."""
    ok = saved_sql.rename_comparison(id, name)
    return tool_result("Renamed" if ok else "No such comparison", {"renamed": ok, "comparisons": saved_sql.comparisons()})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=ToolAnnotations(idempotentHint=True, destructiveHint=True))
def query_history_comparison_delete(id: str) -> CallToolResult:  # noqa: A002
    """Delete a saved comparison."""
    ok = saved_sql.delete_comparison(id)
    return tool_result("Deleted" if ok else "No such comparison", {"deleted": ok, "comparisons": saved_sql.comparisons()})
