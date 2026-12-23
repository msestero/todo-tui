"""Tests for the session trash bin (src/sessions.py), fully isolated."""

from __future__ import annotations

import pytest

import sessions
from db import Store

SID = "4874d7aa-a810-4cea-b1f4-fe58a82fc157"


@pytest.fixture
def env(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    trash = tmp_path / "trash"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("TODO_TUI_TRASH", str(trash))
    store = Store(tmp_path / "todo.db")
    yield claude / "projects", trash, store
    store.close()


def _transcript(projects, project, session_id=SID, text="{}"):
    path = projects / project / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_paths_follow_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "c"))
    monkeypatch.delenv("TODO_TUI_TRASH", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert sessions.claude_projects_dir() == tmp_path / "c" / "projects"
    assert sessions.trash_dir() == tmp_path / "data" / "todo-tui" / "trash"


def test_session_files_found_across_project_dirs(env):
    projects, _, _ = env
    a = _transcript(projects, "-home-a")
    b = _transcript(projects, "-home-b")
    side = projects / "-home-a" / SID
    side.mkdir()
    (side / "sub.jsonl").write_text("x")
    _transcript(projects, "-home-a", session_id="other-id")
    assert sorted(sessions.session_files(SID)) == sorted([a, side, b])


def test_session_files_empty_when_no_claude_dir(env):
    assert sessions.session_files(SID) == []


@pytest.mark.parametrize("bad", ["", "../etc", "a/b", "*", ".hidden", "x y"])
def test_invalid_session_ids_rejected(env, bad):
    _, _, store = env
    with pytest.raises(ValueError):
        sessions.session_files(bad)
    with pytest.raises(ValueError):
        sessions.trash_session(store, bad, task_title="t")


def test_trash_moves_files_and_records_entry(env):
    projects, trash, store = env
    a = _transcript(projects, "-home-a", text="hello")
    side = projects / "-home-a" / SID
    side.mkdir()
    entry = sessions.trash_session(
        store,
        SID,
        task_title="Sub",
        parent_title="Main",
        folders=["/p"],
        now="2026-12-01T00:00:00+00:00",
    )
    assert not a.exists() and not side.exists()
    assert (trash / SID / "-home-a" / f"{SID}.jsonl").read_text() == "hello"
    assert sessions.in_trash(store, SID)
    got = store.get_trash(SID)
    assert got == entry
    assert (got.task_title, got.parent_title, got.folders) == ("Sub", "Main", ["/p"])
    assert {f["original"] for f in got.files} == {str(a), str(side)}


def test_trash_records_entry_without_files(env):
    _, _, store = env
    entry = sessions.trash_session(store, SID, task_title="t")
    assert entry.files == []
    assert sessions.in_trash(store, SID)


def test_trash_twice_merges(env):
    projects, _, store = env
    _transcript(projects, "-home-a")
    sessions.trash_session(store, SID, task_title="t")
    _transcript(projects, "-home-b")
    entry = sessions.trash_session(store, SID, task_title="t")
    assert len(entry.files) == 2


def test_roundtrip_trash_then_restore(env):
    projects, trash, store = env
    a = _transcript(projects, "-home-a", text="hello")
    b = _transcript(projects, "-home-b", text="world")
    sessions.trash_session(store, SID, task_title="t")
    assert sessions.restore_session(store, SID) is True
    assert a.read_text() == "hello" and b.read_text() == "world"
    assert not sessions.in_trash(store, SID)
    assert not (trash / SID).exists()


def test_restore_does_not_overwrite_existing_original(env):
    projects, trash, store = env
    a = _transcript(projects, "-home-a", text="old")
    sessions.trash_session(store, SID, task_title="t")
    a.write_text("new")
    assert sessions.restore_session(store, SID) is True
    assert a.read_text() == "new"
    assert (trash / SID / "-home-a" / f"{SID}.jsonl").read_text() == "old"
    assert not sessions.in_trash(store, SID)


def test_restore_unknown_returns_false(env):
    _, _, store = env
    assert sessions.restore_session(store, SID) is False


def test_purge_only_expired(env):
    projects, trash, store = env
    _transcript(projects, "-home-a")
    sessions.trash_session(store, SID, task_title="old", now="2026-11-01T00:00:00+00:00")
    sessions.trash_session(store, "fresh-id", task_title="new", now="2026-12-20T00:00:00+00:00")
    purged = sessions.purge_expired(store, now="2026-12-23T00:00:00+00:00")
    assert purged == [SID]
    assert not (trash / SID).exists()
    assert not sessions.in_trash(store, SID)
    assert sessions.in_trash(store, "fresh-id")


def test_purge_respects_days_and_boundary(env):
    _, _, store = env
    sessions.trash_session(store, SID, task_title="t", now="2026-12-01T00:00:00+00:00")
    assert sessions.purge_expired(store, now="2026-12-31T00:00:00+00:00") == []
    assert sessions.purge_expired(store, days=10, now="2026-12-31T00:00:00+00:00") == [SID]


def test_transcript_exists_only_with_a_jsonl(env):
    projects, _, _ = env
    (projects / "-home-u-proj" / SID).mkdir(parents=True)  # a folder alone can't be resumed
    assert not sessions.transcript_exists(SID)
    _transcript(projects, "-home-u-proj")
    assert sessions.transcript_exists(SID)
