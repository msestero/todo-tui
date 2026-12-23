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
from popup import MenuApp, TaskForm, _sub_label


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

    monkeypatch.setattr(flows, "open_session", record("open", "ready"))
    monkeypatch.setattr(
        flows, "complete", record("complete", flows.CompleteResult("Done: x", True))
    )
    monkeypatch.setattr(flows, "delete", record("delete", flows.CompleteResult("Deleted: x", True)))
    return seen


def _labels(app: MenuApp) -> list[str]:
    return [str(item.query_one("Label").render()) for item in app.query("ListItem")]


@sync
async def test_menu_shows_current_task_and_subtasks(store):
    main = store.add_task("Main")
    store.add_task("Part", parent_id=main.id)
    done = store.add_task("Finished", parent_id=main.id)
    store.set_done(done.id, True)
    store.add_task("Other main")
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert [t.title for t in app.rows] == ["Main", "Part", "Finished"]
        labels = _labels(app)
        assert labels[0].startswith("● Main") and "1/2" in labels[0]
        assert labels[1] == "  [ ] Part"
        assert labels[2] == "  [x] Finished"


@sync
async def test_menu_lists_all_todos_outside_a_todo_workspace(store):
    store.add_task("A")
    store.add_task("B")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert [t.title for t in app.rows] == ["A", "B"]
        assert str(app.query_one("#heading").render()) == "Todos"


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
async def test_open_closes_popup_on_success(store, calls):
    main = store.add_task("Main")
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await pilot.pause()
    assert calls == [("open", main.id)]
    assert app.return_code == 0 or app.return_code is None


@sync
async def test_open_failure_is_reported_and_popup_stays(store, monkeypatch):
    main = store.add_task("Main")

    def boom(store, task_id):
        raise launcher.HerdrError("herdr not running")

    monkeypatch.setattr(flows, "open_session", boom)
    app = MenuApp(store, main.id)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await pilot.pause()
        assert app.is_running
        assert any("herdr not running" in str(n.message) for n in app._notifications)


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


def test_sub_label_escapes_nothing_and_keeps_brackets():
    from task import Task

    assert str(_sub_label(Task(id="1", title="fix [bug]", parent_id="p"))) == "  [ ] fix [bug]"
