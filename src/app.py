from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import date
from functools import partial
from pathlib import Path

from rich.table import Table
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Footer, Header, Label, ListView, Static

import launcher
from claude_context import build_context
from forms import ItemFormResult, NewFolderForm, SubtaskForm, TodoForm
from row import Row
from store import Store
from subtask import Subtask
from todo_item import Todo
from todo_row import TodoRow
from view_model import ViewState, build_rows
from week_row_widget import WeekRowWidget
from week_view import WeekRow, WeekViewState, build_week_rows, week_of

TODO_LIST_ROOT = Path.home() / "TodoList"

# What to tell the user after launcher.open_row, by outcome: (message, severity).
OPEN_MESSAGES = {
    "switched": ("Switched to: {}", "information"),
    "ready": ("Claude on: {}", "information"),
    "waiting": ("Claude is waiting for an answer in: {}", "warning"),
}

# A finished row's herdr cleanup: (label for notifications, call that closes it).
ClosePlan = tuple[str, Callable[[], str]]


def herdr_target(parent: Todo, owner: Todo | Subtask) -> launcher.Target:
    """Where a row lives in herdr: its parent's workspace, its own tab and agent."""
    return launcher.Target(parent.text, owner.text, f"todo-{owner.id}")


def plan_close(
    parent: Todo, sub: Subtask | None, *, parent_just_done: bool, sub_just_done: bool
) -> ClosePlan | None:
    """What to close in herdr after a toggle, or None. A parent finishing closes
    its whole workspace (subtask tabs included); a subtask finishing closes its
    tab. Rows that never had a Claude session are skipped, so plain todos
    never touch herdr."""
    if parent_just_done:
        had_session = parent.claude_session_id or any(s.claude_session_id for s in parent.subtasks)
        if had_session:
            return parent.text, partial(launcher.close_workspace, parent.text)
        return None
    if sub_just_done and sub is not None and sub.claude_session_id:
        return sub.text, partial(launcher.close_row, herdr_target(parent, sub))
    return None


HELP_ENTRIES = [
    ("a", "Add a new todo (today only)"),
    ("s", "Add a subtask under the selected todo"),
    ("e", "Edit the selected todo or subtask"),
    ("c", "Open Claude session for the selected row (herdr)"),
    ("space", "Toggle done on the selected row"),
    ("enter", "Hide/show subtasks (list) or pick week/day (sidebar)"),
    ("h", "Hide/show done subtasks for the selected parent"),
    ("d", "Delete the selected todo or subtask"),
    ("w / ←", "Focus the week sidebar"),
    ("→", "Focus the task list"),
    ("tab", "Cycle focus between sidebar and list"),
    ("t", "Jump to today"),
    ("?", "Show this help"),
    ("q", "Quit"),
]


