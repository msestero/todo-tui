"""Tests for the SQLite store (src/db.py)."""

from __future__ import annotations

import sqlite3

import pytest

from db import SCHEMA_VERSION, Store, TrashEntry, default_path


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "todo.db")
    yield s
    s.close()


def test_default_path_honours_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TODO_TUI_DB", str(tmp_path / "x.db"))
    assert default_path() == tmp_path / "x.db"


def test_default_path_uses_xdg_data_home(monkeypatch, tmp_path):
    monkeypatch.delenv("TODO_TUI_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert default_path() == tmp_path / "todo-tui" / "todo.db"


def test_schema_version_is_recorded(store):
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_reopening_keeps_data(tmp_path):
    s = Store(tmp_path / "todo.db")
    s.add_task("Keep me")
    s.close()
    s2 = Store(tmp_path / "todo.db")
    assert [t.title for t in s2.list_tasks()] == ["Keep me"]
    s2.close()


def test_add_and_list_main_tasks_with_subtasks_in_order(store):
    a = store.add_task("A", folders=["~/a"], initial_context="goal A")
    b = store.add_task("B")
    store.add_task("a1", parent_id=a.id)
    store.add_task("a2", parent_id=a.id)
    tasks = store.list_tasks()
    assert [t.title for t in tasks] == ["A", "B"]
    assert [s.title for s in tasks[0].subtasks] == ["a1", "a2"]
    assert tasks[0].folders == ["~/a"]
    assert tasks[0].initial_context == "goal A"
    assert tasks[1].subtasks == []
    assert b.position == 1


def test_titles_are_stripped_and_required(store):
    assert store.add_task("  spaced  ").title == "spaced"
    with pytest.raises(ValueError):
        store.add_task("   ")


def test_subtask_needs_existing_parent(store):
    with pytest.raises(ValueError):
        store.add_task("orphan", parent_id="nope")


def test_get_main_task_includes_subtasks(store):
    a = store.add_task("A")
    store.add_task("a1", parent_id=a.id)
    got = store.get(a.id)
    assert got is not None and [s.title for s in got.subtasks] == ["a1"]
    assert store.get("missing") is None


def test_update_task_fields(store):
    a = store.add_task("A")
    updated = store.update_task(
        a.id, title="A2", initial_context="ctx", folders=["/x", "/y"], session_id="s1"
    )
    assert (updated.title, updated.initial_context, updated.folders, updated.session_id) == (
        "A2",
        "ctx",
        ["/x", "/y"],
        "s1",
    )


def test_update_rejects_unknown_fields_and_missing_task(store):
    a = store.add_task("A")
    with pytest.raises(ValueError):
        store.update_task(a.id, id="evil")
    with pytest.raises(KeyError):
        store.update_task("missing", title="x")


def test_set_done_and_undone(store):
    a = store.add_task("A")
    assert store.set_done(a.id, True).done
    assert not store.set_done(a.id, False).done


def test_done_tasks_leave_the_list_but_stay_gettable(store):
    a = store.add_task("A")
    s1 = store.add_task("a1", parent_id=a.id)
    store.add_task("a2", parent_id=a.id)
    store.set_done(s1.id, True)
    assert [s.title for s in store.get(a.id).subtasks] == ["a2"]
    assert [s.title for s in store.list_tasks()[0].subtasks] == ["a2"]
    full = store.get(a.id, include_done_subtasks=True)
    assert [s.title for s in full.subtasks] == ["a1", "a2"]
    assert store.get(s1.id).done
    b = store.add_task("B")
    store.set_done(b.id, True)
    assert [t.title for t in store.list_tasks()] == ["A"]
    assert store.find_by_title("B") is None


def test_list_done_newest_first_with_parents_and_bundles(store):
    a = store.add_task("A")
    early = store.add_task("early", parent_id=a.id)
    late = store.add_task("late", parent_id=a.id)
    store.update_task(early.id, done_at="2026-01-01T00:00:00+00:00")
    store.update_task(late.id, done_at="2026-01-03T00:00:00+00:00")
    store.update_task(a.id, done_at="2026-01-03T00:00:00+00:00")  # late finished with A
    other = store.add_task("Other")
    lone = store.add_task("lone", parent_id=other.id)
    store.update_task(lone.id, done_at="2026-01-02T00:00:00+00:00")
    done = store.list_done()
    assert [(t.title, p.title if p else None) for t, p in done] == [
        ("A", None),
        ("lone", "Other"),
        ("early", "A"),
    ]
    assert [s.title for s in done[0][0].subtasks] == ["late"]


def test_delete_done_before_cutoff(store):
    a = store.add_task("A")
    old = store.add_task("old", parent_id=a.id)
    new = store.add_task("new", parent_id=a.id)
    store.update_task(old.id, done_at="2026-01-01T00:00:00+00:00")
    store.update_task(new.id, done_at="2026-02-01T00:00:00+00:00")
    assert store.delete_done_before("2026-01-15T00:00:00+00:00") == [old.id]
    assert store.get(old.id) is None and store.get(new.id) is not None


def test_delete_main_task_cascades_to_subtasks(store):
    a = store.add_task("A")
    sub = store.add_task("a1", parent_id=a.id)
    store.delete_task(a.id)
    assert store.list_tasks() == []
    assert store.get(sub.id) is None


def test_find_by_title_and_session(store):
    a = store.add_task("A", session_id="sess-a")
    sub = store.add_task("a1", parent_id=a.id, session_id="sess-sub")
    assert store.find_by_title("A").id == a.id
    assert store.find_by_title("a1") is None  # only main tasks
    assert store.find_by_session("sess-sub").id == sub.id
    assert store.find_by_session("nope") is None


def test_trash_roundtrip_and_expiry_query(store):
    old = TrashEntry(
        "s-old",
        "Old task",
        "2026-01-01T00:00:00+00:00",
        parent_title="Parent",
        folders=["/p"],
        files=[{"original": "/a.jsonl", "stored": "/t/a.jsonl"}],
    )
    new = TrashEntry("s-new", "New task", "2026-12-01T00:00:00+00:00")
    store.add_trash(old)
    store.add_trash(new)
    assert store.get_trash("s-old") == old
    assert [e.session_id for e in store.list_trash()] == ["s-new", "s-old"]
    assert [e.session_id for e in store.trashed_before("2026-06-01T00:00:00+00:00")] == ["s-old"]
    store.remove_trash("s-old")
    assert store.get_trash("s-old") is None


def test_foreign_keys_enforced(store):
    with pytest.raises(sqlite3.IntegrityError), store.conn:
        store.conn.execute(
            "INSERT INTO tasks (id, parent_id, title, created_at) VALUES ('x','nope','t','now')"
        )


def test_collapsed_defaults_false_and_round_trips(tmp_path):
    store = Store(tmp_path / "t.db")
    main = store.add_task("Main")
    assert store.get(main.id).collapsed is False
    store.update_task(main.id, collapsed=True)
    assert store.get(main.id).collapsed is True
    assert store.list_tasks()[0].collapsed is True
    store.close()


def test_v1_database_migrates_to_add_collapsed(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE tasks (id TEXT PRIMARY KEY, parent_id TEXT, title TEXT NOT NULL,
            initial_context TEXT NOT NULL DEFAULT '', folders TEXT NOT NULL DEFAULT '[]',
            agent_kind TEXT NOT NULL DEFAULT 'claude', session_id TEXT,
            position INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, done_at TEXT);
        CREATE TABLE trash (session_id TEXT PRIMARY KEY, agent_kind TEXT, task_title TEXT,
            parent_title TEXT, folders TEXT, trashed_at TEXT, files TEXT);
        INSERT INTO tasks (id, title, created_at) VALUES ('a', 'Old task', '2026-01-01');
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()
    store = Store(path)
    task = store.get("a")
    assert task.title == "Old task" and task.collapsed is False
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 2
    store.close()
