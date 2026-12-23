"""Tests for the todo popups (src/popup.py) using Textual's test pilot.

flows' herdr-facing calls are replaced with recorders; the Store is real.
"""

from __future__ import annotations

import asyncio
import functools

import pytest

import flows
import launcher
from db import Store
from popup import MenuApp, TaskForm, TaskRow, row_meta


def sync(fn):
    """Run an async test with asyncio.run (no pytest async plugin installed)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = Store(tmp_path / "todo.db")
    # No herdr in tests: make every sync a no-op.
    monkeypatch.setattr(flows, "sync_now", lambda store: None)
    yield s
    s.close()


@pytest.fixture
def calls(monkeypatch):
    seen: list[tuple] = []

    def record(name, result):
        def fn(store, task_id, *args, **kwargs):
            seen.append((name, task_id))
            return result

        return fn

    monkeypatch.setattr(
        launcher, "open_session_popup", lambda task_id: seen.append(("open", task_id))
    )
    monkeypatch.setattr(
        flows, "complete", record("complete", flows.CompleteResult("Done: x", True))
    )
    monkeypatch.setattr(flows, "delete", record("delete", flows.CompleteResult("Deleted: x", True)))
    return seen


def _rows(app: MenuApp) -> list[tuple[str, str, set[str]]]:
    """(title, right-hand status, row classes) for every picker row."""
    out = []
    for row in app.query(TaskRow):
        title, meta = (str(label.render()) for label in row.query("Label"))
        out.append((title, meta, set(row.classes)))
    return out


@sync
async def test_picker_lists_every_todo_with_indented_subtasks_and_no_checkboxes(store):
    main = store.add_task("Main", session_id="s-main")
    store.add_task("Part", parent_id=main.id)
    done = store.add_task("Finished", parent_id=main.id)
    store.set_done(done.id, True)
    store.add_task("Other main")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = _rows(app)
        assert [(t, m) for t, m, _ in rows] == [
            ("▾ Main", "1/2  resume"),
            ("Part", ""),
            ("Finished", "done"),
            ("  Other main", ""),
        ]
        assert "main" in rows[0][2] and "sub" in rows[1][2] and "done" in rows[2][2]
        assert not any("[x]" in t or "[ ]" in t for t, _, _ in rows)


@sync
async def test_cursor_starts_on_current_workspace_task(store):
    store.add_task("A")
    b = store.add_task("B")
    app = MenuApp(store, b.id)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.selected().id == b.id
        assert str(app.query_one("#heading").render()) == "Todos"


@sync
async def test_titles_are_shown_literally(store):
    store.add_task("fix [bug] now")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app)[0][0] == "  fix [bug] now"


@sync
async def test_add_main_through_form(store):
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, TaskForm)
        await pilot.press(*"Write docs")
        await pilot.press("tab")
        await pilot.press(*"for users")
        await pilot.press("ctrl+s")
        await pilot.pause()
        tasks = store.list_tasks()
        assert [(t.title, t.initial_context) for t in tasks] == [("Write docs", "for users")]
        assert [t.title for t in app.rows] == ["Write docs"]


@sync
async def test_form_requires_title_and_esc_cancels(store):
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.press("a")
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, TaskForm)  # still open: no title
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, TaskForm)
        assert store.list_tasks() == []


@sync
async def test_add_subtask_goes_under_selected_subtasks_parent_and_is_selected(store):
    main = store.add_task("Main")
    store.add_task("First", parent_id=main.id)
    store.add_task("Other")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#tasks").index = 1  # "First", a subtask of Main
        await pilot.press("s")
        await pilot.pause()
        await pilot.press(*"Second")
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert [s.title for s in store.get(main.id).subtasks] == ["First", "Second"]
        assert app.selected().title == "Second"


@sync
async def test_add_subtask_to_current_task(store):
    main = store.add_task("Main")
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.press("s")
        await pilot.pause()
        assert len(app.screen.query("#folder")) == 0  # subtasks use the parent's folder
        await pilot.press(*"Part")
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert [s.title for s in store.get(main.id).subtasks] == ["Part"]


@sync
async def test_edit_prefills_and_saves(store):
    main = store.add_task("Main", initial_context="old", folders=["~/m"])
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.press("e")
        await pilot.pause()
        form = app.screen
        assert form.query_one("#title").value == "Main"
        assert form.query_one("#context").text == "old"
        assert form.query_one("#folder").value == "~/m"
        assert "Settings: Main" in str(form.query_one("#heading").render())
        assert "claude" in str(form.query_one("#agent").render())
        form.query_one("#title").value = "Main v2"
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert store.get(main.id).title == "Main v2"


@sync
async def test_space_completes_selected_and_reopens_done_sub(store, calls, monkeypatch):
    main = store.add_task("Main")
    sub = store.add_task("Part", parent_id=main.id)
    store.set_done(sub.id, True)
    reopened: list[str] = []
    monkeypatch.setattr(flows, "uncomplete", lambda st, tid: reopened.append(tid) or True)
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#tasks").index = 1
        await pilot.press("space")
        await pilot.pause()
        assert reopened == [sub.id]
        app.query_one("#tasks").index = 0
        await pilot.press("space")
        await pilot.pause()
        assert calls == [("complete", main.id)]


@sync
async def test_enter_opens_session_popup_for_selected_subtask_and_closes(store, calls):
    main = store.add_task("Main")
    sub = store.add_task("Part", parent_id=main.id)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#tasks").index = 1
        await pilot.press("enter")
        await pilot.pause()
    assert calls == [("open", sub.id)]
    assert app.opened == sub.id


@sync
async def test_enter_in_settings_form_does_not_open_a_session(store, calls):
    main = store.add_task("Main")
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.press("e")
        await pilot.pause()
        await pilot.press("enter")  # moves to the next field
        await pilot.pause()
        assert isinstance(app.screen, TaskForm)
    assert calls == []


@sync
async def test_open_failure_is_reported_and_popup_stays(store, monkeypatch):
    main = store.add_task("Main")

    def boom(task_id):
        raise OSError("cannot start herdr")

    monkeypatch.setattr(launcher, "open_session_popup", boom)
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await pilot.pause()
        assert app.is_running
        assert any("cannot start herdr" in str(n.message) for n in app._notifications)


@sync
async def test_delete_selected(store, calls):
    main = store.add_task("Main")
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.press("d")
        await pilot.pause()
    assert calls == [("delete", main.id)]


@sync
async def test_start_add_opens_form_and_exits_after_save(store):
    app = MenuApp(store, None, start="add")
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, TaskForm)
        await pilot.press(*"Quick")
        await pilot.press("ctrl+s")
        await pilot.pause()
    assert [t.title for t in store.list_tasks()] == ["Quick"]


@sync
async def test_sync_failure_is_a_warning_not_a_crash(store, monkeypatch):
    def failing_sync(store):
        raise flows.SyncFailed("no herdr")

    monkeypatch.setattr(flows, "sync_now", failing_sync)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.press("a")
        await pilot.press(*"Saved")
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert [t.title for t in store.list_tasks()] == ["Saved"]
        assert any("herdr was not updated" in str(n.message) for n in app._notifications)


def test_row_meta():
    from task import Task

    main = Task(id="m", title="M", session_id="s")
    main.subtasks = [
        Task(id="a", title="a", parent_id="m", done_at="t"),
        Task(id="b", title="b", parent_id="m"),
    ]
    assert row_meta(main) == "1/2  resume"
    assert row_meta(main.subtasks[0]) == "done"
    assert row_meta(main.subtasks[1]) == ""


@sync
async def test_left_collapses_from_a_subtask_and_right_expands(store, monkeypatch):
    synced = []
    monkeypatch.setattr(flows, "sync_now", lambda st: synced.append(1))
    main = store.add_task("Main")
    store.add_task("Part", parent_id=main.id)
    store.add_task("Other")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#tasks").index = 1  # on the subtask
        await pilot.press("left")
        await pilot.pause()
        assert store.get(main.id).collapsed
        assert [t for t, _, _ in _rows(app)] == ["▸ Main", "  Other"]
        assert app.selected().id == main.id
        await pilot.press("right")
        await pilot.pause()
        assert not store.get(main.id).collapsed
        assert [t for t, _, _ in _rows(app)] == ["▾ Main", "Part", "  Other"]
        await pilot.press("z")
        await pilot.pause()
        assert store.get(main.id).collapsed
    assert len(synced) == 3


@sync
async def test_collapsed_state_survives_reopening(store):
    main = store.add_task("Main")
    store.add_task("Part", parent_id=main.id)
    store.update_task(main.id, collapsed=True)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert [t for t, _, _ in _rows(app)] == ["▸ Main"]
