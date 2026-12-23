"""Tests for the herdr plugin entry point (src/herdr_plugin.py) with a fake herdr."""

from __future__ import annotations

import pytest

import herdr_plugin
import launcher


class FakeHerdr:
    def __init__(self, *, workspaces=(), panes=(), foreground="/bin/bash"):
        self.workspaces = list(workspaces)
        self.panes = list(panes)
        self.foreground = foreground
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str, timeout: float = 15) -> dict:
        self.calls.append(args)
        group, cmd = args[0], args[1]
        if (group, cmd) == ("workspace", "list"):
            return {"workspaces": self.workspaces}
        if (group, cmd) == ("workspace", "create"):
            return {"tab": {"tab_id": "w2:t1"}, "root_pane": {"pane_id": "w2:p1"}}
        if (group, cmd) == ("pane", "list"):
            return {"panes": self.panes}
        if (group, cmd) == ("pane", "process-info"):
            procs = [{"cmdline": self.foreground}]
            return {"process_info": {"foreground_processes": procs}}
        return {}

    def ran(self, *prefix: str) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[: len(prefix)] == prefix]


@pytest.fixture
def fake(monkeypatch):
    def install(**kwargs) -> FakeHerdr:
        f = FakeHerdr(**kwargs)
        monkeypatch.setattr(launcher, "_herdr", f)
        return f

    return install


TODOS = {"workspace_id": "w5", "label": "Todos"}


def test_creates_focused_todos_workspace_running_the_list(fake):
    f = fake()
    assert herdr_plugin.ensure_todos_workspace("/repo/todo") == "created"
    (create,) = f.ran("workspace", "create")
    assert create[create.index("--label") + 1] == "Todos"
    assert "--focus" in create
    assert f.ran("tab", "rename") == [("tab", "rename", "w2:t1", "Todos")]
    assert f.ran("pane", "run") == [("pane", "run", "w2:p1", "/repo/todo")]


def test_existing_workspace_with_list_running_is_only_focused(fake):
    f = fake(
        workspaces=[TODOS],
        panes=[{"pane_id": "w5:p1"}],
        foreground="/repo/.venv/bin/python /repo/src/todo.py",
    )
    assert herdr_plugin.ensure_todos_workspace("/repo/todo") == "focused"
    assert not f.ran("pane", "run")
    assert f.ran("workspace", "focus") == [("workspace", "focus", "w5")]


def test_restarts_list_when_pane_is_back_at_shell(fake):
    """herdr restores the workspace after a restart without the list's process,
    and quitting the list also leaves a bare shell: start it again."""
    f = fake(workspaces=[TODOS], panes=[{"pane_id": "w5:p1"}], foreground="/bin/bash")
    assert herdr_plugin.ensure_todos_workspace("/repo/todo") == "started"
    assert f.ran("pane", "run") == [("pane", "run", "w5:p1", "/repo/todo")]
    assert f.ran("workspace", "focus") == [("workspace", "focus", "w5")]


def test_main_rejects_unknown_command(capsys):
    assert herdr_plugin.main(["herdr_plugin.py", "bogus"]) == 2


def test_main_reports_herdr_errors(monkeypatch, capsys):
    def boom(*a, **k):
        raise launcher.HerdrError("connection refused")

    monkeypatch.setattr(launcher, "_herdr", boom)
    assert herdr_plugin.main(["herdr_plugin.py", "open"]) == 1
    assert "connection refused" in capsys.readouterr().err


def test_default_command_is_repo_todo_script():
    from pathlib import Path

    path = Path(herdr_plugin.TODO_COMMAND)
    assert path.name == "todo" and path.is_file()
