"""Opening the SQLite files several processes share (query_history.db, metrics.db): the desktop Studio, the MCP
server(s) of each Claude client, the collector and its repository write the same files at the same time.

``connect`` turns on write-ahead logging (``journal_mode=WAL``: readers never block the writer and the writer never
blocks readers, so a long read in one process no longer makes another's write fail with "database is locked") and a
``busy_timeout``, so a writer waits for the other writer instead of failing at once.

WAL needs shared memory between the processes, which network file systems don't give: on a network path (a UNC
path or mapped network drive on Windows, an NFS / SMB mount on Linux) the file keeps SQLite's default rollback
journal. ``SINGLESTORE_MCP_SQLITE_WAL=0`` turns WAL off everywhere, ``=1`` forces it. A OneDrive folder is a local
folder (OneDrive syncs it afterwards), so WAL is used there.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from pathlib import Path

BUSY_TIMEOUT_MS = 15_000
ENV = "SINGLESTORE_MCP_SQLITE_WAL"
_NETWORK_FS = {"nfs", "nfs4", "cifs", "smb", "smb2", "smb3", "smbfs", "9p", "afs", "fuse.sshfs", "ceph", "glusterfs",
               "fuse.glusterfs", "lustre", "gpfs"}
_lock = threading.Lock()
_mode: dict[str, str] = {}  # path -> the journal mode set for it in this process ("wal", "delete", ...)


def _windows_network(path: str) -> bool:
    if path.startswith(("\\\\", "//")):
        return True
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if not drive or drive.startswith(("\\\\", "//")):
        return bool(drive)
    try:
        import ctypes

        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4  # type: ignore[attr-defined]  # DRIVE_REMOTE
    except Exception:  # noqa: BLE001 - unknown: treat as local
        return False


def _linux_fs_type(path: str, mounts_text: str | None = None) -> str | None:
    """The file system type of the mount ``path`` is on (longest matching mount point in /proc/mounts)."""
    try:
        text = mounts_text if mounts_text is not None else Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    mounts = text.splitlines()
    target = path if mounts_text is not None else os.path.realpath(path)
    best, kind = "", None
    for line in mounts:
        parts = line.split()
        if len(parts) < 3:
            continue
        point = parts[1].replace("\\040", " ")
        if (target == point or target.startswith(point.rstrip("/") + "/")) and len(point) > len(best):
            best, kind = point, parts[2]
    return kind


def on_network_fs(path: str) -> bool:
    folder = str(Path(path).parent)
    if sys.platform == "win32":
        return _windows_network(folder)
    kind = _linux_fs_type(folder) if sys.platform.startswith("linux") else None
    return (kind or "").lower() in _NETWORK_FS


def use_wal(path: str) -> bool:
    setting = os.environ.get(ENV, "").strip().lower()
    if setting in ("0", "false", "no", "off"):
        return False
    if setting in ("1", "true", "yes", "on"):
        return True
    return not on_network_fs(path)


def connect(path: str, timeout: float = BUSY_TIMEOUT_MS / 1000) -> sqlite3.Connection:
    """``sqlite3.connect`` for a shared store file: busy timeout (``timeout`` s), and WAL where the file system
    allows it."""
    conn = sqlite3.connect(path, timeout=timeout)
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")  # the same as ``timeout``, stated in the file's terms
    with _lock:
        known = _mode.get(path)
    if known is None:
        want = "wal" if use_wal(path) else None
        mode = None
        if want:
            try:
                # Persistent in the file: later connections (every process) open it in WAL. Needs a moment without
                # other writers; if another process holds the file now, the next connect tries again.
                mode = str(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
                # WAL's fsync at checkpoints only: NORMAL is still crash-safe for the database (a power cut may
                # lose the last commits, never corrupt the file).
                conn.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.OperationalError:
                mode = None
        else:
            try:
                mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                if mode == "wal":  # moved to a network path, or WAL turned off: back to the rollback journal
                    mode = str(conn.execute("PRAGMA journal_mode = DELETE").fetchone()[0]).lower()
            except sqlite3.OperationalError:
                mode = None
        if mode:
            with _lock:
                _mode[path] = mode
    elif known == "wal":
        conn.execute("PRAGMA synchronous = NORMAL")  # per connection
    return conn


def journal_mode(path: str) -> str | None:
    """The journal mode this process set for ``path`` (tests, status)."""
    with _lock:
        return _mode.get(path)