class HelpScreen(ModalScreen[None]):
    CSS = """
    HelpScreen { align: center middle; }
    #card {
        width: 56; height: auto; padding: 1 2;
        background: $panel; border: round $primary;
    }
    #card .title { color: $accent; text-style: bold; padding-bottom: 1; }
    #card .hint { color: $text-muted; padding-top: 1; }
    """

    BINDINGS = [("escape,question_mark,q", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        table = Table.grid(padding=(0, 2))
        table.add_column(no_wrap=True, style="bold")
        table.add_column(overflow="fold")
        for key, description in HELP_ENTRIES:
            table.add_row(key, description)
        with Vertical(id="card"):
            yield Static("Keys", classes="title")
            yield Static(table)
            yield Static("esc / ? / q to close", classes="hint")

    def action_dismiss(self) -> None:
        self.dismiss(None)


def _diff_apply(list_view, rows, *, key_of, make) -> None:
    """Reconcile `list_view`'s children to match `rows` with the minimum number
    of widget mounts/unmounts.

    Each existing child carries a `.key` and a `.update_for(row)` method. We
    walk `rows` and the current children in lockstep:
    - same key at the same position → update content in place (no remount).
    - desired row not present further down current → insert before this position.
    - current child not present further down desired → remove it.

    The result is that unaffected rows are never touched, which is what
    eliminates the per-row redraw flicker on a hide/collapse toggle.
    """
    desired_keys = [key_of(r) for r in rows]
    current = [c for c in list_view.children if hasattr(c, "key")]
    current_keys = [c.key for c in current]

    i = j = 0
    while i < len(current) and j < len(desired_keys):
        if current[i].key == desired_keys[j]:
            current[i].update_for(rows[j])
            i += 1
            j += 1
        elif desired_keys[j] not in current_keys[i:]:
            list_view.mount(make(rows[j]), before=current[i])
            j += 1
        else:
            current[i].remove()
            i += 1
    for stale in current[i:]:
        stale.remove()
    for row in rows[j:]:
        list_view.append(make(row))


class TodoApp(App):
    CSS = """
    Screen { layout: vertical; }
    #title { padding: 0 1; color: $accent; text-style: bold; }
    #stats { padding: 0 1; color: $text-muted; }
    #main { layout: horizontal; height: 1fr; }
    #sidebar { width: 22; border: round $primary; padding: 0 1; }
    #list { width: 1fr; border: round $primary; padding: 0 1; }
    """

    BINDINGS = [
        Binding("a", "add", "Add", show=False),
        Binding("s", "add_sub", "+Subtask", show=False),
        Binding("e", "edit", "Edit", show=False),
        Binding("space", "toggle", "Toggle", show=False),
        Binding("d", "delete", "Delete", show=False),
        Binding("c", "claude", "Claude", show=False),
        Binding("w", "focus_sidebar", "Weeks", show=False),
        Binding("left", "focus_sidebar", "← Weeks", show=False),
        Binding("right", "focus_list", "Tasks →", show=False),
        Binding("h", "toggle_hide_done", "Hide done subs", show=False),
        Binding("t", "today", "Today", show=False),
        Binding("q", "quit", "Quit", show=False),
        Binding("question_mark", "help", "? Help"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.store = Store.load()
        self.store.rollover()
        self.store.save()
        self.current_date = date.today().isoformat()
        self._rows: list[Row] = []
        self._week_rows: list[WeekRow] = []
        self._view_state = ViewState()
        self._week_state = WeekViewState(expanded_week=week_of(date.today()).key)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Label("", id="title")
        yield Label("", id="stats")
        with Horizontal(id="main"):
            yield ListView(id="sidebar")
            yield ListView(id="list")
        yield Footer()

    def on_mount(self) -> None:
        self.refresh_list()
        self.query_one("#list", ListView).focus()

    # ------------------------------------------------------------------ helpers

    def _viewing_today(self) -> bool:
        return self.current_date == date.today().isoformat()

    def _selected_row(self) -> Row | None:
        list_view = self.query_one("#list", ListView)
        if list_view.index is None or not self._rows:
            return None
        return self._rows[list_view.index]

    def _save_and_refresh(self) -> None:
        self.store.save()
        self.refresh_list()

    # ------------------------------------------------------------------ view

    def refresh_list(self, *, sidebar: bool = True) -> None:
        """Rebuild the todo list. Pass `sidebar=False` when the caller knows
        the sidebar's contents can't have changed (e.g. a collapse toggle) —
        skipping the sidebar rebuild avoids visible flicker."""
        parents = self.store.by_date(self.current_date)
        self._rows = build_rows(parents, self._view_state)
        with self.batch_update():
            self._render_rows()
            if sidebar:
                self._render_sidebar()
            self._render_title()
            self._render_stats(parents)

    def _render_rows(self) -> None:
        list_view = self.query_one("#list", ListView)
        previous_index = list_view.index or 0
        _diff_apply(
            list_view,
            self._rows,
            key_of=lambda r: f"{r.parent.id}:{r.sub.id if r.sub else ''}",
            make=TodoRow,
        )
        if self._rows:
            list_view.index = min(previous_index, len(self._rows) - 1)

    def _render_sidebar(self) -> None:
        self._week_rows = build_week_rows(self.store.dates(), self._week_state)
        sidebar = self.query_one("#sidebar", ListView)
        _diff_apply(
            sidebar,
            self._week_rows,
            key_of=lambda wr: f"{wr.week.key}:{wr.day.isoformat() if wr.day else ''}",
            make=WeekRowWidget,
        )
        # Keep the highlight on the row matching the currently-viewed day if it's
        # visible (i.e. the week is open); otherwise highlight that day's week header.
        target = self._sidebar_index_for_current_date()
        if target is not None:
            sidebar.index = target

    def _sidebar_index_for_current_date(self) -> int | None:
        viewed = date.fromisoformat(self.current_date)
        viewed_week_key = week_of(viewed).key
        header_index: int | None = None
        for i, wr in enumerate(self._week_rows):
            if wr.day == viewed:
                return i
            if wr.day is None and wr.week.key == viewed_week_key:
                header_index = i
        return header_index

    def _render_title(self) -> None:
        viewed = date.fromisoformat(self.current_date)
        suffix = "  [dim](today)[/]" if self._viewing_today() else ""
        self.query_one("#title", Label).update(f"{viewed.strftime('%A, %B %d, %Y')}{suffix}")

    def _render_stats(self, parents: list[Todo]) -> None:
        done = sum(1 for todo in parents if todo.done)
        self.query_one("#stats", Label).update(f"{done}/{len(parents)} done")

    # ------------------------------------------------------------------ actions: add / edit

    def action_add(self) -> None:
        if not self._viewing_today():
            self.notify("Switch to today (t) to add.", severity="warning")
            return

        def on_save(result: ItemFormResult | None) -> None:
            if result is None:
                return
            self.store.todos.append(Todo.new(**asdict(result)))
            self._save_and_refresh()

        self.push_screen(TodoForm(), on_save)

    def action_add_sub(self) -> None:
        if not self._viewing_today():
            self.notify("Switch to today (t) to add.", severity="warning")
            return
        row = self._selected_row()
        if row is None:
            self.notify("Select a parent todo first.", severity="warning")
            return
        parent = row.parent

        def on_save(result: ItemFormResult | None) -> None:
            if result is None:
                return
            parent.subtasks.append(Subtask.new(**asdict(result)))
            self._save_and_refresh()

        self.push_screen(SubtaskForm(initial=ItemFormResult()), on_save)

    def action_edit(self) -> None:
        row = self._selected_row()
        if row is None:
            self.notify("Select a todo first.", severity="warning")
            return
        target = row.sub or row.parent
        form_cls = SubtaskForm if row.sub else TodoForm
        initial = ItemFormResult(
            text=target.text,
            folders=list(target.folders),
            claude_session_id=target.claude_session_id,
        )

        def on_save(result: ItemFormResult | None) -> None:
            if result is None:
                return
            self._apply_form_result(target, result)
            self._save_and_refresh()

        self.push_screen(form_cls(initial=initial), on_save)

    @staticmethod
    def _apply_form_result(target: Todo | Subtask, result: ItemFormResult) -> None:
        target.text = result.text
        target.folders = result.folders
        target.claude_session_id = result.claude_session_id

    # ------------------------------------------------------------------ actions: toggle / delete

    def action_toggle(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        parent_was_done = row.parent.done
        sub_was_done = row.sub is not None and row.sub.done
        if row.sub is None:
            self._toggle_parent(row.parent)
        else:
            self._toggle_subtask(row.parent, row.sub)
        self._save_and_refresh()
        self._close_finished(
            plan_close(
                row.parent,
                row.sub,
                parent_just_done=row.parent.done and not parent_was_done,
                sub_just_done=row.sub is not None and row.sub.done and not sub_was_done,
            )
        )

    def _toggle_parent(self, todo: Todo) -> None:
        today = date.today().isoformat()
        if todo.done:
            was_remote = not self._viewing_today()
            todo.uncomplete(today)
            if was_remote:
                self.notify(f"Revived to today: {todo.text}")
                self.current_date = today
            return
        todo.complete(today)

    def _toggle_subtask(self, parent: Todo, subtask: Subtask) -> None:
        subtask.done = not subtask.done
        all_done = parent.subtasks and all(s.done for s in parent.subtasks)
        today = date.today().isoformat()
        if all_done and not parent.done:
            parent.complete(today)
        elif not all_done and parent.done:
            parent.uncomplete(today)

    def action_delete(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        if row.sub is None:
            self.store.todos = [t for t in self.store.todos if t.id != row.parent.id]
        else:
            row.parent.subtasks = [s for s in row.parent.subtasks if s.id != row.sub.id]
        self._save_and_refresh()

    # ------------------------------------------------------------------ actions: navigation / help

    def action_today(self) -> None:
        self.current_date = date.today().isoformat()
        self._week_state.expanded_week = week_of(date.today()).key
        self.refresh_list()

    def action_focus_sidebar(self) -> None:
        self.query_one("#sidebar", ListView).focus()

    def action_focus_list(self) -> None:
        self.query_one("#list", ListView).focus()

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    @on(ListView.Selected)
    def _on_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id == "sidebar":
            self._on_sidebar_select()
        else:
            self.action_toggle_hide_subtasks()

    def _on_sidebar_select(self) -> None:
        sidebar = self.query_one("#sidebar", ListView)
        if sidebar.index is None or not self._week_rows:
            return
        wr = self._week_rows[sidebar.index]
        if wr.day is None:
            # Toggle this week. Opening a different one auto-closes the previous.
            self._week_state.expanded_week = (
                None if self._week_state.expanded_week == wr.week.key else wr.week.key
            )
            self.refresh_list()
            return
        # Day selected — jump to it and focus the todo list.
        self.current_date = wr.day.isoformat()
        self.refresh_list()
        self.query_one("#list", ListView).focus()

    def action_toggle_hide_subtasks(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        collapsed = self._view_state.collapsed
        parent_id = row.parent.id
        if parent_id in collapsed:
            collapsed.discard(parent_id)
        else:
            collapsed.add(parent_id)
        self.refresh_list(sidebar=False)

    def action_toggle_hide_done(self) -> None:
        """Toggle hiding *done* subtasks for the parent owning the selected row.
        Independent from the full collapse — pending subtasks stay visible."""
        row = self._selected_row()
        if row is None:
            return
        hide = self._view_state.hide_done
        parent_id = row.parent.id
        if parent_id in hide:
            hide.discard(parent_id)
        else:
            hide.add(parent_id)
        self.refresh_list(sidebar=False)

    # ------------------------------------------------------------------ actions: claude

    def action_claude(self) -> None:
        row = self._selected_row()
        if row is None:
            self.notify("Select a row first.", severity="warning")
            return

        parent = row.parent
        subtask = row.sub
        # Subtasks inherit folders from the parent; the session is always their own.
        folders_owner = subtask if (subtask and subtask.folders) else parent
        existing_folders = list(folders_owner.folders)
        session_id = subtask.claude_session_id if subtask else parent.claude_session_id

        if existing_folders:
            self._launch_claude(existing_folders, session_id, parent, subtask)
            return

        # No folder anywhere up the chain — prompt to create one under ~/TodoList/.
        def on_name(name: str | None) -> None:
            if not name:
                return
            try:
                new_path = self._create_todo_folder(name)
            except OSError as e:
                self.notify(f"Could not create folder: {e}", severity="error")
                return
            # Always attach the newly-created folder to the parent (subtasks inherit).
            parent.folders.append(str(new_path))
            self._save_and_refresh()
            self._launch_claude(parent.folders, session_id, parent, subtask)

        self.push_screen(NewFolderForm(), on_name)

    @staticmethod
    def _create_todo_folder(name: str) -> Path:
        TODO_LIST_ROOT.mkdir(parents=True, exist_ok=True)
        path = TODO_LIST_ROOT / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _launch_claude(
        self,
        folders: list[str],
        session_id: str | None,
        parent: Todo,
        subtask: Subtask | None,
    ) -> None:
        resolved: list[str] = []
        for folder in folders:
            path = Path(folder).expanduser()
            if not path.is_dir():
                self.notify(f"Folder does not exist: {path}", severity="error")
                return
            resolved.append(str(path))

        owner = subtask or parent

        # First launch mints a session id and binds it to claude via
        # --session-id, so the id is known up front. Later launches resume it.
        resume = session_id is not None
        if session_id is None:
            session_id = str(uuid.uuid4())
            owner.claude_session_id = session_id
            self._save_and_refresh()

        try:
            context_file = launcher.write_context(owner.id, build_context(parent))
        except OSError as e:
            self.notify(f"Could not write Claude context: {e}", severity="error")
            return
        args = launcher.claude_args(session_id, resume, context_file)
        self.notify(f"Opening in herdr: {owner.text}")
        # herdr calls can take seconds while Claude starts: keep the UI responsive.
        self.run_worker(
            partial(self._open_in_herdr, herdr_target(parent, owner), resolved, args),
            thread=True,
            group="herdr",
        )

    def _open_in_herdr(self, target: launcher.Target, folders: list[str], args: list[str]) -> None:
        """Runs in a worker thread. Focus or build the row's herdr tab."""
        try:
            outcome = launcher.open_row(target, folders, args)
        except (launcher.HerdrError, OSError) as e:
            self.call_from_thread(self.notify, f"Launch failed: {e}", severity="error")
            return
        message, severity = OPEN_MESSAGES[outcome]
        self.call_from_thread(self.notify, message.format(target.tab_label), severity=severity)

    def _close_finished(self, plan: ClosePlan | None) -> None:
        if plan is not None:
            self.run_worker(partial(self._run_close, plan), thread=True, group="herdr")

    def _run_close(self, plan: ClosePlan) -> None:
        """Runs in a worker thread. Close a finished row's tab or workspace."""
        label, close = plan
        try:
            outcome = close()
        except launcher.HerdrError:
            return  # herdr not running or nothing to close: checking off still worked.
        if outcome == "closed":
            self.call_from_thread(self.notify, f"Closed in herdr: {label}")
        elif outcome == "busy":
            self.call_from_thread(
                self.notify, f"Left open, Claude is still busy: {label}", severity="warning"
            )
