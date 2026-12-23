"""Tests for the one-time JSON to SQLite import (src/import_json.py)."""

from __future__ import annotations

import json

import pytest

import import_json
import sessions
from db import Store

NOW = "2026-12-23T00:00:00+00:00"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("TODO_TUI_TRASH", str(tmp_path / "trash"))
    store = Store(tmp_path / "todo.db")
    yield tmp_path, store
    store.close()


def _write(path, todos):
    path.write_text(json.dumps({"todos": todos}))
    return path


LEGACY = [
    {
        "id": "open1",
        "text": "Todo TUI",
        "date": "2026-08-02",
        "done": False,
        "folders": ["/home/u/todo-tui"],
        "claude_session_id": "sess-main",
        "subtasks": [
            {
                "id": "s1",
                "text": "Fix nav",
                "done": True,
                "folders": [],
                "claude_session_id": "sess-s1",
            },
            {"id": "s2", "text": "Status", "done": False, "folders": [], "claude_session_id": None},
        ],
    },
    {
        "id": "done1",
        "text": "Run",
        "date": "2026-05-13",
        "done": True,
        "subtasks": [],
        "folders": [],
        "claude_session_id": None,
    },
    {
        "id": "done2",
        "text": "Shipped",
        "date": "2026-05-16",
        "done": True,
        "folders": ["/p"],
        "claude_session_id": "sess-done",
        "subtasks": [
            {"id": "d1", "text": "part", "done": True, "claude_session_id": "sess-done-sub"}
        ],
    },
    {"id": "open2", "text": "Suite Unknown", "date": "2026-08-02"},
]


def test_legacy_path_honours_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TODO_TUI_DATA", str(tmp_path / "t.json"))
    assert import_json.legacy_path() == tmp_path / "t.json"


def test_import_maps_open_todos_and_drops_dates(env):
    tmp, store = env
    path = _write(tmp / "todos.json", LEGACY)
    report = import_json.import_legacy(store, path, now=NOW)
    assert report is not None
    assert (report.tasks, report.subtasks, report.trashed) == (2, 2, 2)
    tasks = store.list_tasks()
    assert [t.title for t in tasks] == ["Todo TUI", "Suite Unknown"]
    main = store.get(tasks[0].id, include_done_subtasks=True)  # done ones are in the trash
    assert (main.id, main.folders, main.session_id) == ("open1", ["/home/u/todo-tui"], "sess-main")
    assert [(s.id, s.title, s.done, s.session_id) for s in main.subtasks] == [
        ("s1", "Fix nav", True, "sess-s1"),
        ("s2", "Status", False, None),
    ]
    assert main.subtasks[0].done_at == NOW
    assert tasks[1].folders == [] and tasks[1].session_id is None


def test_done_todos_sessions_go_to_trash(env):
    tmp, store = env
    import_json.import_legacy(store, _write(tmp / "todos.json", LEGACY), now=NOW)
    assert sessions.in_trash(store, "sess-done")
    sub = store.get_trash("sess-done-sub")
    assert (sub.task_title, sub.parent_title, sub.folders, sub.trashed_at) == (
        "part",
        "Shipped",
        ["/p"],
        NOW,
    )
    # A done subtask of an open todo keeps its session; it is not trashed.
    assert not sessions.in_trash(store, "sess-s1")
    assert store.get("done1") is None and store.get("done2") is None


def test_done_todo_transcripts_are_moved(env):
    tmp, store = env
    transcript = tmp / "claude" / "projects" / "-p" / "sess-done.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("x")
    import_json.import_legacy(store, _write(tmp / "todos.json", LEGACY), now=NOW)
    assert not transcript.exists()
    assert (tmp / "trash" / "sess-done" / "-p" / "sess-done.jsonl").exists()


def test_backup_rename(env):
    tmp, store = env
    path = _write(tmp / "todos.json", LEGACY)
    report = import_json.import_legacy(store, path, now=NOW)
    assert not path.exists()
    assert report.backup == tmp / "todos.json.imported"
    assert json.loads(report.backup.read_text())["todos"][0]["id"] == "open1"


def test_import_is_idempotent(env):
    tmp, store = env
    path = _write(tmp / "todos.json", LEGACY)
    import_json.import_legacy(store, path, now=NOW)
    # The file comes back (e.g. restored by hand): a populated store is left alone.
    _write(path, LEGACY)
    assert import_json.import_legacy(store, path, now=NOW) is None
    assert len(store.list_tasks()) == 2
    assert path.exists()


def test_import_skipped_when_trash_not_empty(env):
    tmp, store = env
    sessions.trash_session(store, "abc", task_title="t")
    path = _write(tmp / "todos.json", LEGACY)
    assert import_json.import_legacy(store, path) is None
    assert path.exists()


def test_import_without_file_returns_none(env):
    tmp, store = env
    assert import_json.import_legacy(store, tmp / "missing.json") is None


def test_blank_titles_are_skipped(env):
    tmp, store = env
    path = _write(tmp / "todos.json", [{"id": "x", "text": "  ", "date": "d"}])
    report = import_json.import_legacy(store, path, now=NOW)
    assert report.tasks == 0 and store.list_tasks() == []
