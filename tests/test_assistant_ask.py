"""The in-app assistant's ask (offline, no Claude): a retry of the same question while it is answered finds the
running job instead of starting a second one or failing; a different question still waits its turn."""

from __future__ import annotations

import threading

import pytest

from singlestore_mcp import assistant


@pytest.fixture
def held(monkeypatch, tmp_path):
    """ask() with a fake Claude whose jobs run until released (Claude's own login, never the PC's chosen LLM server)."""
    monkeypatch.setenv("SINGLESTORE_MCP_HOME", str(tmp_path))
    release = threading.Event()
    runs: list[str] = []

    def fake_run(claude, editor_id, prompt, deliver):
        runs.append(prompt)
        release.wait(10)
        with assistant._lock:
            assistant._jobs.pop(editor_id, None)
        deliver(editor_id, "answer", "claude")

    monkeypatch.setattr(assistant, "find_claude", lambda: "claude-fake")
    monkeypatch.setattr(assistant, "_run", fake_run)
    monkeypatch.setattr(assistant, "_jobs", {})
    yield runs, release
    release.set()


def _wait_runs(runs: list[str], n: int) -> None:
    for _ in range(200):
        if len(runs) >= n:
            return
        threading.Event().wait(0.01)


def test_same_question_while_running_returns_the_running_job(held) -> None:
    runs, release = held
    delivered: list[str] = []
    assert assistant.ask("ed-1", "Question: top 10?", lambda *a: delivered.append(a[1])) is True
    assert assistant.ask("ed-1", "Question: top 10?", lambda *a: delivered.append(a[1])) is False
    _wait_runs(runs, 1)
    assert runs == ["Question: top 10?"]  # one job only
    with pytest.raises(ValueError, match="still answering"):
        assistant.ask("ed-1", "Question: something else", lambda *a: None)
    assert assistant.ask("ed-2", "Question: top 10?", lambda *a: None) is True  # another editor: its own job


def test_retry_key_overrides_the_prompt(held) -> None:
    assert assistant.ask("ed-3", "with guide", lambda *a: None, retry_key="q") is True
    assert assistant.ask("ed-3", "without guide", lambda *a: None, retry_key="q") is False


def test_a_cancelled_job_is_not_reused(held) -> None:
    assert assistant.ask("ed-4", "Q", lambda *a: None) is True
    with assistant._lock:
        assistant._jobs["ed-4"].cancelled = True
    with pytest.raises(ValueError):
        assistant.ask("ed-4", "Q", lambda *a: None)


def test_sql_editor_retry_with_sas_guide_finds_the_running_job(held, monkeypatch) -> None:
    """The first question of a SAS tab carries the guide and marks it sent; the retry (no guide) is still the
    same question."""
    from singlestore_mcp.apps import sql_editor

    runs, _ = held
    eid = "ed-zzretry"
    monkeypatch.setitem(assistant._sessions, eid, "session-1")
    assistant._guided.pop(eid, None)
    try:
        first = sql_editor.sql_editor_ask(eid, "top 10 makes", "MyDB", language="procsql")
        again = sql_editor.sql_editor_ask(eid, "top 10 makes", "MyDB", language="procsql")
    finally:
        assistant._guided.pop(eid, None)
    assert first.structured_content["already_running"] is False and first.structured_content["sas_guide"] is True
    assert again.structured_content["already_running"] is True and not again.is_error
    _wait_runs(runs, 1)
    assert len(runs) == 1 and "SAS guide for" in runs[0]


def test_after_the_answer_the_same_question_starts_a_new_job(held) -> None:
    runs, release = held
    done = threading.Event()
    assert assistant.ask("ed-5", "Q", lambda *a: done.set()) is True
    release.set()
    assert done.wait(5)
    assert assistant.ask("ed-5", "Q", lambda *a: None) is True
