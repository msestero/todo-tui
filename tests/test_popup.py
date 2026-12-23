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
from popup import MenuApp, TaskForm, TaskRow, ago, days_left, main_meta


def sync(fn):
    """Run an async test with asyncio.run (no pytest async plugin installed)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@pytest.fixture(autouse=True)
def no_status(monkeypatch):
    """No herdr in tests: no task has a running Claude unless a test says so."""
    import popup

    monkeypatch.setattr(popup, "agent_statuses", lambda: {})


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

    monkeypatch.setattr(launcher, "open_detached", lambda task_id: seen.append(("open", task_id)))
    monkeypatch.setattr(
        flows, "complete", record("complete", flows.CompleteResult("Done: x", True))
    )
    monkeypatch.setattr(flows, "delete", record("delete", flows.CompleteResult("Deleted: x", True)))
    return seen


def _rows(app: MenuApp) -> list[tuple[str, str]]:
    """(title, right-hand text) for every selectable row, top to bottom."""
    out = []
    for row in app.query(TaskRow):
        title, meta = (str(label.render()) for label in row.query("Label"))
        out.append((title, meta))
    return out


def _focused_title(app: MenuApp) -> str:
    assert isinstance(app.focused, TaskRow)
    return str(app.focused.query("Label").first().render())


@sync
async def test_cards_show_open_todos_and_open_subtasks_only(store):
    main = store.add_task("Main", initial_context="Why it matters\nmore detail")
    store.add_task("Part", parent_id=main.id)
    done = store.add_task("Finished", parent_id=main.id)
    store.set_done(done.id, True)
    store.add_task("Other main")
    gone = store.add_task("Gone")
    store.set_done(gone.id, True)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app) == [("▾ Main", "1 open"), ("○ Part", ""), ("  Other main", "")]
        assert len(app.query(".card")) == 2
        contexts = [str(c.render()) for c in app.query(".context")]
        assert contexts == ["Why it matters"]


@sync
async def test_running_claude_shows_on_rows(store, monkeypatch):
    import popup

    main = store.add_task("Main")
    sub = store.add_task("Part", parent_id=main.id)
    monkeypatch.setattr(
        popup, "agent_statuses", lambda: {f"todo-{main.id}": "working", f"todo-{sub.id}": "blocked"}
    )
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app) == [("▾ Main", "1 open  ·  ● working"), ("● Part", "needs you")]
        assert app.query_one(".sub-row .meta").has_class("blocked")


@sync
async def test_cursor_starts_on_current_workspace_task_and_arrows_move(store):
    store.add_task("A")
    b = store.add_task("B")
    store.add_task("b1", parent_id=b.id)
    app = MenuApp(store, b.id)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.selected().id == b.id
        await pilot.press("down")
        assert _focused_title(app) == "○ b1"
        await pilot.press("down")  # stays on the last row
        assert _focused_title(app) == "○ b1"
        await pilot.press("up", "up")
        assert _focused_title(app) == "  A"


@sync
async def test_titles_are_shown_literally(store):
    store.add_task("fix [bug] now")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app)[0][0] == "  fix [bug] now"


@sync
async def test_add_main_through_form_tab_moves_between_fields(store):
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
        assert app.view == "todos"
        assert [t.title for t in app.rows] == ["Write docs"]


@sync
async def test_arrows_in_form_do_not_move_the_list(store):
    store.add_task("A")
    store.add_task("B")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("e")
        await pilot.pause()
        await pilot.press("down")
        await pilot.press("escape")
        await pilot.pause()
        assert _focused_title(app) == "  A"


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
async def test_add_subtask_goes_under_selected_rows_todo_and_is_selected(store):
    main = store.add_task("Main")
    store.add_task("First", parent_id=main.id)
    store.add_task("Other")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")  # "First", a subtask of Main
        await pilot.press("s")
        await pilot.pause()
        assert len(app.screen.query("#folder")) == 0  # subtasks use the parent's folder
        await pilot.press(*"Second")
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert [s.title for s in store.get(main.id).subtasks] == ["First", "Second"]
        assert _focused_title(app) == "○ Second"


@sync
async def test_adding_a_subtask_expands_a_collapsed_todo(store):
    main = store.add_task("Main")
    store.add_task("First", parent_id=main.id)
    store.update_task(main.id, collapsed=True)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("s", *"Second", "ctrl+s")
        await pilot.pause()
        assert not store.get(main.id).collapsed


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
async def test_space_marks_done_and_cursor_moves_to_next(store, calls):
    store.add_task("A")
    b = store.add_task("B")
    store.add_task("C")
    app = MenuApp(store, b.id)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()
    assert calls == [("complete", b.id)]


@sync
async def test_done_task_moves_to_trash_and_restores(store, monkeypatch):
    monkeypatch.setattr(flows, "complete", lambda st, tid: _real_complete(st, tid))
    main = store.add_task("Main")
    sub = store.add_task("Part", parent_id=main.id)
    store.add_task("Stays", parent_id=main.id)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "space")
        await pilot.pause()
        assert [t for t, _ in _rows(app)] == ["▾ Main", "○ Stays"]
        await pilot.press("tab")
        await pilot.pause()
        assert app.view == "trash"
        rows = _rows(app)
        assert rows[0][0] == "Part" and "30d left" in rows[0][1]
        assert [str(c.render()) for c in app.query(".context")] == ["subtask of Main"]
        await pilot.press("r")
        await pilot.pause()
        assert _rows(app) == []
        assert not store.get(sub.id).done
        await pilot.press("tab")
        await pilot.pause()
        assert [t for t, _ in _rows(app)] == ["▾ Main", "○ Part", "○ Stays"]


def _real_complete(store, task_id):
    store.set_done(task_id, True)
    return flows.CompleteResult("Done", True)


@sync
async def test_trash_restores_the_selected_entry_not_a_stale_position(store):
    a = store.add_task("A")
    b = store.add_task("B")
    store.update_task(a.id, done_at="2026-12-20T00:00:00+00:00")
    store.update_task(b.id, done_at="2026-12-22T00:00:00+00:00")
    store.add_task("Open1")
    store.add_task("Open2")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")  # second row in the todos view
        await pilot.press("tab")
        await pilot.pause()
        assert _focused_title(app) == "B"  # newest first, cursor at the top
        await pilot.press("r")
        await pilot.pause()
    assert not store.get(b.id).done and store.get(a.id).done


@sync
async def test_delete_forever_needs_x_twice(store):
    a = store.add_task("A")
    store.set_done(a.id, True)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.press("tab")
        await pilot.pause()
        await pilot.press("x")
        await pilot.pause()
        assert store.get(a.id) is not None
        await pilot.press("x")
        await pilot.pause()
    assert store.get(a.id) is None


@sync
async def test_empty_views_explain_themselves(store):
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "Press a" in str(app.query(".empty").last().render())
        await pilot.press("tab")
        await pilot.pause()
        assert "30 days" in str(app.query(".empty").last().render())


@sync
async def test_enter_opens_selected_subtask_and_closes(store, calls):
    main = store.add_task("Main")
    sub = store.add_task("Part", parent_id=main.id)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
    assert calls == [("open", sub.id)]
    assert app.opened == sub.id


@sync
async def test_click_opens_the_clicked_task(store, calls):
    store.add_task("Main")
    other = store.add_task("Other")
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = list(app.query(TaskRow))
        await pilot.click(rows[1])
        await pilot.pause()
    assert calls == [("open", other.id)]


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
async def test_open_failure_is_reported_and_menu_stays(store, monkeypatch):
    store.add_task("Main")

    def boom(task_id):
        raise OSError("cannot start herdr")

    monkeypatch.setattr(launcher, "open_detached", boom)
    app = MenuApp(store, None)
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        assert app.is_running
        assert any("cannot start herdr" in str(n.message) for n in app._notifications)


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
        await pilot.press("down", "left")
        await pilot.pause()
        assert store.get(main.id).collapsed
        assert [t for t, _ in _rows(app)] == ["▸ Main", "  Other"]
        assert app.selected().id == main.id
        await pilot.press("right")
        await pilot.pause()
        assert [t for t, _ in _rows(app)] == ["▾ Main", "○ Part", "  Other"]
        await pilot.press("z")
        await pilot.pause()
        assert store.get(main.id).collapsed
    assert len(synced) == 3


def test_meta_and_dates():
    from datetime import UTC, datetime

    from task import Task

    main = Task(id="m", title="M", subtasks=[Task(id="a", title="a", parent_id="m")])
    assert main_meta(main, None) == "1 open"
    assert main_meta(main, "idle") == "1 open  ·  ● ready"
    now = datetime(2026, 12, 23, tzinfo=UTC)
    assert ago("2026-12-23T01:00:00+00:00", now) == "today"
    assert ago("2026-12-22T00:00:00+00:00", now) == "1 day ago"
    assert ago("2026-12-20T00:00:00.123456+00:00", now) == "2 days ago"  # 2d 23h
    assert days_left("2026-12-20T00:00:00+00:00", now) == 27
    assert days_left("2026-10-01T00:00:00+00:00", now) == 0
