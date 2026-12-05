"""workload_handoff_take may be repeated for two minutes (re-sent after a reconnect), then the statements are gone."""
from __future__ import annotations

import pytest

from singlestore_mcp.apps import workload


def test_handoff_take_repeats_then_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(workload.time, "time", lambda: now[0])
    hid = workload.workload_handoff_put([{"name": "A", "sql": "SELECT 1"}]).structured_content["id"]
    first = workload.workload_handoff_take(hid).structured_content
    now[0] += 60
    assert workload.workload_handoff_take(hid).structured_content == first and "taken" not in first
    now[0] += 61
    with pytest.raises(LookupError):
        workload.workload_handoff_take(hid)
