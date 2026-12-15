"""Audit log of the hub: sign-ins, sign-outs, Studio starts and stops, admin actions - and what users do in Studio.

JSON lines in ``<data>/hub/audit.jsonl`` and on stderr as ``audit {json}`` (picked up by the cluster's log
collector). Only names, addresses, reasons, counts and - for user actions, by the SQL mode - statement text; never a
password, code, token, cookie or key. ``record`` drops any field whose name looks like a secret, as a second line of
defence. The format is documented in deploy/ADMIN-GUIDE.md ("Audit log").

User actions come from each user's Studio (``audit_events``) over its stdout, which only the hub reads; the hub
adds the time and the user (the Studio can't choose them), keeps or drops the event by the audit level, and logs the
statement text by the SQL mode. The level and the SQL mode start from STUDIO_AUDIT_LEVEL / STUDIO_AUDIT_SQL and an
admin can change them on the admin page (kept in ``audit-settings.json`` next to the log, so they survive restarts).

Rotation (STUDIO_AUDIT_ROTATE: daily, weekly or monthly, UTC): when a new period starts, the file of the last one
becomes ``audit-<period>.jsonl`` (``2026-12-15``, ``2026-W51`` or ``2026-12``); the newest STUDIO_AUDIT_KEEP of those
files are kept, older ones deleted. An admin can change both on the admin page too.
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
ROTATIONS = ("daily", "weekly", "monthly")
KEEP_MAX = 3650
TRUNCATE_AT = 200
FULL_MAX = 20_000
READ_REPEAT_S = 60          # the same read by the same user within this many seconds is logged once
_STUDIO_FIELDS = ("source", "tool", "kind", "ok", "ms", "connection", "args", "error", "text_field")


class Audit:
    def __init__(self, path: Path, echo: bool = True, level: str = "changes", sql: str = "truncated",
                 rotate: str = "daily", keep: int = 90) -> None:
        self.path = path
        self.echo = echo
        path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path = path.with_name("audit-settings.json")
        self.defaults = {"level": level if level in LEVELS else "changes", "sql": sql if sql in SQL_MODES else "truncated",
                         "rotate": rotate if rotate in ROTATIONS else "daily", "keep": _keep(keep, 90)}
        self.level, self.sql = self.defaults["level"], self.defaults["sql"]
        self.rotate, self.keep = self.defaults["rotate"], self.defaults["keep"]
        self.changed_by, self.changed_at = "", ""
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if saved.get("level") in LEVELS:
                self.level = saved["level"]
            if saved.get("sql") in SQL_MODES:
                self.sql = saved["sql"]
            if saved.get("rotate") in ROTATIONS:
                self.rotate = saved["rotate"]
            if saved.get("keep") is not None:
                self.keep = _keep(saved["keep"], self.keep)
            self.changed_by, self.changed_at = str(saved.get("by") or ""), str(saved.get("at") or "")
        except (OSError, ValueError, AttributeError):
            pass
        self._seen: dict[tuple[str, str], float] = {}
        self._period = ""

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
            self._rotate(_period(datetime.datetime.now(datetime.UTC), self.rotate))
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        if self.echo:
            print(f"audit {line}", file=sys.stderr, flush=True)
        return entry

    def _rotate(self, now: str) -> None:
        """a new file when a new period starts; only the newest ``keep`` old files stay (called under the lock)"""
        if self._period == now:
            return
        try:
            if self.path.exists():
                last = _period(datetime.datetime.fromtimestamp(self.path.stat().st_mtime, datetime.UTC), self.rotate)
                if last != now:
                    dest = self.path.with_name(f"{self.path.stem}-{last}{self.path.suffix}")
                    n = 1
                    while dest.exists():  # the same period's file already there (e.g. the rotation changed): add one
                        n += 1
                        dest = self.path.with_name(f"{self.path.stem}-{last}.{n}{self.path.suffix}")
                    self.path.rename(dest)
            self._prune()
        except OSError:
            pass
        self._period = now

    def old_files(self) -> list[Path]:
        """the rotated files, newest first"""
        files = [p for p in self.path.parent.glob(f"{self.path.stem}-*{self.path.suffix}") if p != self.path]
        return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)

    def _prune(self) -> None:
        for old in self.old_files()[self.keep:]:
            old.unlink(missing_ok=True)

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
        try:
            files = len(self.old_files())
        except OSError:
            files = 0
        return {"level": self.level, "sql": self.sql, "rotate": self.rotate, "keep": self.keep, "defaults": dict(self.defaults),
                "changed_by": self.changed_by, "changed_at": self.changed_at, "old_files": files}

    def change(self, level: str, sql: str, by: str, rotate: str | None = None, keep: Any = None) -> bool:
        """an admin sets the level, the SQL mode, the rotation and how many old files stay (logged; kept across
        restarts). False: nothing changed."""
        rotate = rotate or self.rotate
        keep = self.keep if keep in (None, "") else _keep(keep, -1)
        if level not in LEVELS or sql not in SQL_MODES or rotate not in ROTATIONS or keep < 1:
            raise ValueError("unknown audit level, SQL mode or rotation, or a number of files outside 1-3650")
        new = {"level": level, "sql": sql, "rotate": rotate, "keep": keep}
        before = {"level": self.level, "sql": self.sql, "rotate": self.rotate, "keep": self.keep}
        if new == before:
            return False
        self.level, self.sql, self.rotate, self.keep = level, sql, rotate, keep
        self.changed_by, self.changed_at = by, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            self.settings_path.write_text(json.dumps({**new, "by": by, "at": self.changed_at}), encoding="utf-8")
        except OSError:
            pass
        self.record("audit_settings_changed", by=by, **new, **{f"{k}_before": v for k, v in before.items() if new[k] != v})
        with _lock:
            self._period = ""                # the new rotation / number of files applies from the next line on
            try:
                self._prune()
            except OSError:
                pass
        return True

    # ---- reading -----------------------------------------------------------------------------------------------
    def tail(self, n: int = 50) -> list[dict[str, Any]]:
        if n <= 0:
            return []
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


def _keep(v: Any, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return n if 1 <= n <= KEEP_MAX else default


def _period(at: datetime.datetime, rotate: str) -> str:
    """the period ``at`` falls in: 2026-12-15 (daily), 2026-W51 (ISO week) or 2026-12 (monthly)"""
    if rotate == "weekly":
        y, w, _ = at.isocalendar()
        return f"{y}-W{w:02d}"
    if rotate == "monthly":
        return at.strftime("%Y-%m")
    return at.strftime("%Y-%m-%d")
