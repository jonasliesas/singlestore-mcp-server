"""Every cluster connection goes through db.open_connection (offline): it gets the shared timeouts, the bounded
login (netguard.CONNECT_DEADLINE_S) and the socket watch, so a network break never hangs a side connection
(compare / workload kill, Query History profile, the standby's connections, the repository, Test connection)."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from singlestore_mcp import compare, connections, netguard, repository
from singlestore_mcp import db as db_mod

SRC = Path(__file__).resolve().parents[1] / "src" / "singlestore_mcp"
# db.open_connection itself; the notebook kernel's bridge runs in the kernel process (its own network options).
ALLOWED = {"db.py", "notebook_bridge.py"}


def test_no_direct_driver_connects() -> None:
    pattern = re.compile(r"\b(s2|_s2|singlestoredb)\.connect\(")
    offenders = [f"{p.relative_to(SRC)}:{n}" for p in SRC.rglob("*.py") if p.name not in ALLOWED
                 for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if pattern.search(line)]
    assert not offenders, f"connect through db.open_connection instead: {offenders}"


@pytest.fixture
def hanging(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """A login that never finishes (half-open network) and a short connect deadline."""
    gate = threading.Event()

    def connect(**kw: Any) -> Any:
        gate.wait(10)
        raise OSError("released")

    monkeypatch.setattr(db_mod.s2, "connect", connect)
    monkeypatch.setattr(netguard, "CONNECT_DEADLINE_S", 0.3)
    monkeypatch.setattr(connections, "active", lambda: object())
    monkeypatch.setattr(connections, "connect_kwargs", lambda p, password=None: {"host": "h"})
    yield gate
    gate.set()


@pytest.mark.parametrize("call", [
    lambda: compare._connect(None),
    lambda: compare._kill(123, "job"),
    lambda: repository.Repository({"host": "h"}, "SSSTUDIO", Path("."))._cursor(),
], ids=["compare connect", "compare kill", "repository"])
def test_a_hanging_login_gives_up_after_the_deadline(hanging, call) -> None:
    started = time.monotonic()
    with pytest.raises(db_mod.s2.OperationalError, match="longer than"):
        call()
    assert time.monotonic() - started < 3


def test_connection_test_gives_up_too(hanging, monkeypatch: pytest.MonkeyPatch) -> None:
    started = time.monotonic()
    out = connections.test({"name": "t", "host": "h", "user": "u"}, password="x")
    assert not out["ok"] and "longer than" in out["error"] and time.monotonic() - started < 3


def test_open_connection_track_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    class Sock:
        pass

    class Conn:
        _sock = Sock()

    tracked: list[Any] = []
    monkeypatch.setattr(db_mod.s2, "connect", lambda **kw: Conn())
    monkeypatch.setattr(netguard, "track", lambda sock, service: tracked.append(sock))
    db_mod.open_connection({"host": "h"}, track=False, autocommit=True)
    assert tracked == []
    db_mod.open_connection({"host": "h"}, autocommit=True)
    assert len(tracked) == 1
