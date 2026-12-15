"""Audit log of the hub: sign-ins, sign-outs, Studio starts and stops, admin actions - and what users do in Studio.

JSON lines in ``<data>/hub/audit.jsonl`` and on stderr as ``audit {json}`` (picked up by the cluster's log
collector). Only names, addresses, reasons, counts and - for user actions, by the SQL mode - statement text; never a
password, code, token, cookie or key. ``record`` drops any field whose name looks like a secret, as a second line of
defence. The format is documented in deploy/ADMIN-GUIDE.md ("Audit log").

User actions come from each user's Studio (``audit_events``) over its stdout, which only the hub reads; the hub
adds the time and the user (the Studio can't choose them), keeps or drops the event by the audit level, and logs the
statement text by the SQL mode. The level and the SQL mode start from STUDIO_AUDIT_LEVEL / STUDIO_AUDIT_SQL and an
admin can change them on the admin page (kept in ``audit-settings.json`` next to the log, so they survive restarts).

The file is started anew each day (UTC): the day before becomes ``audit-YYYY-MM-DD.jsonl``; files older than
STUDIO_AUDIT_KEEP_DAYS are deleted.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

_SECRET_WORDS = ("token", "secret", "password", "code", "verifier", "cookie", "key", "authorization")
_lock = threading.Lock()

# Audit levels, least to most. Hub events (sign-in, admin, Studio start/stop ...) are logged at every level.
LEVELS = ("security", "changes", "everything")
LEVEL_KINDS = {"security": {"security"},
               "changes": {"security", "delete", "change", "run"},
               "everything": {"security", "delete", "change", "run", "ask", "read"}}
SQL_MODES = ("full", "truncated", "fingerprint")
TRUNCATE_AT = 200
FULL_MAX = 20_000
READ_REPEAT_S = 60          # the same read by the same user within this many seconds is logged once
_STUDIO_FIELDS = ("source", "tool", "kind", "ok", "ms", "connection", "args", "error", "text_field")


class Audit:
    def __init__(self, path: Path, echo: bool = True, level: str = "changes", sql: str = "truncated",
                 keep_days: int = 90) -> None:
        self.path = path
        self.echo = echo
        self.keep_days = max(1, int(keep_days))
        path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path = path.with_name("audit-settings.json")
        self.default_level = level if level in LEVELS else "changes"
        self.default_sql = sql if sql in SQL_MODES else "truncated"
        self.level, self.sql, self.changed_by, self.changed_at = self.default_level, self.default_sql, "", ""
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if saved.get("level") in LEVELS:
                self.level = saved["level"]
            if saved.get("sql") in SQL_MODES:
                self.sql = saved["sql"]
            self.changed_by, self.changed_at = str(saved.get("by") or ""), str(saved.get("at") or "")
        except (OSError, ValueError, AttributeError):
            pass
        self._seen: dict[tuple[str, str], float] = {}
        self._day = ""

    # ---- writing -----------------------------------------------------------------------------------------------
    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event}
        for k, v in fields.items():
            if any(w in k.lower() for w in _SECRET_WORDS):
                continue
            if isinstance(v, dict):
                entry[k] = {str(a): (b if isinstance(b, (int, float, bool)) or b is None else str(b)[:300])
                            for a, b in list(v.items())[:30] if not any(w in str(a).lower() for w in _SECRET_WORDS)}
            elif k == "text":
                entry[k] = str(v)[:FULL_MAX]
            else:
                entry[k] = v if isinstance(v, (int, float, bool)) or v is None else str(v)[:300]
        line = json.dumps(entry, ensure_ascii=False)
        with _lock:
            self._rotate(entry["ts"][:10])
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        if self.echo:
            print(f"audit {line}", file=sys.stderr, flush=True)
        return entry

    def _rotate(self, today: str) -> None:
        """a new file each UTC day; old files past keep_days deleted (called under the lock)"""
        if self._day == today:
            return
        try:
            if self.path.exists():
                day = datetime.datetime.fromtimestamp(self.path.stat().st_mtime, datetime.UTC).strftime("%Y-%m-%d")
                if day != today:
                    dest = self.path.with_name(f"{self.path.stem}-{day}{self.path.suffix}")
                    if not dest.exists():
                        self.path.rename(dest)
            cutoff = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=self.keep_days)).strftime("%Y-%m-%d")
            for old in self.path.parent.glob(f"{self.path.stem}-????-??-??{self.path.suffix}"):
                if old.stem[-10:] < cutoff:
                    old.unlink(missing_ok=True)
        except OSError:
            pass
        self._day = today

    # ---- user actions from a Studio ----------------------------------------------------------------------------
    def studio_event(self, user: str, data: Any) -> dict[str, Any] | None:
        """one ``STUDIO-AUDIT`` event of ``user``'s Studio: logged as an ``action`` when the level keeps its kind"""
        if not isinstance(data, dict):
            return None
        kind = str(data.get("kind") or "change")
        if kind not in LEVEL_KINDS["everything"]:
            kind = "change"
        if kind not in LEVEL_KINDS[self.level]:
            return None
        fields: dict[str, Any] = {k: data[k] for k in _STUDIO_FIELDS if k in data}
        fields["kind"] = kind
        text = data.get("text")
        if isinstance(text, str) and text:
            fields["text_fp"] = str(data.get("text_fp") or "")[:32] or hashlib.sha256(text.encode()).hexdigest()[:16]
            if self.sql == "full":
                fields["text"] = text
            elif self.sql == "truncated":
                fields["text"] = text if len(text) <= TRUNCATE_AT else text[:TRUNCATE_AT] + "…"
                if len(text) > TRUNCATE_AT:
                    fields["text_length"] = len(text)
            else:
                fields["text_length"] = len(text)
        if kind in ("read", "ask") and not self._first(user, fields):
            return None
        return self.record("action", user=user, **fields)

    def _first(self, user: str, fields: dict[str, Any]) -> bool:
        """a read the user made in the last READ_REPEAT_S seconds isn't logged again (views refresh themselves)"""
        key = (user, json.dumps([fields.get("tool"), fields.get("args"), fields.get("text_fp")], sort_keys=True, default=str))
        now = time.monotonic()
        with _lock:
            if now - self._seen.get(key, -1e9) < READ_REPEAT_S:
                return False
            self._seen[key] = now
            if len(self._seen) > 20_000:
                self._seen = {k: t for k, t in self._seen.items() if now - t < READ_REPEAT_S}
        return True

    # ---- settings ----------------------------------------------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        return {"level": self.level, "sql": self.sql, "default_level": self.default_level, "default_sql": self.default_sql,
                "changed_by": self.changed_by, "changed_at": self.changed_at, "keep_days": self.keep_days}

    def change(self, level: str, sql: str, by: str) -> bool:
        """an admin sets the level and the SQL mode (logged; kept across restarts). False: nothing changed."""
        if level not in LEVELS or sql not in SQL_MODES:
            raise ValueError("unknown audit level or SQL mode")
        if (level, sql) == (self.level, self.sql):
            return False
        before = {"level": self.level, "sql": self.sql}
        self.level, self.sql = level, sql
        self.changed_by, self.changed_at = by, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            self.settings_path.write_text(json.dumps({"level": level, "sql": sql, "by": by, "at": self.changed_at}),
                                          encoding="utf-8")
        except OSError:
            pass
        self.record("audit_settings_changed", by=by, level=level, sql=sql, level_before=before["level"],
                    sql_before=before["sql"])
        return True

    # ---- reading -----------------------------------------------------------------------------------------------
    def tail(self, n: int = 50) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()[-n:]
        except OSError:
            return []
        out = []
        for line in reversed(lines):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out
