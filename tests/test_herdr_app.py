"""Tests for TodoApp's herdr glue: open outcomes and close-on-done planning.

TodoApp needs a Textual event loop to instantiate, so the worker-thread methods
are called on a SimpleNamespace whose `call_from_thread` runs inline.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import launcher
from app import TodoApp, herdr_target, plan_close
from subtask import Subtask
from todo_item import Todo


def _fake_self() -> SimpleNamespace:
    notes: list[tuple[str, str]] = []

    def notify(msg, severity="information"):
        notes.append((msg, severity))

    return SimpleNamespace(
        notify=notify, call_from_thread=lambda fn, *a, **k: fn(*a, **k), _notes=notes
    )


def _parent_with_sub(*, parent_session=None, sub_session=None) -> tuple[Todo, Subtask]:
    parent = Todo.new("Todo TUI")
    parent.claude_session_id = parent_session
    sub = Subtask.new("Fix navigation")
    sub.claude_session_id = sub_session
    parent.subtasks.append(sub)
    return parent, sub


def test_herdr_target_uses_parent_workspace_and_row_agent():
    parent, sub = _parent_with_sub()
    t = herdr_target(parent, sub)
    assert (t.workspace_label, t.tab_label, t.agent_name) == (
        "Todo TUI",
        "Fix navigation",
        f"todo-{sub.id}",
    )


@pytest.mark.parametrize(
    ("outcome", "text", "severity"),
    [
        ("switched", "Switched to: Fix navigation", "information"),
        ("ready", "Claude on: Fix navigation", "information"),
        ("waiting", "Claude is waiting for an answer in: Fix navigation", "warning"),
    ],
)
def test_open_in_herdr_reports_outcome(monkeypatch, outcome, text, severity):
    monkeypatch.setattr(launcher, "open_row", lambda target, folders, args: outcome)
    ns = _fake_self()
    parent, sub = _parent_with_sub()
    TodoApp._open_in_herdr(ns, herdr_target(parent, sub), ["/a"], [])
    assert ns._notes == [(text, severity)]


def test_open_in_herdr_reports_failure(monkeypatch):
    def boom(*_):
        raise launcher.HerdrError("herdr is not installed")

    monkeypatch.setattr(launcher, "open_row", boom)
    ns = _fake_self()
    parent, sub = _parent_with_sub()
    TodoApp._open_in_herdr(ns, herdr_target(parent, sub), ["/a"], [])
    assert ns._notes == [("Launch failed: herdr is not installed", "error")]


# ---------------------------------------------------------------- close-on-done


def test_plan_close_parent_done_closes_its_workspace(monkeypatch):
    closed: list[str] = []
    monkeypatch.setattr(launcher, "close_workspace", lambda label: closed.append(label) or "ok")
    parent, _ = _parent_with_sub(sub_session="s1")
    plan = plan_close(parent, None, parent_just_done=True, sub_just_done=False)
    assert plan is not None and plan[0] == "Todo TUI"
    plan[1]()
    assert closed == ["Todo TUI"]


def test_plan_close_last_subtask_finishing_closes_workspace_not_tab():
    """Checking the last subtask auto-completes the parent: one workspace close
    covers every tab, so no separate tab close is planned."""
    parent, sub = _parent_with_sub(sub_session="s1")
    plan = plan_close(parent, sub, parent_just_done=True, sub_just_done=True)
    assert plan is not None and plan[0] == "Todo TUI"


def test_plan_close_subtask_done_closes_its_tab(monkeypatch):
    closed: list[launcher.Target] = []
    monkeypatch.setattr(launcher, "close_row", lambda target: closed.append(target) or "ok")
    parent, sub = _parent_with_sub(sub_session="s1")
    plan = plan_close(parent, sub, parent_just_done=False, sub_just_done=True)
    assert plan is not None and plan[0] == "Fix navigation"
    plan[1]()
    assert closed == [herdr_target(parent, sub)]


def test_plan_close_skips_rows_that_never_had_claude():
    parent, sub = _parent_with_sub()
    assert plan_close(parent, sub, parent_just_done=False, sub_just_done=True) is None
    assert plan_close(parent, None, parent_just_done=True, sub_just_done=False) is None


def test_plan_close_nothing_when_unchecking():
    parent, sub = _parent_with_sub(parent_session="p1", sub_session="s1")
    assert plan_close(parent, sub, parent_just_done=False, sub_just_done=False) is None


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("closed", [("Closed in herdr: X", "information")]),
        ("busy", [("Left open, Claude is still busy: X", "warning")]),
        ("absent", []),
    ],
)
def test_run_close_notifies_by_outcome(outcome, expected):
    ns = _fake_self()
    TodoApp._run_close(ns, ("X", lambda: outcome))
    assert ns._notes == expected


def test_run_close_is_silent_when_herdr_unavailable():
    def boom():
        raise launcher.HerdrError("connection refused")

    ns = _fake_self()
    TodoApp._run_close(ns, ("X", boom))
    assert ns._notes == []
