"""The todo menu shown inside herdr (a herdr plugin pane, placement "popup").

`MenuApp` shows every open todo as a card: a colored accent bar, the title,
a line of its initial context, its open subtasks underneath with a status dot
each, and the live state of each task's Claude. `enter` (or a click) closes
the menu and switches to the task's tab, starting its Claude there. `space`
marks a task done, which moves it to the Trash view (`tab`), where it can be
restored for 30 days. `e` edits a task's settings.

All behaviour lives in flows.py; this module only collects input and shows
flows' messages as notifications.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Label, TextArea

import flows
import launcher
from db import Store
from task import Task

TODOS_HINT = (
    "[b]enter[/] open  [b]e[/] settings  [b]space[/] done  [b]a[/] new todo  "
    "[b]s[/] new subtask  [b]←/→[/] fold  [b]tab[/] trash  [b]esc[/] close"
)
TRASH_HINT = "[b]r[/] restore  [b]x x[/] delete forever  [b]tab[/] todos  [b]esc[/] close"
FORM_HINT = "[b]tab[/] next field  ·  [b]ctrl+s[/] save  ·  [b]esc[/] cancel"
EXPANDED_MARK = "▾"
COLLAPSED_MARK = "▸"
LIVE_DOT = "●"
IDLE_DOT = "○"
RETENTION_DAYS = 30

# Accent colors for the cards' left bars, cycled per todo.
ACCENTS = ("#61afef", "#c678dd", "#98c379", "#e5c07b", "#56b6c2", "#e06c75")

STATUS_WORDS = {"working": "working", "blocked": "needs you", "idle": "ready", "done": "ready"}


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


def agent_statuses() -> dict[str, str]:
    """herdr agent name -> status, or {} when herdr can't be asked."""
    try:
        return {
            a["name"]: a.get("agent_status", "") for a in launcher.list_agents() if a.get("name")
        }
    except (launcher.HerdrError, OSError):
        return {}


def status_text(status: str | None) -> str:
    """Words for a task's Claude state: "" when it isn't running."""
    if not status:
        return ""
    return f"{LIVE_DOT} {STATUS_WORDS.get(status, status)}"


def main_meta(task: Task, status: str | None) -> str:
    parts = []
    if task.subtasks:
        parts.append(f"{len(task.subtasks)} open")
    words = status_text(status)
    if words:
        parts.append(words)
    return "  ·  ".join(parts)


def ago(iso: str | None, now: datetime | None = None) -> str:
    """'today', '1 day ago', '3 days ago'."""
    if not iso:
        return ""
    then = datetime.fromisoformat(iso)
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    days = ((now or datetime.now(UTC)) - then).days
    if days <= 0:
        return "today"
    return "1 day ago" if days == 1 else f"{days} days ago"


def days_left(iso: str | None, now: datetime | None = None) -> int:
    if not iso:
        return RETENTION_DAYS
    then = datetime.fromisoformat(iso)
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return max(0, RETENTION_DAYS - ((now or datetime.now(UTC)) - then).days)


class TaskRow(Horizontal, can_focus=True):
    """A selectable line: a todo's header or one of its subtasks, or a trash
    entry. Clicking it opens (or, in the trash, selects) the task."""

    # On the row, so the scrolling container doesn't take the arrow keys.
    BINDINGS = [
        Binding("up", "app.move(-1)", show=False),
        Binding("down", "app.move(1)", show=False),
        Binding("k", "app.move(-1)", show=False),
        Binding("j", "app.move(1)", show=False),
    ]

    def __init__(
        self,
        task: Task,
        title: str,
        meta: str = "",
        *,
        classes: str = "",
        meta_class: str = "",
        title_class: str = "",
    ) -> None:
        super().__init__(classes=f"row {classes}".strip())
        self.task_id = task.id
        self._title = title
        self._meta = meta
        self._meta_class = meta_class
        self._title_class = title_class

    def compose(self) -> ComposeResult:
        yield Label(self._title, classes=f"title {self._title_class}".strip(), markup=False)
        yield Label(self._meta, classes=f"meta {self._meta_class}".strip(), markup=False)

    def on_click(self, event: events.Click) -> None:
        self.focus()
        app = self.app
        if isinstance(app, MenuApp) and app.view == "todos":
            app.action_open()


