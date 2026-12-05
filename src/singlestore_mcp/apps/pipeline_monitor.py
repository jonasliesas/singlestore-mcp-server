"""Pipeline Monitor app: live status of SingleStore pipelines with controls.

The UI starts/stops/tests pipelines by calling the server's regular
start_pipeline / stop_pipeline / test_pipeline tools, and refreshes through
the app-only ``pipeline_monitor_data`` tool.
"""

from __future__ import annotations

import datetime
import json
import re
from collections import defaultdict
from typing import Any

from mcp.types import CallToolResult, ToolAnnotations

from ..db import db, quote_identifier
from ._core import APP_ONLY, apps, jsonable_rows, register_app, tool_result, with_browser_link

URI = "ui://singlestore/pipeline-monitor.html"
RECENT_BATCHES = 20
READ_ONLY = ToolAnnotations(readOnlyHint=True)

register_app(
    URI,
    "pipeline_monitor.html",
    name="Pipeline Monitor",
    description="Live status of SingleStore pipelines with start/stop/test controls",
)


def _where(database: str | None, column: str = "DATABASE_NAME") -> tuple[str, tuple[Any, ...]]:
    return (f" WHERE {column} = %s", (database,)) if database else ("", ())


def _query(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    return jsonable_rows(db.execute(sql, params)[1])


def collect(database: str | None) -> dict[str, Any]:
    where, params = _where(database)
    # Only selected CONFIG_JSON fields: the full document contains credentials.
    q_pipelines = lambda: _query(  # noqa: E731
        "SELECT DATABASE_NAME, PIPELINE_NAME, STATE,"
        " UNIX_TIMESTAMP(CREATE_TIME) AS CREATE_UNIX, UNIX_TIMESTAMP(ALTER_TIME) AS ALTER_UNIX,"
        " JSON_EXTRACT_STRING(CONFIG_JSON, 'source_type') AS SOURCE_TYPE,"
        " JSON_EXTRACT_STRING(CONFIG_JSON, 'connection_string') AS SOURCE,"
        " JSON_EXTRACT_STRING(CONFIG_JSON, 'table') AS TARGET_TABLE"
        f" FROM information_schema.PIPELINES{where} ORDER BY DATABASE_NAME, PIPELINE_NAME",
        params,
    )
    q_last_batches = lambda: _query(  # noqa: E731
        "SELECT DATABASE_NAME, PIPELINE_NAME, BATCH_ID, BATCH_STATE,"
        " UNIX_TIMESTAMP(START_TIME) AS START_UNIX, BATCH_TIME,"
        " ROWS_INSERTED, ROWS_UPDATED, ROWS_DELETED, ROWS_PER_SEC, MB_STREAMED"
        f" FROM information_schema.PIPELINES_BATCHES_SUMMARY{where}",
        params,
    )
    q_recent = lambda: _query(  # noqa: E731
        "SELECT DATABASE_NAME, PIPELINE_NAME, BATCH_ID, BATCH_STATE, BATCH_ROWS_WRITTEN,"
        " BATCH_TIME, BATCH_START_UNIX_TIMESTAMP FROM ("
        "  SELECT *, ROW_NUMBER() OVER (PARTITION BY DATABASE_NAME, PIPELINE_NAME ORDER BY BATCH_ID DESC) AS rn"
        f"  FROM information_schema.PIPELINES_BATCHES_METADATA{where}"
        f") t WHERE rn <= {RECENT_BATCHES} ORDER BY BATCH_ID",
        params,
    )
    q_errors = lambda: _query(  # noqa: E731
        "SELECT DATABASE_NAME, PIPELINE_NAME, n, ERROR_UNIX_TIMESTAMP, ERROR_TYPE, ERROR_MESSAGE FROM ("
        "  SELECT DATABASE_NAME, PIPELINE_NAME, ERROR_UNIX_TIMESTAMP, ERROR_TYPE, ERROR_MESSAGE,"
        "   COUNT(*) OVER (PARTITION BY DATABASE_NAME, PIPELINE_NAME) AS n,"
        "   ROW_NUMBER() OVER (PARTITION BY DATABASE_NAME, PIPELINE_NAME ORDER BY ERROR_UNIX_TIMESTAMP DESC) AS rn"
        f"  FROM information_schema.PIPELINES_ERRORS{where}"
        ") t WHERE rn = 1",
        params,
    )

    # Progress through the source: file counts for file sources, offset lag for Kafka.
    q_files = lambda: _query(  # noqa: E731
        "SELECT DATABASE_NAME, PIPELINE_NAME, FILE_STATE, COUNT(*) AS n, SUM(FILE_SIZE) AS bytes"
        f" FROM information_schema.PIPELINES_FILES{where} GROUP BY 1, 2, 3",
        params,
    )
    q_kafka = lambda: _query(  # noqa: E731
        "SELECT DATABASE_NAME, PIPELINE_NAME, COUNT(*) AS partitions,"
        " SUM(GREATEST(LATEST_OFFSET - CURSOR_OFFSET, 0)) AS lag, MAX(UPDATED_UNIX_TIMESTAMP) AS updated_unix"
        f" FROM information_schema.PIPELINES_CURSORS{where}{' AND' if where else ' WHERE'} SOURCE_TYPE = 'KAFKA'"
        " GROUP BY 1, 2",
        params,
    )

    # Independent information_schema reads: overlap their round trips.
    pipelines, last_batches, recent, errors, files, kafka = db.parallel(q_pipelines, q_last_batches, q_recent, q_errors, q_files, q_kafka)

    key = lambda r: (r["DATABASE_NAME"], r["PIPELINE_NAME"])  # noqa: E731
    files_by: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"kind": "files", "total": 0, "loaded": 0, "skipped": 0, "pending": 0, "bytes_total": 0, "bytes_loaded": 0}
    )
    for r in files:
        f = files_by[key(r)]
        n, size = int(r["n"] or 0), int(r["bytes"] or 0)
        f["total"] += n
        f["bytes_total"] += size
        state = (r["FILE_STATE"] or "").lower()
        if state == "loaded":
            f["loaded"] += n
            f["bytes_loaded"] += size
        elif state == "skipped":
            f["skipped"] += n
        else:
            f["pending"] += n
    kafka_by = {
        key(r): {
            "kind": "kafka",
            "partitions": int(r["partitions"] or 0),
            "lag": int(r["lag"] or 0),
            "updated_unix": r["updated_unix"],
        }
        for r in kafka
    }

    last_by = {key(r): r for r in last_batches}
    errors_by = {key(r): r for r in errors}
    recent_by: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in recent:
        recent_by[key(r)].append(
            {
                "batch_id": r["BATCH_ID"],
                "state": r["BATCH_STATE"],
                "rows": r["BATCH_ROWS_WRITTEN"],
                "seconds": r["BATCH_TIME"],
                "start_unix": r["BATCH_START_UNIX_TIMESTAMP"],
            }
        )

    items = []
    for p in pipelines:
        k = key(p)
        last = last_by.get(k)
        err = errors_by.get(k)
        items.append(
            {
                "database": p["DATABASE_NAME"],
                "name": p["PIPELINE_NAME"],
                "state": p["STATE"],
                "source_type": p["SOURCE_TYPE"],
                "source": p["SOURCE"],
                "target_table": p["TARGET_TABLE"],
                "created_unix": p["CREATE_UNIX"],
                "altered_unix": p["ALTER_UNIX"],
                "last_batch": None
                if last is None
                else {
                    "batch_id": last["BATCH_ID"],
                    "state": last["BATCH_STATE"],
                    "start_unix": last["START_UNIX"],
                    "seconds": last["BATCH_TIME"],
                    "rows_inserted": last["ROWS_INSERTED"],
                    "rows_updated": last["ROWS_UPDATED"],
                    "rows_deleted": last["ROWS_DELETED"],
                    "rows_per_sec": last["ROWS_PER_SEC"],
                    "mb_streamed": last["MB_STREAMED"],
                },
                "recent_batches": recent_by.get(k, []),
                "progress": kafka_by.get(k) if p["SOURCE_TYPE"] == "KAFKA" else (dict(files_by[k]) if k in files_by else None),
                "error_count": err["n"] if err else 0,
                "last_error": None
                if err is None
                else {"unix": err["ERROR_UNIX_TIMESTAMP"], "type": err["ERROR_TYPE"], "message": err["ERROR_MESSAGE"]},
            }
        )
    return {
        "database": database,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "pipelines": items,
    }


