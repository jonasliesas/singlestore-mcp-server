"""db.Database offline: pool places come back on every kind of failure, and only plain reads are sent twice."""

from __future__ import annotations

from typing import Any

import pytest

from singlestore_mcp import db as db_mod


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn
        self.description = None
        self.rowcount = 0

    def execute(self, sql: str, params: Any = ()) -> None:
        self.conn.sent.append(sql)
        if self.conn.fail_with is not None and not sql.startswith(("USE", "SET")):
            raise self.conn.fail_with

    def fetchall(self) -> list[Any]:
        return []

    def close(self) -> None:
        pass


class _Conn:
    def __init__(self, fail_with: BaseException | None) -> None:
        self.fail_with = fail_with
        self.sent: list[str] = []
        self.closed = False

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def close(self) -> None:
        self.closed = True


def _pool(monkeypatch: pytest.MonkeyPatch, fail_with: BaseException | None = None) -> tuple[db_mod.Database, list[_Conn]]:
    monkeypatch.setenv("SINGLESTORE_MCP_POOL_SIZE", "2")
    pool = db_mod.Database()
    made: list[_Conn] = []

    def connect() -> db_mod._PooledConnection:
        conn = _Conn(fail_with)
        made.append(conn)
        return db_mod._PooledConnection(conn, None)

    monkeypatch.setattr(pool, "_connect", connect)
    return pool, made


def test_a_failure_that_isnt_a_driver_error_gives_the_pool_place_back(monkeypatch: pytest.MonkeyPatch) -> None:
    pool, made = _pool(monkeypatch)
    # A database name that can't be quoted: before, each such call kept a pool place, and after POOL_SIZE of them
    # every call waited for a free connection.
    for _ in range(5):
        with pytest.raises(db_mod.InvalidIdentifierError):
            pool.execute("SELECT 1", database="a\x00b")
    assert pool._open == 0 and all(c.closed for c in made)
    pool2, _ = _pool(monkeypatch, fail_with=TypeError("not all arguments converted"))
    for _ in range(5):
        with pytest.raises(TypeError):
            pool2.execute("SELECT %s", ("x", "y"))
    assert pool2._open == 0


@pytest.mark.parametrize(("sql", "safe"), [
    ("SELECT * FROM t", True),
    ("/* s2-monitor */ SELECT 1", True),
    ("-- note\nWITH x AS (SELECT 1) SELECT * FROM x", True),
    ("SHOW TABLES", True),
    ("SELECT 'INTO OUTFILE' AS s FROM t", True),
    ("PROFILE INSERT INTO t VALUES (1)", False),
    ("SELECT * FROM t INTO OUTFILE '/tmp/x'", False),
    ("SELECT * FROM t INTO S3 'bucket/x' CONFIG '{}'", False),
    ("SELECT * FROM t INTO KAFKA 'host/topic'", False),
    ("SELECT a INTO @v FROM t", False),
    ("SELECT * FROM t WHERE id = 1 FOR UPDATE", False),
    ("SELECT status, message FROM SASDP.sasepFunction('RUNDATASTEP ...')", False),
    ("SELECT EP.h0123456789abcdef0123456789abcdef_EP(a) FROM t", False),
    ("INSERT INTO t VALUES (1)", False),
])
def test_only_plain_reads_are_sent_a_second_time(sql: str, safe: bool) -> None:
    assert db_mod.safe_to_resend(sql) is safe
