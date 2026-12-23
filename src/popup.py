"""The todo popups shown inside herdr (herdr plugin panes, placement "popup").

`MenuApp` opens on the main task of the current herdr workspace: the task and
its subtasks with keys to add, edit, check off, delete and open Claude. When
the workspace is not a todo, it lists every main task instead. With
`start="add"` it opens straight into the add form and closes after saving.

All behaviour lives in flows.py; this module only collects input and shows
flows' messages as notifications.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, ListItem, ListView, TextArea

import flows
import launcher
from db import Store
from task import Task

MENU_HINT = (
    "[b]a[/] add todo  [b]s[/] add subtask  [b]e[/] edit  [b]space[/] done  "
    "[b]c[/] open Claude  [b]d[/] delete  [b]esc[/] close"
)
FORM_HINT = "[b]tab[/] next field  ·  [b]ctrl+s[/] save  ·  [b]esc[/] cancel"


@dataclass
class TaskFormResult:
    title: str = ""
    initial_context: str = ""
    folder: str = ""
    session_id: str = ""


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


class MenuApp(App[None]):
    """The todo menu for one herdr workspace (or all todos)."""

    CSS = """
    Screen { padding: 0 1; }
    #heading { color: $accent; text-style: bold; height: 1; }
    #tasks { height: 1fr; border: round $primary; }
    #hint { color: $text-muted; height: auto; }
    """

    BINDINGS = [
        Binding("a", "add_main", "Add todo"),
        Binding("s", "add_sub", "Add subtask"),
        Binding("e", "edit", "Edit"),
        Binding("space", "toggle", "Done"),
        Binding("c", "open", "Open Claude"),
        Binding("d", "delete", "Delete"),
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close"),
    ]

    def __init__(self, store: Store, main_id: str | None = None, *, start: str = "menu") -> None:
        super().__init__()
        self.store = store
        self.main_id = main_id
        self.start = start
        self.rows: list[Task] = []

    # ------------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        yield Label("", id="heading")
        yield ListView(id="tasks")
        yield Label(MENU_HINT, id="hint")

    def on_mount(self) -> None:
        self.refresh_rows()
        self.query_one("#tasks", ListView).focus()
        if self.start == "add":
            self.action_add_main(exit_after=True)

    @property
    def current_main(self) -> Task | None:
        return self.store.get(self.main_id) if self.main_id else None

    def refresh_rows(self) -> None:
        main = self.current_main
        if main is None or not main.is_main:
            self.main_id = None
            self.rows = self.store.list_tasks()
            heading = "Todos"
            labels = [_main_label(t) for t in self.rows]
        else:
            self.rows = [main, *main.subtasks]
            heading = main.title
            labels = [_main_label(main)] + [_sub_label(s) for s in main.subtasks]
        self.query_one("#heading", Label).update(heading)
        list_view = self.query_one("#tasks", ListView)
        index = list_view.index
        list_view.clear()
        list_view.extend(ListItem(Label(text)) for text in labels)
        if self.rows:
            list_view.index = min(index or 0, len(self.rows) - 1)

    def selected(self) -> Task | None:
        index = self.query_one("#tasks", ListView).index
        if index is None or not (0 <= index < len(self.rows)):
            return None
        return self.rows[index]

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
        finally:
            self.refresh_rows()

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
            if exit_after:
                self.exit()

        self.push_screen(TaskForm("New todo"), saved)

    def action_add_sub(self) -> None:
        main = self.current_main or self.selected()
        if main is None:
            self.notify("Pick a todo first.", severity="warning")
            return

        def saved(result: TaskFormResult | None) -> None:
            if result is not None and self.run_flow(
                flows.add_sub,
                self.store,
                main.id,
                result.title,
                initial_context=result.initial_context,
                session_id=result.session_id or None,
            ):
                self.notify(f"Added subtask: {result.title}")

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

        self.push_screen(TaskForm("Edit", initial=initial, show_folder=task.is_main), saved)

    def action_toggle(self) -> None:
        task = self.selected()
        if task is None:
            return
        if not task.is_main and task.done:
            if self.run_flow(flows.uncomplete, self.store, task.id):
                self.notify(f"Reopened: {task.title}")
            return
        result = self.run_flow(flows.complete, self.store, task.id)
        if isinstance(result, flows.CompleteResult):
            self.notify(result.message, severity="information" if result.closed else "warning")

    def action_delete(self) -> None:
        task = self.selected()
        if task is None:
            return
        result = self.run_flow(flows.delete, self.store, task.id)
        if isinstance(result, flows.CompleteResult):
            self.notify(result.message, severity="information" if result.closed else "warning")

    def action_open(self) -> None:
        task = self.selected()
        if task is None:
            return
        outcome = self.run_flow(flows.open_session, self.store, task.id)
        if outcome in ("switched", "ready", "waiting"):
            # Close the popup so the user lands in the session's tab.
            self.exit()

    @on(ListView.Selected, "#tasks")
    def _on_selected(self) -> None:
        self.action_open()

    def action_close(self) -> None:
        self.exit()


def _main_label(task: Task) -> Text:
    done, total = task.progress()
    label = Text(f"● {task.title}")
    if total:
        label.append(f"  {done}/{total}", style="dim")
    return label


def _sub_label(task: Task) -> Text:
    if task.done:
        return Text(f"  [x] {task.title}", style="dim")
    return Text(f"  [ ] {task.title}")