def _summary(data: dict[str, Any]) -> str:
    pipelines = data["pipelines"]
    scope = f"database {data['database']}" if data["database"] else "all databases"
    if not pipelines:
        return f"No pipelines in {scope}."
    lines = [f"{len(pipelines)} pipeline(s) in {scope} (shown in the Pipeline Monitor app):"]
    for p in pipelines:
        line = f"- {p['database']}.{p['name']}: {p['state']} ({p['source_type']})"
        prog = p["progress"]
        if prog and prog["kind"] == "files":
            line += f", {prog['loaded']}/{prog['total']} files loaded"
            if prog["skipped"]:
                line += f" ({prog['skipped']} skipped)"
        elif prog and prog["kind"] == "kafka":
            line += ", caught up" if prog["lag"] == 0 else f", {prog['lag']:,} messages behind"
        if p["last_batch"]:
            line += f", last batch {p['last_batch']['state']}"
        if p["error_count"]:
            line += f", {p['error_count']} error(s); latest: {(p['last_error']['message'] or '')[:160]}"
        lines.append(line)
    return "\n".join(lines)


@apps.tool(resource_uri=URI, title="Pipeline Monitor", annotations=READ_ONLY)
def pipeline_monitor(database: str | None = None) -> CallToolResult:
    """Open an interactive monitor of SingleStore pipelines.

    Shows every pipeline's state, source, latest batch and recent errors, with
    buttons to start, stop and test pipelines and an auto-refresh. Use this
    when the user wants to see or manage pipelines visually.

    The result includes ``browser_url``, which opens this view full-window in
    the user's browser: post it as a clickable link right under the app.

    Args:
        database: Limit to one database. Omit to show pipelines in all databases.
    """
    data = collect(database)
    summary = with_browser_link(_summary(data), data, "pipeline_monitor", {"database": database})
    return tool_result(summary, data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def pipeline_monitor_data(database: str | None = None) -> CallToolResult:
    """Refresh data for the Pipeline Monitor app."""
    data = collect(database)
    return tool_result(_summary(data), data)


# ------------------------------------------------------------------ Create / Edit pipeline (the form)
#
# The form sends its fields (``spec``); the server builds the statement, so what runs is exactly what was previewed.
# Credentials are typed into the form and sent with the apply call only: every preview, result and error message
# shows them as ***, they're never written to a file or a log, and the statements carry the "/* s2-pipeline-form */"
# marker so the Studio's query history store leaves them out. Syntax: docs.singlestore.com 9.0, CREATE PIPELINE
# (clause order: source, CONFIG, CREDENTIALS, BATCH_INTERVAL, MAX_PARTITIONS_PER_BATCH, error handling, INTO TABLE,
# format, column list) and ALTER PIPELINE (SET CONFIG / CREDENTIALS / BATCH_INTERVAL / MAX_PARTITIONS_PER_BATCH /
# MAX_RETRIES_PER_BATCH_PARTITION / MAX_OFFSETS_PER_BATCH_PARTITION (Kafka) / RESOURCE POOL / OFFSETS / STOP_ON_ERROR,
# ENABLE|DISABLE OUT_OF_ORDER OPTIMIZATION, FIELDS …, LINES …), one ALTER statement per change.

FORM_MARKER = "/* s2-pipeline-form */"
MASK = "***"
SOURCES = ("S3", "KAFKA", "FS", "AZURE", "GCS", "LINK")
FORMATS = ("CSV", "JSON", "AVRO", "PARQUET")
ERROR_POLICIES = {"": "", "skip_all": "SKIP ALL ERRORS", "skip_duplicate": "SKIP DUPLICATE KEY ERRORS",
                  "skip_parser": "SKIP PARSER ERRORS", "skip_constraint": "SKIP CONSTRAINT ERRORS",
                  "replace": "REPLACE", "ignore": "IGNORE"}
# Credential keys per source (docs: S3 aws_access_key_id / aws_secret_access_key / aws_session_token / role_arn,
# Azure account_name / account_key, GCS access_id / secret_key; Kafka: SASL / SSL secrets as key-value pairs).
CREDENTIAL_KEYS = {
    "S3": ["aws_access_key_id", "aws_secret_access_key", "aws_session_token", "role_arn"],
    "AZURE": ["account_name", "account_key"],
    "GCS": ["access_id", "secret_key"],
    "KAFKA": ["sasl.username", "sasl.password", "ssl.key.password"],
}
_PATH_RE = re.compile(r"^[\w%$.:\[\]`\-]+$")
_DEFAULT_RE = re.compile(r"^(.*?)\s+DEFAULT\s+('(?:[^'\\]|\\.)*'|-?\d+(?:\.\d+)?|NULL)$", re.I)
_SECRETISH = re.compile(r"password|passwd|secret|token|key|credential", re.I)
_ALTER_FIELDS = ("config", "credentials", "batch_interval", "max_partitions_per_batch", "max_retries_per_batch_partition",
                 "max_offsets_per_batch_partition", "resource_pool", "offsets", "stop_on_error", "out_of_order",
                 "fields_terminated_by", "fields_enclosed_by", "fields_escaped_by", "lines_terminated_by", "lines_starting_by")


def _lit(value: str) -> str:
    """A SQL string literal (backslash escapes, as SingleStore reads them)."""
    s = str(value)
    for a, b in (("\\", "\\\\"), ("'", "\\'"), ("\n", "\\n"), ("\r", "\\r"), ("\t", "\\t"), ("\x00", "\\0")):
        s = s.replace(a, b)
    return f"'{s}'"


def _ident(name: Any, what: str) -> str:
    name = str(name or "").strip().strip("`")
    if not name:
        raise ValueError(f"{what} is required.")
    return quote_identifier(name)


def _int(value: Any, what: str, low: int = 0) -> int | None:
    if value in (None, ""):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} must be a whole number.") from exc
    if n < low:
        raise ValueError(f"{what} must be at least {low}.")
    return n


