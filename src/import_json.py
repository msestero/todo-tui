"""One-time import from the old JSON store into SQLite.

The old store was one JSON file (`~/.config/todo-tui/todos.json`, override with
`TODO_TUI_DATA`) of dated todos. The new list has no dates and only holds work
in progress, so:

- open todos become main tasks (id, title, folders and session kept), and
  their subtasks become subtasks (done ones stay as done);
- done todos are not imported; every session they or their subtasks had goes
  to the trash bin, so it can still be revived for 30 days.

The import only runs into an empty database, and afterwards the JSON file is
renamed to `<name>.imported` as a backup. Running it again does nothing.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

import sessions
from db import Store, now_iso


@dataclass
class ImportReport:
    tasks: int
    subtasks: int
    trashed: int
    backup: Path


def legacy_path() -> Path:
    env = os.environ.get("TODO_TUI_DATA")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".config" / "todo-tui" / "todos.json"


def import_legacy(
    store: Store, json_path: Path | str | None = None, *, now: str | None = None
) -> ImportReport | None:
    """Import the old JSON file into an empty store. Returns None when there is
    nothing to do (no file, or the store already has tasks or trash)."""
    path = Path(json_path) if json_path is not None else legacy_path()
    if not path.is_file():
        return None
    if store.list_tasks() or store.list_trash():
        return None

    stamp = now or now_iso()
    raw = json.loads(path.read_text(encoding="utf-8"))
    tasks = subtasks = trashed = 0
    for todo in raw.get("todos", []):
        title = (todo.get("text") or "").strip()
        if not title:
            continue
        subs = todo.get("subtasks") or []
        if todo.get("done", False):
            trashed += _trash_done_todo(store, todo, title, subs, stamp)
            continue
        main = store.add_task(
            title,
            task_id=todo.get("id"),
            folders=list(todo.get("folders") or []),
            session_id=todo.get("claude_session_id"),
        )
        tasks += 1
        for sub in subs:
            sub_title = (sub.get("text") or "").strip()
            if not sub_title:
                continue
            store.add_task(
                sub_title,
                parent_id=main.id,
                task_id=sub.get("id"),
                folders=list(sub.get("folders") or []),
                session_id=sub.get("claude_session_id"),
                done_at=stamp if sub.get("done", False) else None,
            )
            subtasks += 1

    backup = path.with_name(path.name + ".imported")
    path.rename(backup)
    return ImportReport(tasks=tasks, subtasks=subtasks, trashed=trashed, backup=backup)


def _trash_done_todo(store: Store, todo: dict, title: str, subs: list[dict], stamp: str) -> int:
    folders = list(todo.get("folders") or [])
    count = 0
    session = todo.get("claude_session_id")
    if session:
        sessions.trash_session(store, session, task_title=title, folders=folders, now=stamp)
        count += 1
    for sub in subs:
        sub_session = sub.get("claude_session_id")
        if sub_session:
            sessions.trash_session(
                store,
                sub_session,
                task_title=(sub.get("text") or "").strip() or title,
                parent_title=title,
                folders=list(sub.get("folders") or []) or folders,
                now=stamp,
            )
            count += 1
    return count
