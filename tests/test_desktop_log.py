"""The desktop Studio's log: stderr (pythonw has none) and crash dumps keep working after the log rolls over."""

from __future__ import annotations

import faulthandler
import logging
import sys
import threading

import pytest

from singlestore_mcp import workspace_app


def test_stderr_still_works_after_the_log_rolls_over(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(workspace_app, "LOG_MAX_BYTES", 2000)
    monkeypatch.setattr(sys, "stderr", None)  # as under pythonw
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    root = logging.getLogger("singlestore_mcp")
    before = list(root.handlers)
    try:
        workspace_app._start_log()
        for i in range(200):  # well past a rollover
            workspace_app.log.info("line %d %s", i, "x" * 50)
        print("after the rollover", file=sys.stderr)
        sys.stderr.flush()
    finally:
        faulthandler.disable()
        for h in root.handlers[len(before):]:
            root.removeHandler(h)
            h.close()
        err = sys.stderr
        if err is not None:
            err.close()
    logs = tmp_path / "logs"
    assert (logs / "desktop-studio.log.1").exists()
    assert "after the rollover" in (logs / "desktop-studio.stderr.log").read_text(encoding="utf-8")