def _config(text: Any) -> dict[str, Any] | None:
    if text in (None, "") or (isinstance(text, str) and not text.strip()):
        return None
    if isinstance(text, dict):
        return text
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"CONFIG isn't valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("CONFIG must be a JSON object, e.g. {\"region\": \"us-east-1\"}.")
    return value


def _credentials(creds: Any) -> dict[str, str]:
    if not creds:
        return {}
    if not isinstance(creds, dict):
        raise ValueError("Credentials must be key / value pairs.")
    return {str(k).strip(): str(v) for k, v in creds.items() if str(k).strip() and v not in (None, "")}


def _json_lit(obj: dict[str, Any], mask_keys: set[str] | None = None) -> str:
    shown = {k: (MASK if mask_keys is not None and (k in mask_keys or _SECRETISH.search(k)) else v) for k, v in obj.items()}
    return _lit(json.dumps(shown, separators=(", ", ": ")))


def _mapping(text: Any, fmt: str) -> list[str]:
    """``col <- path [DEFAULT literal]`` lines for JSON / Avro / Parquet."""
    out = []
    for raw in str(text or "").replace(",\n", "\n").splitlines():
        line = raw.strip().rstrip(",").strip()
        if not line:
            continue
        if "<-" not in line:
            raise ValueError(f"Mapping line {line!r}: write it as column <- path.")
        col, path = (x.strip() for x in line.split("<-", 1))
        default = ""
        m = _DEFAULT_RE.match(path)
        if m:
            path, default = m.group(1).strip(), f" DEFAULT {m.group(2)}"
        if not _PATH_RE.match(path):
            raise ValueError(f"Mapping line {line!r}: the path may hold letters, digits, _ $ % . : :: [ ] and backticks only.")
        out.append(f"{_ident(col, 'A mapping column')} <- {path}{default}")
    if not out and fmt in ("JSON", "AVRO", "PARQUET"):
        raise ValueError(f"FORMAT {fmt} needs a column mapping (one 'column <- path' per line; Fill from table makes one).")
    return out


