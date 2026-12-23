"""The todo popups shown inside herdr (herdr plugin panes, placement "popup").

`MenuApp` is the task picker: every main task with its subtasks indented
under it, the cursor starting on the current herdr workspace's task. `enter`
closes the picker and opens the selected task's Claude session in its own
popup (`todo session`); `e` opens the task's settings. With `start="add"` it
opens straight into the add form and closes after saving.

All behaviour lives in flows.py; this module only collects input and shows
flows' messages as notifications.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, ListItem, ListView, TextArea

import flows
import launcher
from db import Store
from task import Task

MENU_HINT = (
    "[b]enter[/] open Claude  [b]e[/] settings  [b]space[/] done  [b]←/→[/] fold  "
    "[b]a[/] new todo  [b]s[/] new subtask  [b]d[/] delete  [b]esc[/] close"
)
EXPANDED_MARK = "▾"
COLLAPSED_MARK = "▸"
FORM_HINT = "[b]tab[/] next field  ·  [b]ctrl+s[/] save  ·  [b]esc[/] cancel"


@dataclass
class TaskFormResult:
    title: str = ""
    initial_context: str = ""
    folder: str = ""
    session_id: str = ""
    agent_kind: str = "claude"


def _wrap_index(current: int, delta: int, count: int) -> int:
    return (current + delta) % count if count else 0


class TaskForm(ModalScreen["TaskFormResult | None"]):
    """Add or edit a task: title, initial context, folder (main tasks only)
    and an optional session id (a trashed one is brought back)."""

    DEFAULT_CSS = """
    TaskForm { align: center middle; }
    #form { width: 100%; height: auto; max-height: 100%; padding: 0 1;
            background: $panel; border: round $primary; }
    #form .label { color: $text-muted; height: 1; }
    #form Input { height: 1; border: none; padding: 0; background: $boost; }
    #form Input:focus { background: $accent 20%; }
    #form TextArea { height: 6; border: none; background: $boost; }
    #form #heading { color: $accent; text-style: bold; }
    #form #form-hint { color: $text-muted; padding-top: 1; }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "save", "Save", priority=True),
        Binding("tab", "focus_field(1)", "", priority=True),
        Binding("shift+tab", "focus_field(-1)", "", priority=True),
        Binding("down", "focus_field(1)", ""),
        Binding("up", "focus_field(-1)", ""),
    ]

    def __init__(
        self, heading: str, *, initial: TaskFormResult | None = None, show_folder: bool = True
    ) -> None:
        super().__init__()
        self._heading = heading
        self._initial = initial or TaskFormResult()
        self._show_folder = show_folder

    def compose(self) -> ComposeResult:
        init = self._initial
        with Vertical(id="form"):
            yield Label(self._heading, id="heading")
            yield Label("Title", classes="label")
            yield Input(init.title, id="title", placeholder="What is the goal?")
            yield Label("Initial context", classes="label")
            yield TextArea(init.initial_context, id="context")
            if self._show_folder:
                yield Label("Folder", classes="label")
                yield Input(init.folder, id="folder", placeholder="empty: ~/TodoList/<title>")
            yield Label("Session id", classes="label")
            yield Input(init.session_id, id="session", placeholder="optional: revive from trash")
            yield Label(f"Agent: {init.agent_kind}", classes="label", id="agent")
            yield Label(FORM_HINT, id="form-hint")

    def on_mount(self) -> None:
        self.query_one("#title", Input).focus()

    def _fields(self) -> list[Any]:
        ids = ["#title", "#context"] + (["#folder"] if self._show_folder else []) + ["#session"]
        return [self.query_one(i) for i in ids]

    def action_focus_field(self, delta: int) -> None:
        fields = self._fields()
        focused = self.focused
        current = fields.index(focused) if focused in fields else 0
        fields[_wrap_index(current, delta, len(fields))].focus()

    @on(Input.Submitted)
    def _on_submit(self, event: Input.Submitted) -> None:
        if event.input is self._fields()[-1]:
            self.action_save()
        else:
            self.action_focus_field(1)

    def action_save(self) -> None:
        result = TaskFormResult(
            title=self.query_one("#title", Input).value.strip(),
            initial_context=self.query_one("#context", TextArea).text.strip(),
            folder=self.query_one("#folder", Input).value.strip() if self._show_folder else "",
            session_id=self.query_one("#session", Input).value.strip(),
        )
        if not result.title:
            self.app.notify("A title is required.", severity="warning")
            return
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TaskRow(ListItem):
    """One picker row: title on the left (subtasks indented), status right."""

    def __init__(self, task: Task) -> None:
        classes = ["main" if task.is_main else "sub"]
        if task.done:
            classes.append("done")
        super().__init__(classes=" ".join(classes))
        self.task_id = task.id
        self._title = row_title(task)
        self._meta = row_meta(task)

    def compose(self) -> ComposeResult:
        with Horizontal(classes="row"):
            yield Label(self._title, classes="title", markup=False)
            yield Label(self._meta, classes="meta", markup=False)


