"""A SAS Viya user's activity during a test capture, to put next to what SingleStore ran in the same seconds.

A VA report (or any SAS client) runs CAS actions in the user's CAS session; the CAS server sends SQL to SingleStore
with the caslib's SingleStore user, not the VA user's, so the only link between the two sides is the time. Two
read-only sources on SAS Viya say what a given user did when (checked on Zeus, 2026-12-05):

- the CAS server's REST sessions list (``GET /<cas server>-http/cas/sessions``): every session with its user, its
  ``actionCount`` and its ``activeAction`` (the action running, or the last one). Read every ``POLL_S`` during the
  capture: a session whose count went up ran that many actions in those seconds, and the active action names one of
  them. Needs an account that sees other users' sessions (an administrator's does; others see only their own).
- the audit service (``GET /audit/entries``, filtered by user and time; near real time): VA's data queries
  (``reportData`` create, one per object refresh), CAS table events (create / drop / update / promote / load, with
  the session and the table - VA's temporary aggregation tables among them), report opens and saves.

Neither has the CAS action *text* or each action's own timing; that would need the CAS server's action log
(the ``App.cas.actions`` logger above Info, an administrator's change; see ROADMAP.md). Nothing here changes Viya.
"""

from __future__ import annotations

import datetime
import threading
import time
from typing import Any
from urllib.parse import quote

POLL_S = 2.0
MAX_EVENTS = 3000


def _epoch(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(path: str) -> tuple[int, Any]:
    from . import sas_rest

    status, body, _ = sas_rest.request("GET", f"{sas_rest._base()}{path}", timeout=30)
    return status, body


def _cas_server() -> str:
    from . import sas_viya

    return sas_viya.settings().get("cas_server") or "cas-shared-default"


class Watch:
    """The CAS sessions of one user, read every ``POLL_S`` in a thread of its own; ``finish`` adds the audit's
    entries of the same period and returns the events, oldest first."""

    def __init__(self, user: str) -> None:
        self.user = user.strip()
        self.events: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.counts: dict[str, int] = {}
        self.saw_user = False
        self.saw_others = False
        self.polls = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.started = time.time()

    def start(self) -> None:
        self.started = time.time()
        self._thread = threading.Thread(target=self._run, name="viya-activity", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            self.poll()
            if self._stop.wait(POLL_S):
                return

    def poll(self) -> None:
        try:
            status, body = _get(f"/{_cas_server()}-http/cas/sessions")
        except Exception as exc:  # noqa: BLE001 - one missed read; said once
            self._error(f"CAS sessions: {str(exc)[:200]}")
            return
        if status != 200 or not isinstance(body, list):
            self._error(f"CAS sessions: HTTP {status}")
            return
        self.polls += 1
        now = time.time()
        for s in body:
            if not isinstance(s, dict):
                continue
            if s.get("user") != self.user:
                self.saw_others = self.saw_others or s.get("user") not in (None, "")
                continue
            self.saw_user = True
            sid = str(s.get("uuid") or s.get("id") or "")
            n = int(s.get("actionCount") or 0)
            before = self.counts.get(sid)
            self.counts[sid] = n
            if before is None:
                if self.polls > 1:  # a session opened during the capture
                    self._add({"at": now, "side": "viya", "source": "CAS session",
                               "what": f"session opened: {s.get('name') or sid[:8]}".strip(),
                               "detail": f"{n} action(s) so far; last {s.get('activeAction') or '-'}", "session": sid[:8]})
                continue
            if n > before:
                self._add({"at": now, "side": "viya", "source": "CAS session", "what": s.get("activeAction") or "action",
                           "detail": f"{n - before} action(s) in the last {POLL_S:g} s (session {sid[:8]})", "session": sid[:8],
                           "actions": n - before})

    def _error(self, msg: str) -> None:
        if msg not in self.errors and len(self.errors) < 5:
            self.errors.append(msg)

    def _add(self, e: dict[str, Any]) -> None:
        if len(self.events) < MAX_EVENTS:
            self.events.append(e)

    def audit(self, since: float, until: float) -> None:
        """The audit's entries of the user in the period (a few pages at most)."""
        f = f"and(eq(user,'{self.user}'),ge(timeStamp,'{_iso(since - 2)}'),le(timeStamp,'{_iso(until + 5)}'))"
        start = 0
        while start < MAX_EVENTS:
            try:
                status, body = _get(f"/audit/entries?filter={quote(f)}&sortBy=timeStamp:ascending&start={start}&limit=500")
            except Exception as exc:  # noqa: BLE001
                self._error(f"Audit: {str(exc)[:200]}")
                return
            if status != 200 or not isinstance(body, dict):
                self._error(f"Audit: HTTP {status}" + (" (your SAS account may not read other users' audit entries)"
                                                       if status in (401, 403) else ""))
                return
            items = body.get("items") or []
            for i in items:
                at = _epoch(i.get("timeStamp"))
                if at is None or (i.get("application") == "SASLogon" and i.get("action") == "login"):
                    continue
                p = i.get("properties") or {}
                http = i.get("httpContext") or {}
                detail = p.get("objectPath") or p.get("objectName") or p.get("table") or ""
                if i.get("application") == "reportData":
                    detail = f"{p.get('referringApplication') or ''} data query"
                    q = str(http.get("queryString") or "")
                    seq = next((x.split("=", 1)[1] for x in q.split("&") if x.startswith("sequence=")), None)
                    if seq:
                        detail += f" #{seq}"
                if p.get("sessionId"):
                    detail += f" (session {str(p['sessionId'])[:8]})"
                self._add({"at": at, "side": "viya", "source": "Audit", "what": f"{i.get('application')} {i.get('action')}",
                           "detail": detail.strip(), "session": str(p.get("sessionId") or "")[:8] or None})
            if len(items) < 500:
                return
            start += 500

    def finish(self, since: float, until: float) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(POLL_S + 35)
        self.audit(since, until)
        notes = []
        if not self.saw_user and self.polls:
            notes.append(f"No CAS session of {self.user} was seen during the test"
                         + ("." if self.saw_others else ": your SAS account may only see its own CAS sessions "
                                                         "(administrators see everyone's)."))
        self.events.sort(key=lambda e: e["at"])
        return {"user": self.user, "events": self.events, "errors": self.errors, "notes": notes,
                "sessions": len(self.counts), "polls": self.polls}