def _csv_clause(spec: dict[str, Any]) -> list[str]:
    parts = []
    fields = []
    if spec.get("fields_terminated_by") not in (None, ""):
        fields.append(f"TERMINATED BY {_lit(spec['fields_terminated_by'])}")
    if spec.get("fields_enclosed_by") not in (None, ""):
        fields.append(f"{'OPTIONALLY ' if spec.get('optionally_enclosed') else ''}ENCLOSED BY {_lit(spec['fields_enclosed_by'])}")
    if spec.get("fields_escaped_by") not in (None, ""):
        fields.append(f"ESCAPED BY {_lit(spec['fields_escaped_by'])}")
    if fields:
        parts.append("FIELDS " + " ".join(fields))
    lines = []
    if spec.get("lines_starting_by") not in (None, ""):
        lines.append(f"STARTING BY {_lit(spec['lines_starting_by'])}")
    if spec.get("lines_terminated_by") not in (None, ""):
        lines.append(f"TERMINATED BY {_lit(spec['lines_terminated_by'])}")
    if lines:
        parts.append("LINES " + " ".join(lines))
    ignore = _int(spec.get("ignore_lines"), "IGNORE … LINES")
    if ignore:
        parts.append(f"IGNORE {ignore} LINES")
    cols = [c.strip() for c in str(spec.get("columns") or "").replace("\n", ",").split(",") if c.strip()]
    if cols:
        parts.append("(" + ", ".join(_ident(c, "A column") for c in cols) + ")")
    return parts