class MenuApp(App[None]):
    """All open todos as cards, plus the Trash view."""

    CSS = """
    Screen { padding: 0 1; background: $background; }
    #tabs { height: 1; margin-bottom: 1; }
    #tabs Label { padding: 0 2; color: $text-muted; }
    #tabs Label.active { background: $accent; color: $text; text-style: bold; }
    #body { height: 1fr; scrollbar-size-vertical: 1; }
    .card { height: auto; margin: 0 0 1 0; padding: 0 1;
            background: $boost; border-left: thick $accent; }
    .row { height: 1; padding: 0 1; }
    .row .title { width: 1fr; }
    .row .meta { width: auto; color: $text-muted; padding-left: 2; }
    .row:focus { background: $accent 35%; }
    .row:focus .title { text-style: bold; }
    .main-row .title { text-style: bold; color: $text; }
    .sub-row { padding-left: 3; }
    .context { height: auto; max-height: 2; padding: 0 1; color: $text-muted;
               text-style: italic; }
    .meta.working { color: #e5c07b; }
    .meta.blocked { color: #e06c75; text-style: bold; }
    .meta.live { color: #61afef; }
    .sub-row .title.idle { color: $text-muted; }
    .empty { color: $text-muted; padding: 1 2; }
    #hint { color: $text-muted; height: auto; padding-top: 1; }
    """

    BINDINGS = [
        Binding("enter", "open", "Open"),
        Binding("c", "open", "Open"),
        Binding("e", "edit", "Settings"),
        Binding("space", "toggle", "Done"),
        Binding("a", "add_main", "New todo"),
        Binding("s", "add_sub", "New subtask"),
        Binding("d", "toggle", "Done"),
        Binding("left", "fold(True)", "Collapse"),
        Binding("right", "fold(False)", "Expand"),
        Binding("z", "fold_toggle", "Fold"),
        Binding("tab", "switch_view", "Trash", priority=True),
        Binding("t", "switch_view", "Trash"),
        Binding("r", "restore", "Restore"),
        Binding("x", "delete_forever", "Delete forever"),
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close"),
    ]

    def __init__(self, store: Store, main_id: str | None = None, *, start: str = "menu") -> None:
        super().__init__()
        self.store = store
        self.main_id = main_id
        self.start = start
        self.view = "todos"
        self.rows: list[Task] = []
        self.opened: str | None = None  # task id whose session was requested
        self._armed_delete: str | None = None

    # ------------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        with Horizontal(id="tabs"):
            yield Label("Todos", id="tab-todos", classes="active")
            yield Label("Trash", id="tab-trash")
        body = VerticalScroll(id="body")
        body.can_focus = False  # the rows take focus, not the scroll area
        yield body
        yield Label(TODOS_HINT, id="hint")

    def on_mount(self) -> None:
        self.refresh_rows(select_id=self.main_id)
        if self.start == "add":
            self.action_add_main(exit_after=True)

    def refresh_rows(self, select_id: str | None = None, *, keep_position: bool = True) -> None:
        """Rebuild the cards. The cursor goes to `select_id`, else stays on the
        selected task, else at the same position (or the top, without
        keep_position, as when switching views)."""
        old_index = 0
        if keep_position:
            if select_id is None:
                current = self.selected()
                select_id = current.id if current else None
            old_index = self._index()
        body = self.query_one("#body", VerticalScroll)
        body.remove_children()
        cards = self._todo_cards() if self.view == "todos" else self._trash_cards()
        if not cards:
            text = (
                "No todos. Press a to add one."
                if self.view == "todos"
                else "The trash is empty. Done tasks stay here for 30 days."
            )
            body.mount(Label(text, classes="empty"))
        else:
            body.mount_all(cards)
        self._update_chrome()
        self.call_after_refresh(self._restore_focus, select_id, old_index)

    def _todo_cards(self) -> list[Vertical]:
        statuses = agent_statuses()
        cards: list[Vertical] = []
        self.rows = []
        for i, main in enumerate(self.store.list_tasks()):
            status = statuses.get(flows.agent_name(main))
            mark = (COLLAPSED_MARK if main.collapsed else EXPANDED_MARK) if main.subtasks else " "
            header = TaskRow(
                main, f"{mark} {main.title}", main_meta(main, status),
                classes="main-row", meta_class=_status_class(status),
            )  # fmt: skip
            children: list[Any] = [header]
            self.rows.append(main)
            context = main.initial_context.strip().splitlines()
            if context:
                children.append(Label(context[0], classes="context", markup=False))
            if not main.collapsed:
                for sub in main.subtasks:
                    sub_status = statuses.get(flows.agent_name(sub))
                    dot = LIVE_DOT if sub_status else IDLE_DOT
                    children.append(
                        TaskRow(
                            sub,
                            f"{dot} {sub.title}",
                            STATUS_WORDS.get(sub_status or "", ""),
                            classes="sub-row",
                            meta_class=_status_class(sub_status),
                            title_class="" if sub_status else "idle",
                        )  # fmt: skip
                    )
                    self.rows.append(sub)
            card = Vertical(*children, classes="card")
            card.styles.border_left = ("thick", ACCENTS[i % len(ACCENTS)])
            cards.append(card)
        return cards

    def _trash_cards(self) -> list[Vertical]:
        cards: list[Vertical] = []
        self.rows = []
        for task, parent in self.store.list_done():
            if task.is_main:
                kind = "todo"
                if task.subtasks:
                    n = len(task.subtasks)
                    kind += f" + {n} subtask" + ("s" if n != 1 else "")
            else:
                kind = f"subtask of {parent.title}" if parent else "subtask"
            left = days_left(task.done_at)
            meta = f"done {ago(task.done_at)}  ·  {left}d left"
            header = TaskRow(task, task.title, meta, classes="main-row trash-row")
            card = Vertical(header, Label(kind, classes="context", markup=False), classes="card")
            card.styles.border_left = ("thick", "#5c6370")
            cards.append(card)
            self.rows.append(task)
        return cards

    def _update_chrome(self) -> None:
        self.query_one("#tab-todos").set_class(self.view == "todos", "active")
        self.query_one("#tab-trash").set_class(self.view == "trash", "active")
        self.query_one("#hint", Label).update(TODOS_HINT if self.view == "todos" else TRASH_HINT)

    def _row_widgets(self) -> list[TaskRow]:
        return list(self.query(TaskRow))

    def _index(self) -> int:
        rows = self._row_widgets()
        focused = self.focused
        return rows.index(focused) if focused in rows else 0

    def _restore_focus(self, select_id: str | None, old_index: int) -> None:
        rows = self._row_widgets()
        if not rows:
            return
        target = next((r for r in rows if r.task_id == select_id), None)
        if target is None:
            target = rows[min(old_index, len(rows) - 1)]
        target.focus()

    def selected(self) -> Task | None:
        focused = self.focused
        if isinstance(focused, TaskRow):
            return self.store.get(focused.task_id)
        return None

    def selected_main(self) -> Task | None:
        task = self.selected()
        if task is None or task.is_main:
            return task
        return self.store.get(task.parent_id or "")

    def action_move(self, delta: int) -> None:
        rows = self._row_widgets()
        if not rows:
            return
        index = self._index() if self.focused in rows else -1
        target = rows[max(0, min(len(rows) - 1, index + delta))]
        target.focus()
        target.scroll_visible()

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

    # ------------------------------------------------------------------ todo actions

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
                self._show("todos", getattr(task, "id", None))
            if exit_after:
                self.exit()

        self.push_screen(TaskForm("New todo"), saved)

    def action_add_sub(self) -> None:
        if self.view != "todos":
            return
        main = self.selected_main()
        if main is None:
            self.notify("Pick a todo first.", severity="warning")
            return

        def saved(result: TaskFormResult | None) -> None:
            if result is None:
                return
            if main.collapsed:
                self.run_flow(flows.set_collapsed, self.store, main.id, False)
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
        if task is None or self.view != "todos":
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
        """Mark the selected task done: it moves to the trash."""
        task = self.selected()
        if task is None or self.view != "todos":
            return
        result = self.run_flow(flows.complete, self.store, task.id)
        closed = isinstance(result, flows.CompleteResult) and result.closed
        if isinstance(result, flows.CompleteResult):
            self.notify(result.message, severity="information" if closed else "warning")
        # Done: the cursor stays at the same position, on the next task.
        self.refresh_rows(select_id=None if closed else task.id)

    def action_fold(self, collapsed: bool) -> None:
        """Collapse or expand the selected todo (on a subtask: its parent). The
        cursor lands on the todo, since its subtasks may disappear."""
        if self.view != "todos":
            return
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
        """Close the menu and switch to the task's tab, starting its Claude."""
        task = self.selected()
        if task is None or self.view != "todos":
            return
        try:
            launcher.open_detached(task.id)
        except (ValueError, OSError) as e:
            self.notify(str(e), severity="error")
            return
        self.opened = task.id
        self.exit()

    # ------------------------------------------------------------------ trash actions

    def _show(self, view: str, select_id: str | None = None) -> None:
        self.view = view
        self._armed_delete = None
        self.refresh_rows(select_id=select_id, keep_position=False)

    def action_switch_view(self) -> None:
        # `tab` has to be a priority binding (herdr's screen would otherwise
        # use it to move focus), so in the form it moves between fields.
        if isinstance(self.screen, TaskForm):
            self.screen.action_focus_field(1)
            return
        if isinstance(self.screen, ModalScreen):
            return
        self._show("trash" if self.view == "todos" else "todos")

    def action_restore(self) -> None:
        task = self.selected()
        if task is None or self.view != "trash":
            return
        if self.run_flow(flows.restore, self.store, task.id):
            self.notify(f"Restored: {task.title}")
        self.refresh_rows()

    def action_delete_forever(self) -> None:
        task = self.selected()
        if task is None or self.view != "trash":
            return
        if self._armed_delete != task.id:
            self._armed_delete = task.id
            self.notify(f"Press x again to delete '{task.title}' forever.", severity="warning")
            return
        self._armed_delete = None
        if self.run_flow(flows.delete_forever, self.store, task.id) is not None:
            self.notify(f"Deleted forever: {task.title}")
        self.refresh_rows()

    def action_close(self) -> None:
        self.exit()


def _status_class(status: str | None) -> str:
    if status == "working":
        return "working"
    if status == "blocked":
        return "blocked"
    return "live" if status else ""
