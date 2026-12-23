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
from dataclasses import dataclass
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
        raise ValueError(f"Session {session_id} already belongs to '{owner.title}'")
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


# ---------------------------------------------------------------- open


@dataclass(frozen=True)
class SessionLaunch:
    """How to run a task's agent: the folder to start in and the command line."""

    cwd: str
    argv: list[str]


def _prepare(store: Store, task_id: str) -> tuple[Task, Task, list[str], list[str]]:
    """Get everything ready to start or resume a task's agent session: the
    main task's folder and workspace, AGENTS.md, the context file, and the
    session id (minted on first open, restored from the trash if needed).
    Returns (main, task, folders, claude args)."""
    import context
    import sessions
    import sync

    task = _require(store, task_id)
    if task.agent_kind not in SUPPORTED_AGENTS:
        raise ValueError(f"agent '{task.agent_kind}' is not supported yet")
    main = main_of(store, task)
    sub = None if task.is_main else task

    sync.sync_task(store, main)
    main = _require(store, main.id)  # sync may have given it a folder
    folder = Path(sync.task_folder(main))
    context.ensure_agents_md(main)
    context_file = launcher.write_context(task.id, context.build_context(main, sub))

    if task.session_id:
        resume = True
        if sessions.in_trash(store, task.session_id):
            sessions.restore_session(store, task.session_id)
        session_id = task.session_id
    else:
        resume = False
        session_id = str(uuid.uuid4())
        store.update_task(task.id, session_id=session_id)

    folders = [str(folder)]
    for extra in main.folders[1:]:
        path = Path(extra).expanduser()
        if path.is_dir() and str(path) not in folders:
            folders.append(str(path))
    return main, task, folders, launcher.claude_args(session_id, resume, context_file)


def prepare_session(store: Store, task_id: str) -> SessionLaunch:
    """The command that runs a task's Claude session in the popup: started in
    the main task's folder, with the goal context and the task's session."""
    _main, _task, folders, args = _prepare(store, task_id)
    return SessionLaunch(folders[0], ["claude", *args])


def open_session(store: Store, task_id: str) -> str:
    """Show the task's agent session in a herdr tab, starting or resuming it.
    Returns launcher.open_row's outcome: "switched", "ready" or "waiting"."""
    main, task, folders, args = _prepare(store, task_id)
    return launcher.open_row(target_for(main, task), folders, args)


# ---------------------------------------------------------------- complete / delete


def _finish_main(store: Store, main: Task, *, verb: str) -> CompleteResult:
    """Close the main task's workspace, trash every session, drop the task."""
    if _close(launcher.close_workspace, main.title) == "busy":
        return CompleteResult(
            f"Claude is still busy in '{main.title}'. Let it finish or stop it first.", False
        )
    _trash_session(store, main, main)
    for sub in main.subtasks:
        _trash_session(store, sub, main)
    store.delete_task(main.id)
    sync_now(store)
    return CompleteResult(f"{verb}: {main.title}. Its sessions are in the trash for 30 days.", True)


def complete(store: Store, task_id: str) -> CompleteResult:
    """Check a task off. A subtask's tab closes and its session goes to the
    trash; when the last subtask is done, the main task completes too. A main
    task closes its workspace and leaves the list. Nothing happens while the
    task's Claude is working or waiting on a question."""
    task = _require(store, task_id)
    main = main_of(store, task)
    if task.is_main:
        return _finish_main(store, main, verb="Done")

    if _close(launcher.close_row, target_for(main, task)) == "busy":
        return CompleteResult(
            f"Claude is still busy in '{task.title}'. Let it finish or stop it first.", False
        )
    store.set_done(task.id, True)
    _trash_session(store, task, main)
    main = _require(store, main.id)
    if main.subtasks and all(s.done for s in main.subtasks):
        finished = _finish_main(store, main, verb="Done")
        if finished.closed:
            return finished
        sync_now(store)
        return CompleteResult(f"Done: {task.title}. {finished.message}", True)
    sync_now(store)
    return CompleteResult(f"Done: {task.title}", True)


def uncomplete(store: Store, task_id: str) -> Task:
    """Reopen a done subtask. Its session stays in the trash until it is
    opened again (open_session restores it)."""
    task = _require(store, task_id)
    if task.is_main:
        raise ValueError("main tasks leave the list when done; add a new one instead")
    updated = store.set_done(task.id, False)
    sync_now(store)
    return updated


def delete(store: Store, task_id: str) -> CompleteResult:
    """Remove a task without finishing it. Same clean-up as completing:
    its tab or workspace closes and its sessions go to the trash."""
    task = _require(store, task_id)
    main = main_of(store, task)
    if task.is_main:
        return _finish_main(store, main, verb="Deleted")
    if _close(launcher.close_row, target_for(main, task)) == "busy":
        return CompleteResult(
            f"Claude is still busy in '{task.title}'. Let it finish or stop it first.", False
        )
    _trash_session(store, task, main)
    store.delete_task(task.id)
    sync_now(store)
    return CompleteResult(f"Deleted: {task.title}", True)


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
    try:
        sync_now(store)
    except SyncFailed as e:
        messages.append(f"herdr sync failed: {e}")
    return messages