def build_create(spec: dict[str, Any], masked: bool = True) -> str:
    """CREATE PIPELINE from the form's fields; ``masked``: credentials (and secret-looking CONFIG keys) as ***."""
    source = str(spec.get("source") or "").upper()
    if source not in SOURCES:
        raise ValueError(f"Source must be one of {', '.join(SOURCES)}.")
    fmt = str(spec.get("format") or "CSV").upper()
    if fmt not in FORMATS:
        raise ValueError(f"Format must be one of {', '.join(FORMATS)}.")
    location = str(spec.get("location") or "").strip()
    if not location:
        raise ValueError("The source location is required (bucket/path, host:port/topic, folder or container/path).")
    head = "CREATE OR REPLACE PIPELINE" if spec.get("replace") else "CREATE PIPELINE"
    lines = [f"{head} {_ident(spec.get('name'), 'The pipeline name')} AS"]
    if source == "LINK":
        lines.append(f"LOAD DATA LINK {_ident(spec.get('link'), 'The link name')} {_lit(location)}")
    else:
        lines.append(f"LOAD DATA {source} {_lit(location)}")
        config = _config(spec.get("config"))
        if config:
            lines.append(f"CONFIG {_json_lit(config, set() if masked else None)}")
        creds = _credentials(spec.get("credentials"))
        if creds:
            lines.append(f"CREDENTIALS {_json_lit(creds, set(creds) if masked else None)}")
    bi = _int(spec.get("batch_interval"), "BATCH_INTERVAL")
    if bi is not None:
        lines.append(f"BATCH_INTERVAL {bi}")
    mp = _int(spec.get("max_partitions_per_batch"), "MAX_PARTITIONS_PER_BATCH", 1)
    if mp is not None:
        lines.append(f"MAX_PARTITIONS_PER_BATCH {mp}")
    policy = str(spec.get("errors") or "")
    if policy not in ERROR_POLICIES:
        raise ValueError(f"Error handling must be one of {', '.join(k or '(none)' for k in ERROR_POLICIES)}.")
    if ERROR_POLICIES[policy]:
        lines.append(ERROR_POLICIES[policy])
    lines.append(f"INTO TABLE {_ident(spec.get('table'), 'The target table')}")
    if fmt == "CSV":
        lines += _csv_clause(spec)
    else:
        mapping = _mapping(spec.get("mapping"), fmt)
        fmt_line = f"FORMAT {fmt}"
        if fmt == "AVRO" and str(spec.get("avro_registry") or "").strip():
            fmt_line += f" SCHEMA REGISTRY {_lit(str(spec['avro_registry']).strip())}"
        lines.append(fmt_line + " (")
        lines.append(",\n".join(f"  {m}" for m in mapping))
        lines.append(")")
    return "\n".join(lines)


