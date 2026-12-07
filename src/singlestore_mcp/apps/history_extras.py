"""Query History extras: the Trends tab (local durable history) and the Advisor's before/after check.

App-only tools for the Query History page (``query_history.URI``); kept apart from query_history.py.
"""

from __future__ import annotations

from typing import Any

from mcp.types import CallToolResult, ToolAnnotations

from .. import compare, history_store, remote
from ..db import db
from ._core import APP_ONLY, apps, jsonable, tool_result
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


# ------------------------------------------------------------------ compare two statements (Queries list + Saved)
# A side is named by where the page found it: {"key": event key} (a run, or a group's latest run), {"plan_key": …}
# (a plan cache statement) or {"saved": id} (a saved statement); "stmt" (the list's statement key) is optional. The
# server reads the full SQL itself, so "Run both" only ever runs what the history / Saved tab holds.

_PAIR_SQL_CHARS = 20_000      # the SQL sent to the page per side (the diff); longer text is cut
_PAIR_SUMMARY_CHARS = 4_000   # the model-facing text stays small


def _resolve(ref: dict[str, Any]) -> dict[str, Any]:
    from .. import saved_sql
    from . import query_history as qh

    ref = ref or {}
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


def _sigs(ops: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []

    def walk(n: dict[str, Any]) -> None:
        out.append(_sig(n))
        for c in n.get("inputs") or []:
            walk(c)
    for n in ops:
        walk(n)
    return out


def plan_diff(a_ops: list[dict[str, Any]], b_ops: list[dict[str, Any]]) -> dict[str, Any]:
    """Operators (operator + table) one plan has more of than the other. Marks them ``diff`` in the trees."""
    from collections import Counter

    ca, cb = Counter(_sigs(a_ops)), Counter(_sigs(b_ops))
    only_a, only_b = ca - cb, cb - ca

    def mark(ops: list[dict[str, Any]], extra: Counter) -> None:
        left = Counter(extra)

        def walk(n: dict[str, Any]) -> None:
            s = _sig(n)
            if left[s] > 0:
                n["diff"] = True
                left[s] -= 1
            for c in n.get("inputs") or []:
                walk(c)
        for n in ops:
            walk(n)
    mark(a_ops, only_a)
    mark(b_ops, only_b)
    return {"only_a": sorted(only_a.elements()), "only_b": sorted(only_b.elements()), "same": not only_a and not only_b,
            "a_ops": sum(ca.values()), "b_ops": sum(cb.values())}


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


def compare_two(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    sa, sb = _resolve(a), _resolve(b)
    history_store.safe_sync()  # the newest runs too (cheap; at most every 20 s)
    stmts = [sa["stmt"], sb["stmt"]]

    def read(fn: Any) -> dict[str, Any]:
        try:
            return fn(stmts)
        except Exception:  # noqa: BLE001 - the store is a bonus: compare without it
            return {}
    runs, plans, ea, eb = db.parallel(lambda: read(history_store.stmt_stats), lambda: read(history_store.stmt_plans),
                                      lambda: _explain_side(sa), lambda: _explain_side(sb))
    sides = []
    for s, ex in ((sa, ea), (sb, eb)):
        sql = s["sql"]
        sides.append({**{k: v for k, v in s.items() if k != "sql"}, "sql": sql[:_PAIR_SQL_CHARS],
                      "sql_cut": len(sql) > _PAIR_SQL_CHARS, "origin": history_store.origin(sql),
                      "stats": runs.get(s["stmt"]), "plan_cache": plans.get(s["stmt"]),
                      "plan": ex, "run_why_not": _why_not(s, "run")})
    st_a, st_b = sides[0]["stats"] or {}, sides[1]["stats"] or {}
    change = {k: _pct(st_a.get(k), st_b.get(k)) for k in ("runs", "avg_ms", "p95_ms", "max_ms", "rows", "failed")}
    pc_a, pc_b = sides[0]["plan_cache"] or {}, sides[1]["plan_cache"] or {}
    change["plan_avg_ms"] = _pct(pc_a.get("avg_ms"), pc_b.get("avg_ms"))
    diff = (plan_diff(ea["tree"]["operators"], eb["tree"]["operators"]) if ea.get("tree") and eb.get("tree") else None)
    return {"a": sides[0], "b": sides[1], "change": change, "plan_diff": diff, "same_statement": sa["stmt"] == sb["stmt"]}


def _pair_summary(d: dict[str, Any]) -> str:
    lines = []
    for name in ("a", "b"):
        s = d[name]
        st = s["stats"] or {}
        figures = (f"{st['runs']} runs, avg {st['avg_ms'] / 1000:.2f} s, p95 {st['p95_ms'] / 1000:.2f} s"
                   if st else "no stored runs")
        lines.append(f"{name.upper()} ({s['database'] or '-'}; {figures}): "
                     f"{history_store.mask_secrets(' '.join(s['sql'].split()))[:300]}")
    ch = d["change"]
    if ch.get("avg_ms") is not None:
        lines.append(f"B vs A: avg {ch['avg_ms']:+.1f}%" + (f", p95 {ch['p95_ms']:+.1f}%" if ch.get("p95_ms") is not None else ""))
    pd = d["plan_diff"]
    if pd:
        lines.append("Plans: same operators." if pd["same"] else
                     f"Plans differ: only A {', '.join(pd['only_a'][:8]) or '-'}; only B {', '.join(pd['only_b'][:8]) or '-'}")
    else:
        lines += [f"Plan {n.upper()}: {d[n]['plan']['error']}" for n in ("a", "b") if d[n]["plan"].get("error")]
    return "\n".join(lines)[:_PAIR_SUMMARY_CHARS]


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def query_history_compare_two(a: dict[str, Any], b: dict[str, Any]) -> CallToolResult:
    """Two statements side by side: their full SQL, measured figures from the stored history (runs, avg, p95, max,
    rows, failed), plan cache totals and both plans (EXPLAIN JSON: compiled, not run) with the differing operators
    marked. ``a`` / ``b``: {"key": run} | {"plan_key": …} | {"saved": id}, optional "stmt"."""
    data = compare_two(a, b)
    return tool_result(_pair_summary(data), data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=RUNS_QUERIES)
def query_history_compare_two_start(a: dict[str, Any], b: dict[str, Any], runs: int = 3, timeout_s: float = 120) -> CallToolResult:
    """Run statements A and B alternately ``runs`` times each (plain reads only, wrapped in COUNT(*) so no rows are
    sent). Poll query_history_compare_status; stop with query_history_compare_cancel."""
    sa, sb = _resolve(a), _resolve(b)
    for name, s in (("A", sa), ("B", sb)):
        why = _why_not(s, "run")
        if why:
            raise ValueError(f"{name}: {why}")
    from . import query_history as qh

    data = compare.start_pair(qh._strip(sa["sql"]), sa["database"], qh._strip(sb["sql"]), sb["database"], runs, timeout_s)
    return tool_result(f"Started: A and B {data['runs']}× each.", data)


def _compare_summary(job: dict[str, Any]) -> str:
    lines = [f"Comparison {job['table']} vs {job['new_table']}: {job['state']}, {job['done_runs']}/{job['total_runs']} runs."]
    for q in job["queries"]:
        if q.get("old_median_ms") is not None and q.get("new_median_ms") is not None:
            lines.append(f"- {q['old_median_ms']} ms -> {q['new_median_ms']} ms (x{q.get('speedup')}), rows "
                         f"{'match' if q.get('rows_match') else 'DIFFER'}: {' '.join(q['sql'].split())[:100]}")
        elif q.get("errors"):
            lines.append(f"- error: {q['errors'][0]}: {' '.join(q['sql'].split())[:100]}")
    return "\n".join(lines)
