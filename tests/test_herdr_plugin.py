"""Tests for the herdr plugin wiring: the manifest and the `todo` CLI it runs."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

import flows
import launcher
import todo

REPO = Path(__file__).resolve().parent.parent
MANIFEST = tomllib.loads((REPO / "herdr-plugin.toml").read_text())


# ---------------------------------------------------------------- manifest


def test_manifest_identity():
    assert MANIFEST["id"] == "todo-tui"
    assert MANIFEST["min_herdr_version"] == "0.9.5"


def test_startup_and_events_run_todo_cli():
    assert [s["command"] for s in MANIFEST["startup"]] == [["./todo", "startup"]]
    assert MANIFEST["events"] == [
        {"on": "pane.agent_status_changed", "command": ["./todo", "event"]}
    ]


def test_popup_panes_run_menu_and_add():
    panes = {p["id"]: p for p in MANIFEST["panes"]}
    assert set(panes) == {"menu", "add", "session"}
    for entry, pane in panes.items():
        assert pane["placement"] == "popup"
        assert pane["command"][-1].endswith(f'/todo" {entry}')


def test_actions_open_their_popup_with_current_workspace():
    actions = {a["id"]: a for a in MANIFEST["actions"]}
    assert set(actions) == {"menu", "add", "open"}
    for action_id, entry in (("menu", "menu"), ("add", "add"), ("open", "menu")):
        script = actions[action_id]["command"][-1]
        assert f"--entrypoint {entry}" in script
        assert "TODO_TUI_WORKSPACE" in script
        assert "$HERDR_BIN_PATH" in script


def test_manifest_commands_point_at_existing_script():
    assert (REPO / "todo").is_file()


# ---------------------------------------------------------------- workspace detection


def test_workspace_label_from_plugin_context():
    env = {"HERDR_PLUGIN_CONTEXT_JSON": json.dumps({"workspace_label": "Todo TUI"})}
    assert todo.workspace_label(env) == "Todo TUI"


def test_workspace_label_resolves_id_through_herdr(monkeypatch):
    seen: list[tuple] = []

    def fake(*args, **kwargs):
        seen.append(args)
        return {"workspace": {"label": "Main"}}

    monkeypatch.setattr(launcher, "_herdr", fake)
    assert todo.workspace_label({"TODO_TUI_WORKSPACE": "w3"}) == "Main"
    assert seen == [("workspace", "get", "w3")]
    assert todo.workspace_label({"HERDR_ACTIVE_WORKSPACE_ID": "w4"}) == "Main"
    ctx = json.dumps({"workspace_id": "w5"})
    assert todo.workspace_label({"HERDR_PLUGIN_CONTEXT_JSON": ctx}) == "Main"
    assert seen[-1] == ("workspace", "get", "w5")


def test_workspace_label_none_without_context_or_herdr(monkeypatch):
    def boom(*args, **kwargs):
        raise launcher.HerdrError("down")

    monkeypatch.setattr(launcher, "_herdr", boom)
    assert todo.workspace_label({}) is None
    assert todo.workspace_label({"HERDR_PLUGIN_CONTEXT_JSON": "not json"}) is None
    assert todo.workspace_label({"HERDR_WORKSPACE_ID": "w1"}) is None


# ---------------------------------------------------------------- CLI


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("TODO_TUI_DB", str(tmp_path / "todo.db"))


def test_cli_rejects_unknown_command(db, capsys):
    assert todo.main(["todo", "bogus"]) == 2
    assert "usage" in capsys.readouterr().err


def test_cli_startup_prints_messages(db, monkeypatch, capsys):
    monkeypatch.setattr(flows, "startup", lambda store: ["imported 2 todos"])
    assert todo.main(["todo", "startup"]) == 0
    assert "imported 2 todos" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["sync", "event"])
def test_cli_sync_and_event(db, monkeypatch, command):
    synced: list[object] = []
    monkeypatch.setattr(flows, "sync_now", lambda store: synced.append(store))
    assert todo.main(["todo", command]) == 0
    assert len(synced) == 1


def test_cli_sync_failure_exit_code(db, monkeypatch, capsys):
    def fail(store):
        raise flows.SyncFailed("no server")

    monkeypatch.setattr(flows, "sync_now", fail)
    assert todo.main(["todo", "sync"]) == 1
    assert "no server" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["menu", "add"])
def test_cli_menu_opens_popup_for_current_task(db, monkeypatch, command):
    import popup

    opened: list[tuple] = []

    class FakeApp:
        def __init__(self, store, main_id, *, start):
            opened.append((main_id, start))

        def run(self):
            return None

    monkeypatch.setattr(popup, "MenuApp", FakeApp)
    monkeypatch.setattr(todo, "workspace_label", lambda env=None: "Main")
    monkeypatch.setattr(flows, "current_main", lambda store, label: None)
    assert todo.main(["todo", command]) == 0
    assert opened == [(None, command)]


def test_cli_defaults_to_menu(db, monkeypatch):
    import popup

    starts: list[str] = []

    class FakeApp:
        def __init__(self, store, main_id, *, start):
            starts.append(start)

        def run(self):
            return None

    monkeypatch.setattr(popup, "MenuApp", FakeApp)
    monkeypatch.setattr(todo, "workspace_label", lambda env=None: None)
    assert todo.main(["todo"]) == 0
    assert starts == ["menu"]


def test_manifest_has_session_popup_pane():
    import tomllib
    from pathlib import Path

    manifest = tomllib.loads(
        (Path(__file__).resolve().parent.parent / "herdr-plugin.toml").read_text()
    )
    pane = next(p for p in manifest["panes"] if p["id"] == "session")
    assert pane["placement"] == "popup"
    assert pane["command"][-1].endswith('todo" session')


def test_session_command_execs_claude_in_task_folder(monkeypatch, tmp_path):
    import flows
    import todo

    monkeypatch.setattr(
        flows,
        "prepare_session",
        lambda store, task_id: flows.SessionLaunch(str(tmp_path), ["claude", "--resume", "s1"]),
    )
    seen = {}

    class FakeStore:
        def close(self):
            seen["closed"] = True

    code = todo.run_session(
        FakeStore(),
        "t1",
        execvp=lambda f, argv: seen.update(exec=argv),
        chdir=lambda d: seen.update(cwd=d),
    )
    assert code == 0
    assert seen == {"closed": True, "cwd": str(tmp_path), "exec": ["claude", "--resume", "s1"]}


def test_session_command_reports_errors_without_exec(monkeypatch, capsys):
    import flows
    import todo

    def boom(store, task_id):
        raise ValueError("no such task")

    monkeypatch.setattr(flows, "prepare_session", boom)
    execs = []
    assert todo.run_session(object(), "t1", execvp=lambda *a: execs.append(a)) == 1
    assert execs == []
    assert "no such task" in capsys.readouterr().err


def test_session_command_needs_a_task_id(monkeypatch, capsys):
    import todo

    monkeypatch.delenv("TODO_TUI_TASK", raising=False)
    assert todo.main(["todo", "session"]) == 2