def build_alter(spec: dict[str, Any], masked: bool = True) -> list[str]:
    """ALTER PIPELINE statements for the fields the form changed (``spec["changes"]``: field -> new value)."""
    name = _ident(spec.get("name"), "The pipeline name")
    changes = spec.get("changes") or {}
    unknown = [k for k in changes if k not in _ALTER_FIELDS]
    if unknown:
        raise ValueError(f"These can't be changed with ALTER PIPELINE: {', '.join(unknown)}. Recreate the pipeline for them.")
    out = []
    p = f"ALTER PIPELINE {name}"
    for field in _ALTER_FIELDS:
        if field not in changes:
            continue
        v = changes[field]
        if field == "config":
            config = _config(v) or {}
            out.append(f"{p} SET CONFIG {_json_lit(config, set() if masked else None)}")
        elif field == "credentials":
            creds = _credentials(v)
            if creds:
                out.append(f"{p} SET CREDENTIALS {_json_lit(creds, set(creds) if masked else None)}")
        elif field in ("batch_interval", "max_partitions_per_batch", "max_retries_per_batch_partition", "max_offsets_per_batch_partition"):
            n = _int(v, field.upper(), 0 if field == "batch_interval" else 1)
            if n is not None:
                out.append(f"{p} SET {field.upper()} {n}")
        elif field == "resource_pool":
            out.append(f"{p} SET RESOURCE POOL {_ident(v, 'The resource pool')}")
        elif field == "offsets":
            if str(v).upper() not in ("EARLIEST", "LATEST"):
                raise ValueError("Offsets: EARLIEST or LATEST.")
            out.append(f"{p} SET OFFSETS {str(v).upper()}")
        elif field == "stop_on_error":
            if str(v).upper() not in ("ON", "OFF", "NONE"):
                raise ValueError("STOP_ON_ERROR: ON, OFF or NONE.")
            out.append(f"{p} SET STOP_ON_ERROR {str(v).upper()}")
        elif field == "out_of_order":
            out.append(f"{p} {'ENABLE' if v else 'DISABLE'} OUT_OF_ORDER OPTIMIZATION")
        elif field.startswith("fields_"):
            kind = field.removeprefix("fields_").replace("_by", "").upper()
            out.append(f"{p} FIELDS {kind} BY {_lit(v or '')}")
        elif field.startswith("lines_"):
            kind = field.removeprefix("lines_").replace("_by", "").upper()
            out.append(f"{p} LINES {kind} BY {_lit(v or '')}")
    if not out:
        raise ValueError("Nothing changed.")
    return out


def _secrets_of(spec: dict[str, Any]) -> list[str]:
    vals = list(_credentials(spec.get("credentials")).values())
    vals += list(_credentials((spec.get("changes") or {}).get("credentials")).values())
    for src in (spec.get("config"), (spec.get("changes") or {}).get("config")):
        try:
            cfg = _config(src) or {}
        except ValueError:
            cfg = {}
        vals += [str(v) for k, v in cfg.items() if _SECRETISH.search(str(k)) and v not in (None, "")]
    return sorted({v for v in vals if len(v) >= 3}, key=len, reverse=True)


def mask_text(text: str, spec: dict[str, Any]) -> str:
    """``text`` (an error message) with every credential value of ``spec`` replaced by ***."""
    for secret in _secrets_of(spec):
        for form in (secret, _lit(secret)[1:-1], json.dumps(secret)[1:-1]):
            text = text.replace(form, MASK)
    return text


def _statements(spec: dict[str, Any], mode: str, masked: bool) -> list[str]:
    if mode == "create":
        return [build_create(spec, masked)]
    if mode == "alter":
        return build_alter(spec, masked)
    raise ValueError("mode must be create or alter.")


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def pipeline_form_preview(spec: dict[str, Any], mode: str = "create") -> CallToolResult:
    """The statement(s) the Create / Edit pipeline form would run, credentials shown as *** (nothing runs)."""
    try:
        stmts = _statements(spec, mode, masked=True)
    except ValueError as exc:
        raise ValueError(mask_text(str(exc), spec)) from None
    sql = ";\n\n".join(stmts) + ";"
    return tool_result(f"{len(stmts)} statement(s) (nothing ran).", {"sql": sql, "statements": stmts, "mode": mode})


@apps.tool(resource_uri=URI, visibility=APP_ONLY,
           annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False))
