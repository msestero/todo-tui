"""What the todo list does: add, edit, open, complete and delete tasks.

No UI here. The popups (popup.py) and the CLI (todo.py) call these functions,
and every change ends by syncing the store into herdr (sync.sync_all), so
herdr's sidebar always shows the current list.

A main task owns a herdr workspace labelled with its title; each task's agent
session runs in a tab of that workspace as the herdr agent `todo-<task id>`.
Finished sessions go to the trash bin (sessions.py) for 30 days; giving a new
or edited task a trashed session id brings that session back.

The sibling modules sessions, context, sync and import_json are imported inside
functions, so tests can swap them for fakes through sys.modules.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import launcher
from db import Store
from task import Task

SUPPORTED_AGENTS = ("claude",)


class SyncFailed(Exception):
    """The change was saved, but herdr could not be updated to show it."""


@dataclass(frozen=True)
class CompleteResult:
    message: str
    closed: bool


# ---------------------------------------------------------------- helpers


def agent_name(task: Task) -> str:
    return f"todo-{task.id}"


def target_for(main: Task, task: Task) -> launcher.Target:
    return launcher.Target(main.title, task.title, agent_name(task))


def _require(store: Store, task_id: str) -> Task:
    task = store.get(task_id)
    if task is None:
        raise KeyError(f"no task {task_id}")
    return task


def main_of(store: Store, task: Task) -> Task:
    if task.is_main:
        return store.get(task.id) or task
    return _require(store, task.parent_id or "")


def current_main(store: Store, workspace_label: str | None) -> Task | None:
    """The main task a herdr workspace belongs to (workspaces are labelled
    with their main task's title), or None."""
    if not workspace_label:
        return None
    return store.find_by_title(workspace_label)


def sync_now(store: Store) -> None:
    """Push the whole list into herdr. Raises SyncFailed if herdr refuses."""
    import sync

    try:
        sync.sync_all(store)
    except launcher.HerdrError as e:
        raise SyncFailed(str(e)) from e


def _claim_session(
    store: Store, session_id: str | None, *, task_id: str | None = None
) -> str | None:
    """Validate a session id given for a task. A session already used by
    another live task is refused; a trashed one is brought back."""
    if session_id is None:
        return None
    session_id = session_id.strip()
    if not session_id:
        return None
    owner = store.find_by_session(session_id)
    if owner is not None and owner.id != task_id:
        if not owner.done:
            raise ValueError(f"Session {session_id} already belongs to '{owner.title}'")
        store.update_task(owner.id, session_id=None)  # the trashed task gives it up
    import sessions

    if sessions.in_trash(store, session_id):
        sessions.restore_session(store, session_id)
    return session_id


def _trash_session(store: Store, task: Task, main: Task) -> None:
    if not task.session_id:
        return
    import sessions

    if sessions.in_trash(store, task.session_id):
        return
    sessions.trash_session(
        store,
        task.session_id,
        task_title=task.title,
        parent_title=None if task.is_main else main.title,
        folders=main.folders,
        agent_kind=task.agent_kind,
    )


def _close(close, *args) -> str:
    """Run a launcher close call; herdr being unreachable counts as nothing open."""
    try:
        return close(*args)
    except launcher.HerdrError:
        return "absent"


# ---------------------------------------------------------------- add / edit


def add_main(
    store: Store,
    title: str,
    *,
    initial_context: str = "",
    folders: list[str] | tuple[str, ...] = (),
    session_id: str | None = None,
) -> Task:
    session_id = _claim_session(store, session_id)
    task = store.add_task(
        title,
        initial_context=initial_context,
        folders=list(folders),
        session_id=session_id,
    )
    sync_now(store)
    return task


def add_sub(
    store: Store,
    main_id: str,
    title: str,
    *,
    initial_context: str = "",
    session_id: str | None = None,
) -> Task:
    main = _require(store, main_id)
    if not main.is_main:
        raise ValueError("subtasks can only be added to a main task")
    session_id = _claim_session(store, session_id)
    task = store.add_task(
        title,
        parent_id=main.id,
        initial_context=initial_context,
        session_id=session_id,
    )
    sync_now(store)
    return task


def edit(store: Store, task_id: str, **fields) -> Task:
    """Update a task. Renaming a main task renames its herdr workspace too."""
    task = _require(store, task_id)
    if "session_id" in fields:
        fields["session_id"] = _claim_session(store, fields["session_id"], task_id=task.id)
    updated = store.update_task(task_id, **fields)
    if task.is_main and updated.title != task.title:
        import sync

        try:
            sync.rename_task_workspace(task.title, updated.title)
        except launcher.HerdrError as e:
            raise SyncFailed(str(e)) from e
    sync_now(store)
    return updated


def set_collapsed(store: Store, task_id: str, collapsed: bool) -> Task:
    """Collapse (hide subtasks) or expand a main task, in the picker and in
    herdr's sidebar. A subtask id collapses its parent."""
    task = _require(store, task_id)
    main = main_of(store, task)
    if main.collapsed == collapsed:
        return main
    updated = store.update_task(main.id, collapsed=collapsed)
    sync_now(store)
    return updated


# ---------------------------------------------------------------- sessions in herdr
#
# A main task is a herdr workspace; the main task's session runs in the tab
# labelled with its title, and every open subtask gets a tab labelled with its
# own title. Tabs are created when the workspace is visited, and a task's
# Claude starts when its tab is focused (herdr's tab.focused hook runs
# `todo focus`), so clicking a todo in the sidebar, or a subtask's tab, brings
# its session up.


def _folders(main: Task) -> list[str]:
    """The main task's folder first (it must exist), then extra folders that do."""
    import sync

    folders = [str(sync.task_folder(main))]
    for extra in main.folders[1:]:
        path = Path(extra).expanduser()
        if path.is_dir() and str(path) not in folders:
            folders.append(str(path))
    return folders


def _session_args(store: Store, main: Task, task: Task) -> list[str]:
    """AGENTS.md, the context file and the session id (minted on first open,
    restored from the trash if needed); returns the claude arguments."""
    import context
    import sessions

    context.ensure_agents_md(main)
    context_file = launcher.write_context(
        task.id, context.build_context(main, None if task.is_main else task)
    )
    if task.session_id:
        if sessions.in_trash(store, task.session_id):
            sessions.restore_session(store, task.session_id)
        if sessions.transcript_exists(task.session_id):
            return launcher.claude_args(task.session_id, True, context_file)
        # The conversation is gone (e.g. deleted by Claude Code's cleanup of
        # old sessions, or never saved): `--resume` would fail, so start a
        # new session for the task instead.
    session_id = str(uuid.uuid4())
    store.update_task(task.id, session_id=session_id)
    return launcher.claude_args(session_id, False, context_file)


def _sync_main(store: Store, main: Task) -> tuple[Task, str]:
    """Make sure the main task has its folder and workspace. Returns the
    refreshed main task and the workspace id."""
    import sync

    workspace_id = sync.sync_task(store, main)
    return _require(store, main.id), workspace_id


def layout(store: Store, main: Task, workspace_id: str) -> dict[str, str]:
    """Give the main task and each open subtask a tab in the workspace, found
    by label (the task's title). Missing tabs are created unfocused; a
    workspace without a tab for the main task has its first unclaimed tab
    renamed to it. Returns task id -> tab id."""
    tabs = launcher.list_tabs(workspace_id)
    by_label: dict[str, str] = {}
    for tab in tabs:
        by_label.setdefault(str(tab.get("label", "")), tab["tab_id"])
    folders = _folders(main)
    result: dict[str, str] = {}

    if main.title in by_label:
        result[main.id] = by_label[main.title]
    else:
        sub_titles = {s.title for s in main.subtasks}
        spare = next((t for t in tabs if t.get("label") not in sub_titles), None)
        if spare is not None:
            launcher.rename_tab(spare["tab_id"], main.title)
            result[main.id] = spare["tab_id"]
            by_label[main.title] = spare["tab_id"]
        else:
            result[main.id], _ = launcher.create_task_tab(workspace_id, main.title, folders)

    for sub in main.subtasks:
        if sub.title in by_label and by_label[sub.title] != result[main.id]:
            result[sub.id] = by_label[sub.title]
        else:
            result[sub.id], _ = launcher.create_task_tab(workspace_id, sub.title, folders)
            by_label[sub.title] = result[sub.id]
    return result


@contextmanager
def _start_lock(task_id: str):
    """Only one process starts a task's Claude at a time (the picker and the
    focus hook can both try). Yields False when another process holds it."""
    import fcntl

    lock_dir = Path(launcher.cache_dir()) / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / f"{task_id}.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def start_in_tab(store: Store, task: Task, main: Task, workspace_id: str, tab_id: str) -> str:
    """Start the task's Claude in its tab unless it is already running.
    Returns "switched" (already running, or being started), "ready" or "waiting"."""
    if task.agent_kind not in SUPPORTED_AGENTS:
        raise ValueError(f"agent '{task.agent_kind}' is not supported yet")
    with _start_lock(task.id) as acquired:
        if not acquired or launcher.find_agent(agent_name(task)) is not None:
            return "switched"
        pane = launcher.root_pane(workspace_id, tab_id)
        if pane is None:
            raise launcher.HerdrError(f"tab {tab_id} has no pane")
        task = _require(store, task.id)
        return launcher.start_agent(agent_name(task), pane, _session_args(store, main, task))


def open_session(store: Store, task_id: str) -> str:
    """Show the task's session: switch to its tab (building the workspace's
    tabs if needed) and start its Claude there if it isn't running.
    Returns "switched", "ready" or "waiting"."""
    task = _require(store, task_id)
    if task.done:
        raise ValueError(f"'{task.title}' is in the trash; restore it first")
    if task.agent_kind not in SUPPORTED_AGENTS:
        raise ValueError(f"agent '{task.agent_kind}' is not supported yet")
    launcher.ensure_server()
    main, workspace_id = _sync_main(store, main_of(store, task))
    live = launcher.find_agent(agent_name(task))
    if live is not None:
        launcher.focus(live.workspace_id, live.tab_id)
        return "switched"
    tab_id = layout(store, main, workspace_id)[task.id]
    launcher.focus(workspace_id, tab_id)
    return start_in_tab(store, task, main, workspace_id, tab_id)


def on_tab_focused(store: Store, workspace_id: str, tab_id: str) -> str | None:
    """herdr focused a tab (a click in the sidebar or the tab bar). If the
    workspace is a todo, make sure its tabs exist and start the focused
    tab's Claude. Returns the outcome, or None when there is nothing to do."""
    try:
        label = launcher._herdr("workspace", "get", workspace_id)["workspace"]["label"]
    except (launcher.HerdrError, KeyError):
        return None
    main = store.find_by_title(label)
    if main is None:
        return None
    main, workspace_id = _sync_main(store, main)
    tabs = layout(store, main, workspace_id)
    task_id = next((tid for tid, tab in tabs.items() if tab == tab_id), None)
    if task_id is None:
        return None
    task = _require(store, task_id)
    if task.agent_kind not in SUPPORTED_AGENTS:
        return None
    return start_in_tab(store, task, main, workspace_id, tab_id)


# ---------------------------------------------------------------- done / trash / restore


def _busy(task: Task) -> CompleteResult:
    return CompleteResult(
        f"Claude is still busy in '{task.title}'. Let it finish or stop it first.", False
    )


def complete(store: Store, task_id: str) -> CompleteResult:
    """Check a task off: it leaves the list for the trash (restorable for 30
    days) and its session goes to the session trash. A subtask's tab closes;
    a main task's workspace closes and its open subtasks go with it. Nothing
    happens while the task's Claude is working or waiting on a question."""
    task = _require(store, task_id)
    if task.done:
        return CompleteResult(f"'{task.title}' is already in the trash.", False)
    main = main_of(store, task)
    if task.is_main:
        if _close(launcher.close_workspace, main.title) == "busy":
            return _busy(main)
        # Microseconds, so only the subtasks finished here share the main
        # task's stamp (restore brings exactly those back).
        stamp = datetime.now(UTC).isoformat(timespec="microseconds")
        for t in (main, *main.subtasks):
            store.update_task(t.id, done_at=stamp)
            _trash_session(store, t, main)
        sync_now(store)
        return CompleteResult(f"Done: {main.title}. It's in the trash for 30 days.", True)

    if _close(launcher.close_row, target_for(main, task)) == "busy":
        return _busy(task)
    store.set_done(task.id, True)
    _trash_session(store, task, main)
    sync_now(store)
    return CompleteResult(f"Done: {task.title}. It's in the trash for 30 days.", True)


# Deleting from the list is the same as finishing: the task goes to the trash.
delete = complete


def restore(store: Store, task_id: str) -> Task:
    """Bring a task back from the trash. A main task comes back with the
    subtasks that were finished along with it; a subtask whose main task is
    in the trash brings that main task back too. Sessions come out of the
    session trash when they are next opened."""
    task = _require(store, task_id)
    if not task.done:
        return task
    if task.is_main:
        full = store.get(task.id, include_done_subtasks=True)
        assert full is not None
        for sub in full.subtasks:
            if sub.done_at == task.done_at:
                store.update_task(sub.id, done_at=None)
        store.update_task(task.id, done_at=None)
    else:
        parent = _require(store, task.parent_id or "")
        if parent.done:
            store.update_task(parent.id, done_at=None)
        store.update_task(task.id, done_at=None)
    sync_now(store)
    return _require(store, task.id)


def delete_forever(store: Store, task_id: str) -> None:
    """Permanently delete a task in the trash (a main task with its
    subtasks) and its trashed sessions."""
    import sessions

    task = store.get(task_id, include_done_subtasks=True)
    if task is None:
        return
    if not task.done:
        raise ValueError(f"'{task.title}' is not in the trash")
    for t in (task, *task.subtasks):
        if t.session_id and (t is task or t.done):
            sessions.delete_session(store, t.session_id)
    store.delete_task(task.id)


# ---------------------------------------------------------------- startup


def startup(store: Store) -> list[str]:
    """herdr startup: import the old JSON list once, purge expired trash,
    then show everything in herdr. Returns messages for the plugin log."""
    import import_json
    import sessions

    messages: list[str] = []
    report = import_json.import_legacy(store)
    if report is not None:
        messages.append(f"imported legacy todos: {report}")
    purged = sessions.purge_expired(store)
    if purged:
        messages.append(f"purged {len(purged)} expired session(s) from the trash")
    expired = sessions.purge_expired_tasks(store)
    if expired:
        messages.append(f"deleted {len(expired)} task(s) that were in the trash for 30 days")
    try:
        sync_now(store)
    except SyncFailed as e:
        messages.append(f"herdr sync failed: {e}")
    return messages
