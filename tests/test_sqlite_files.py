"""The shared SQLite stores (offline): WAL + busy timeout where the file system allows it, the rollback journal on
network paths, and several processes writing the same file at once (while another reads) without
"database is locked"."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from singlestore_mcp import sqlite_files

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(sqlite_files.ENV, raising=False)
    monkeypatch.setattr(sqlite_files, "_mode", {})


def _mode(path: Path) -> str:
    c = sqlite_files.connect(str(path))
    try:
        return c.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        c.close()


def test_local_file_uses_wal_and_busy_timeout(tmp_path: Path) -> None:
    db = tmp_path / "a.db"
    conn = sqlite_files.connect(str(db))
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == sqlite_files.BUSY_TIMEOUT_MS
    finally:
        conn.close()
    assert sqlite_files.journal_mode(str(db)) == "wal"


def test_network_path_or_switched_off_keeps_the_rollback_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "b.db"
    assert _mode(db) == "wal"
    monkeypatch.setattr(sqlite_files, "_mode", {})
    monkeypatch.setattr(sqlite_files, "on_network_fs", lambda path: True)
    assert _mode(db) == "delete"  # a WAL file found on a network path goes back to the rollback journal
    monkeypatch.setattr(sqlite_files, "_mode", {})
    monkeypatch.setattr(sqlite_files, "on_network_fs", lambda path: False)
    monkeypatch.setenv(sqlite_files.ENV, "0")
    assert _mode(tmp_path / "c.db") == "delete"


def test_network_detection() -> None:
    assert sqlite_files._windows_network(r"\\fileserver\share\home")
    assert sqlite_files._windows_network("//fileserver/share/home")
    mounts = textwrap.dedent("""\
        overlay / overlay rw 0 0
        nas:/export /data nfs4 rw 0 0
        /dev/sdb /data/local ext4 rw 0 0
        //srv/share /mnt/smb cifs rw 0 0
    """)
    assert sqlite_files._linux_fs_type("/data/studio", mounts) == "nfs4"
    assert sqlite_files._linux_fs_type("/data/local/studio", mounts) == "ext4"
    assert sqlite_files._linux_fs_type("/mnt/smb/x", mounts) == "cifs"
    assert sqlite_files._linux_fs_type("/home/u", mounts) == "overlay"


def test_stores_open_their_files_in_wal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    from singlestore_mcp import history_store, metrics_store

    for store in (history_store, metrics_store):
        conn = store.connect()
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal", store.__name__
        finally:
            conn.close()


_WRITER = textwrap.dedent("""
    import sys
    from singlestore_mcp import sqlite_files
    path, who, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
    for i in range(n):
        c = sqlite_files.connect(path)
        try:
            with c:
                c.execute("INSERT INTO t (who, i, pad) VALUES (?, ?, ?)", (who, i, "x" * 2000))
            c.execute("SELECT COUNT(*) FROM t").fetchone()
        finally:
            c.close()
    print("ok")
""")


def test_processes_write_at_once_while_another_reads(tmp_path: Path) -> None:
    db = tmp_path / "shared.db"
    setup = sqlite_files.connect(str(db))
    setup.execute("CREATE TABLE t (who TEXT, i INTEGER, pad TEXT)")
    setup.commit()
    setup.close()
    env = {**os.environ, "PYTHONPATH": str(SRC) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    # A long read (the Query History view scanning the file) stays open while the writers run.
    reader = sqlite_files.connect(str(db))
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM t").fetchone()
    procs = [subprocess.Popen([sys.executable, "-c", _WRITER, str(db), f"w{k}", "150"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for k in range(3)]
    try:
        outs = [p.communicate(timeout=120) for p in procs]
    finally:
        reader.rollback()
        reader.close()
    for (out, err), p in zip(outs, procs):
        assert p.returncode == 0 and out.strip() == "ok", err[-2000:]
    check = sqlite_files.connect(str(db))
    try:
        assert check.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 450
    finally:
        check.close()