def pipeline_form_apply(spec: dict[str, Any], mode: str = "create", confirm: bool = False, test: bool = False) -> CallToolResult:
    """Run the Create / Edit pipeline form's statement(s) after the user confirmed them in the app (``confirm``).

    ``test`` (create): TEST PIPELINE … LIMIT 10 right after creating it (a failed test is recorded in the pipeline's
    error history). The pipeline is created stopped; Start is a separate step in the monitor."""
    if not confirm:
        raise ValueError("Not run: the pipeline form must be confirmed in the app first.")
    from .. import server_impl

    database = str(spec.get("database") or "").strip() or None
    try:
        stmts = _statements(spec, mode, masked=False)
        shown = _statements(spec, mode, masked=True)
    except ValueError as exc:
        raise ValueError(mask_text(str(exc), spec)) from None
    done = []
    for real, masked_sql in zip(stmts, shown):
        try:
            if mode == "create":
                server_impl.create_pipeline(f"{FORM_MARKER} {real}", database=database)
            else:
                server_impl.alter_pipeline(f"{FORM_MARKER} {real}", database=database)
        except Exception as exc:  # noqa: BLE001 - reported with the credentials masked
            msg = mask_text(str(exc), spec)
            raise ValueError(f"{msg}\n(statement {len(done) + 1} of {len(stmts)}; {len(done)} ran before it)") from None
        done.append(masked_sql)
    result: dict[str, Any] = {"mode": mode, "ran": done, "database": database, "name": spec.get("name")}
    if mode == "create" and test:
        try:
            t = server_impl.test_pipeline(str(spec.get("name")).strip().strip("`"), database=database, limit=10)
            result["test"] = {"columns": t["columns"], "rows": t["rows"][:10]}
        except Exception as exc:  # noqa: BLE001
            result["test_error"] = mask_text(str(exc), spec)
    verb = "Created" if mode == "create" else "Altered"
    return tool_result(f"{verb} pipeline {spec.get('name')} ({len(done)} statement(s)).", result)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def pipeline_form_load(pipeline_name: str, database: str) -> CallToolResult:
    """An existing pipeline's alterable settings for the Edit form (credentials never: only whether there are any)."""
    rows = _query(
        "SELECT STATE, CONFIG_JSON FROM information_schema.PIPELINES WHERE DATABASE_NAME = %s AND PIPELINE_NAME = %s",
        (database, pipeline_name),
    )
    if not rows:
        raise LookupError(f"No pipeline {database}.{pipeline_name}.")
    raw = rows[0]["CONFIG_JSON"]
    try:
        cfg = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except ValueError:
        cfg = {}
    inner = cfg.get("config")
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            inner = None
    config = {k: (MASK if _SECRETISH.search(str(k)) else v) for k, v in inner.items()} if isinstance(inner, dict) else None
    keep = ("source_type", "connection_string", "table", "data_format", "batch_interval", "max_partitions_per_batch",
            "max_retries_per_batch_partition", "max_offsets_per_batch_partition", "resource_pool", "stop_on_error",
            "enable_out_of_order_optimization", "fields_terminated_by", "fields_enclosed_by", "fields_escaped_by",
            "lines_terminated_by", "lines_starting_by", "load_error_policy", "ignore_lines", "link")
    data = {k: cfg.get(k) for k in keep}
    data.update({"name": pipeline_name, "database": database, "state": rows[0]["STATE"], "config": config,
                 "has_credentials": cfg.get("credentials") not in (None, "", "null")})
    return tool_result(f"Settings of {database}.{pipeline_name}", data)


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def pipeline_form_columns(database: str, table: str) -> CallToolResult:
    """The target table's columns, for the form's column list / mapping (Fill from table)."""
    rows = _query(
        "SELECT COLUMN_NAME, COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s"
        " ORDER BY ORDINAL_POSITION",
        (database, table),
    )
    if not rows:
        raise LookupError(f"No table {database}.{table} (names are case-sensitive).")
    cols = [{"name": r["COLUMN_NAME"], "type": r["COLUMN_TYPE"]} for r in rows]
    return tool_result(f"{len(cols)} column(s) in {database}.{table}", {"columns": cols, "credential_keys": CREDENTIAL_KEYS})


@apps.tool(resource_uri=URI, visibility=APP_ONLY, annotations=READ_ONLY)
def pipeline_errors(pipeline_name: str, database: str, limit: int = 25) -> CallToolResult:
    """Most recent errors for one pipeline, for the Pipeline Monitor app."""
    rows = _query(
        "SELECT ERROR_UNIX_TIMESTAMP, ERROR_TYPE, ERROR_CODE, ERROR_KIND, ERROR_MESSAGE, BATCH_ID,"
        " LOAD_DATA_LINE_NUMBER, LOAD_DATA_LINE, HOST, PARTITION"
        " FROM information_schema.PIPELINES_ERRORS WHERE DATABASE_NAME = %s AND PIPELINE_NAME = %s"
        f" ORDER BY ERROR_UNIX_TIMESTAMP DESC LIMIT {max(1, min(int(limit), 200))}",
        (database, pipeline_name),
    )
    return tool_result(f"{len(rows)} recent error(s) for {database}.{pipeline_name}", {"errors": rows})