def row_title(task: Task) -> str:
    """Picker title: main tasks with subtasks get a fold marker."""
    if task.is_main and task.subtasks:
        return f"{COLLAPSED_MARK if task.collapsed else EXPANDED_MARK} {task.title}"
    if task.is_main:
        return f"  {task.title}"
    return task.title


def row_meta(task: Task) -> str:
    """The right-hand status of a picker row."""
    if task.done:
        return "done"
    parts = []
    if task.is_main:
        done, total = task.progress()
        if total:
            parts.append(f"{done}/{total}")
    if task.session_id:
        parts.append("resume")
    return "  ".join(parts)


def flatten(mains: list[Task]) -> list[Task]:
    """Picker order: each main task followed by its subtasks, unless the main
    task is collapsed."""
    rows: list[Task] = []
    for main in mains:
        rows.append(main)
        if not main.collapsed:
            rows.extend(main.subtasks)
    return rows


class MenuApp(App[None]):
    """The task picker: all todos and subtasks."""

    CSS = """
    Screen { padding: 0 1; }
    #heading { color: $accent; text-style: bold; height: 1; }
    #tasks { height: 1fr; border: round $primary; }
    #tasks > ListItem { height: 1; }
    .row { height: 1; }
    .row .title { width: 1fr; }
    .row .meta { width: auto; color: $text-muted; padding-left: 2; }
    .main .title { text-style: bold; }
    .sub .title { padding-left: 3; }
    .done .title { color: $text-muted; text-style: strike; }
    #hint { color: $text-muted; height: auto; }
    """

    BINDINGS = [
        Binding("c", "open", "Open Claude"),
        Binding("e", "edit", "Settings"),
        Binding("space", "toggle", "Done"),
        Binding("a", "add_main", "New todo"),
        Binding("s", "add_sub", "New subtask"),
        Binding("d", "delete", "Delete"),
        Binding("left", "fold(True)", "Collapse"),
        Binding("right", "fold(False)", "Expand"),
        Binding("z", "fold_toggle", "Fold"),
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close"),
    ]

    def __init__(self, store: Store, main_id: str | None = None, *, start: str = "menu") -> None:
        super().__init__()
        self.store = store
        self.main_id = main_id
        self.start = start
        self.rows: list[Task] = []
        self.opened: str | None = None  # task id whose session popup was requested

    # ------------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        yield Label("Todos", id="heading")
        yield ListView(id="tasks")
        yield Label(MENU_HINT, id="hint")

    def on_mount(self) -> None:
        self.refresh_rows(select_id=self.main_id)
        self.query_one("#tasks", ListView).focus()
        if self.start == "add":
            self.action_add_main(exit_after=True)

    def refresh_rows(self, select_id: str | None = None) -> None:
        list_view = self.query_one("#tasks", ListView)
        if select_id is None:
            current = self.selected()
            select_id = current.id if current else None
        old_index = list_view.index or 0
        self.rows = flatten(self.store.list_tasks())
        list_view.clear()
        list_view.extend(TaskRow(task) for task in self.rows)
        if not self.rows:
            return
        ids = [t.id for t in self.rows]
        list_view.index = ids.index(select_id) if select_id in ids else min(old_index, len(ids) - 1)

    def selected(self) -> Task | None:
        index = self.query_one("#tasks", ListView).index
        if index is None or not (0 <= index < len(self.rows)):
            return None
        return self.rows[index]

    def selected_main(self) -> Task | None:
        task = self.selected()
        if task is None or task.is_main:
            return task
        return next((t for t in self.rows if t.id == task.parent_id), None)

    # ------------------------------------------------------------------ running flows

    def run_flow(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a flows call and report problems instead of crashing the popup.
        Returns the call's result, or None if it failed outright."""
        try:
            return fn(*args, **kwargs)
        except flows.SyncFailed as e:
            self.notify(f"Saved, but herdr was not updated: {e}", severity="warning")
            return True
        except (ValueError, KeyError, launcher.HerdrError, OSError) as e:
            self.notify(str(e).strip("'\""), severity="error")
            return None

    # ------------------------------------------------------------------ actions

    def action_add_main(self, exit_after: bool = False) -> None:
        def saved(result: TaskFormResult | None) -> None:
            if result is not None:
                task = self.run_flow(
                    flows.add_main,
                    self.store,
                    result.title,
                    initial_context=result.initial_context,
                    folders=[result.folder] if result.folder else [],
                    session_id=result.session_id or None,
                )
                if task:
                    self.notify(f"Added: {result.title}")
                self.refresh_rows(select_id=getattr(task, "id", None))
            if exit_after:
                self.exit()

        self.push_screen(TaskForm("New todo"), saved)

    def action_add_sub(self) -> None:
        main = self.selected_main()
        if main is None:
            self.notify("Pick a todo first.", severity="warning")
            return

        def saved(result: TaskFormResult | None) -> None:
            if result is None:
                return
            task = self.run_flow(
                flows.add_sub,
                self.store,
                main.id,
                result.title,
                initial_context=result.initial_context,
                session_id=result.session_id or None,
            )
            if task:
                self.notify(f"Added subtask: {result.title}")
            self.refresh_rows(select_id=getattr(task, "id", None))

        self.push_screen(TaskForm(f"New subtask of {main.title}", show_folder=False), saved)

    def action_edit(self) -> None:
        task = self.selected()
        if task is None:
            return
        initial = TaskFormResult(
            title=task.title,
            initial_context=task.initial_context,
            folder=task.folders[0] if task.folders else "",
            session_id=task.session_id or "",
            agent_kind=task.agent_kind,
        )

        def saved(result: TaskFormResult | None) -> None:
            if result is None:
                return
            fields: dict[str, Any] = {
                "title": result.title,
                "initial_context": result.initial_context,
                "session_id": result.session_id or None,
            }
            if task.is_main:
                fields["folders"] = (
                    [result.folder, *task.folders[1:]] if result.folder else task.folders[1:]
                )
            if self.run_flow(flows.edit, self.store, task.id, **fields):
                self.notify(f"Saved: {result.title}")
            self.refresh_rows(select_id=task.id)

        heading = f"Settings: {task.title}"
        self.push_screen(TaskForm(heading, initial=initial, show_folder=task.is_main), saved)

    def action_toggle(self) -> None:
        task = self.selected()
        if task is None:
            return
        if not task.is_main and task.done:
            if self.run_flow(flows.uncomplete, self.store, task.id):
                self.notify(f"Reopened: {task.title}")
            self.refresh_rows(select_id=task.id)
            return
        result = self.run_flow(flows.complete, self.store, task.id)
        if isinstance(result, flows.CompleteResult):
            self.notify(result.message, severity="information" if result.closed else "warning")
        self.refresh_rows(select_id=task.id)

    def action_delete(self) -> None:
        task = self.selected()
        if task is None:
            return
        result = self.run_flow(flows.delete, self.store, task.id)
        if isinstance(result, flows.CompleteResult):
            self.notify(result.message, severity="information" if result.closed else "warning")
        self.refresh_rows()

    def action_fold(self, collapsed: bool) -> None:
        """Collapse or expand the selected todo (on a subtask: its parent). The
        cursor lands on the todo, since its subtasks may disappear."""
        main = self.selected_main()
        if main is None:
            return
        if main.collapsed != collapsed:
            self.run_flow(flows.set_collapsed, self.store, main.id, collapsed)
        self.refresh_rows(select_id=main.id)

    def action_fold_toggle(self) -> None:
        main = self.selected_main()
        if main is not None:
            self.action_fold(not main.collapsed)

    def action_open(self) -> None:
        """Close the picker and open the task's Claude session in its own popup
        (herdr shows one popup at a time)."""
        task = self.selected()
        if task is None:
            return
        try:
            launcher.open_session_popup(task.id)
        except (ValueError, OSError) as e:
            self.notify(str(e), severity="error")
            return
        self.opened = task.id
        self.exit()

    @on(ListView.Selected, "#tasks")
    def _on_selected(self) -> None:
        self.action_open()

    def action_close(self) -> None:
        self.exit()
