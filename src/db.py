"""SQLite storage for tasks and the session trash bin.

One database file, `~/.local/share/todo-tui/todo.db` (override with
`TODO_TUI_DB`). Every method commits on its own; the schema is versioned with
`PRAGMA user_version` so later changes can migrate in place.

Tables:
- `tasks`: main tasks and subtasks (`parent_id`), ordered by `position`.
  Deleting a main task deletes its subtasks.
- `trash`: sessions of finished tasks. `files` is a JSON list of
  `{"original": path, "stored": path}` for every file moved into the trash, so
  a restore can put them back. Rows older than the retention period are
  purged together with their files (see sessions.py).
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from task import Task

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    parent_id TEXT REFERENCES tasks(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    initial_context TEXT NOT NULL DEFAULT '',
    folders TEXT NOT NULL DEFAULT '[]',
    agent_kind TEXT NOT NULL DEFAULT 'claude',
    session_id TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    done_at TEXT,
    collapsed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX tasks_parent ON tasks(parent_id, position);
CREATE TABLE trash (
    session_id TEXT PRIMARY KEY,
    agent_kind TEXT NOT NULL DEFAULT 'claude',
    task_title TEXT NOT NULL,
    parent_title TEXT,
    folders TEXT NOT NULL DEFAULT '[]',
    trashed_at TEXT NOT NULL,
    files TEXT NOT NULL DEFAULT '[]'
);
"""

_TASK_COLUMNS = (
    "id, parent_id, title, initial_context, folders, agent_kind, "
    "session_id, position, created_at, done_at, collapsed"
)


def default_path() -> Path:
    env = os.environ.get("TODO_TUI_DB")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "todo-tui" / "todo.db"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class TrashEntry:
    session_id: str
    task_title: str
    trashed_at: str
    agent_kind: str = "claude"
    parent_title: str | None = None
    folders: list[str] = field(default_factory=list)
    files: list[dict[str, str]] = field(default_factory=list)


class Store:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def close(self) -> None:
        self.conn.close()

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            with self.conn:
                self.conn.executescript(_SCHEMA)
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return
        if version < 2:
            # v2: main tasks can be collapsed (subtasks hidden in picker and sidebar).
            with self.conn:
                self.conn.execute(
                    "ALTER TABLE tasks ADD COLUMN collapsed INTEGER NOT NULL DEFAULT 0"
                )
                self.conn.execute("PRAGMA user_version = 2")

    # ------------------------------------------------------------------ tasks

    def list_tasks(self) -> list[Task]:
        """Open main tasks in order, each with its open subtasks in order.
        Done tasks are in the trash (`list_done`), not in the list."""
        rows = self.conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE done_at IS NULL "
            "ORDER BY position, created_at, rowid"
        ).fetchall()
        tasks = [_row_to_task(r) for r in rows]
        mains = [t for t in tasks if t.parent_id is None]
        by_id = {t.id: t for t in mains}
        for t in tasks:
            if t.parent_id is not None and t.parent_id in by_id:
                by_id[t.parent_id].subtasks.append(t)
        return mains

    def get(self, task_id: str, *, include_done_subtasks: bool = False) -> Task | None:
        """Any task, done or not. A main task comes with its open subtasks
        (all of them with include_done_subtasks)."""
        row = self.conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return None
        task = _row_to_task(row)
        if task.is_main:
            task.subtasks = self._subtasks(task.id, include_done=include_done_subtasks)
        return task

    def _subtasks(self, parent_id: str, *, include_done: bool = False) -> list[Task]:
        where = "" if include_done else " AND done_at IS NULL"
        rows = self.conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE parent_id = ?{where} "
            "ORDER BY position, created_at, rowid",
            (parent_id,),
        ).fetchall()
        return [_row_to_task(r) for r in rows]

    def list_done(self) -> list[tuple[Task, Task | None]]:
        """The task trash: done tasks, newest first, as (task, parent) where
        parent is None for a main task. Subtasks finished together with their
        main task (same done_at) are left out: restoring the main task brings
        them back."""
        rows = self.conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE done_at IS NOT NULL "
            "ORDER BY done_at DESC, rowid DESC"
        ).fetchall()
        done = [_row_to_task(r) for r in rows]
        parents: dict[str, Task | None] = {}
        out: list[tuple[Task, Task | None]] = []
        for task in done:
            if task.is_main:
                task.subtasks = [
                    s
                    for s in self._subtasks(task.id, include_done=True)
                    if s.done_at == task.done_at
                ]
                out.append((task, None))
                continue
            if task.parent_id not in parents:
                parents[task.parent_id] = self.get(task.parent_id)
            parent = parents[task.parent_id]
            if parent is not None and parent.done_at == task.done_at:
                continue  # bundled with its main task
            out.append((task, parent))
        return out

    def delete_done_before(self, cutoff_iso: str) -> list[str]:
        """Permanently delete tasks done before the cutoff (a main task takes
        its subtasks with it). Returns the deleted ids."""
        rows = self.conn.execute(
            "SELECT id FROM tasks WHERE done_at IS NOT NULL AND done_at < ?", (cutoff_iso,)
        ).fetchall()
        ids = [r["id"] for r in rows]
        with self.conn:
            self.conn.executemany("DELETE FROM tasks WHERE id = ?", [(i,) for i in ids])
        return ids

    def find_by_title(self, title: str) -> Task | None:
        """The main task with this title (herdr workspaces are labelled by it)."""
        row = self.conn.execute(
            "SELECT id FROM tasks WHERE parent_id IS NULL AND title = ? AND done_at IS NULL "
            "ORDER BY position, rowid LIMIT 1",
            (title,),
        ).fetchone()
        return self.get(row["id"]) if row else None

    def find_by_session(self, session_id: str) -> Task | None:
        row = self.conn.execute(
            "SELECT id FROM tasks WHERE session_id = ? LIMIT 1", (session_id,)
        ).fetchone()
        return self.get(row["id"]) if row else None

    def add_task(
        self,
        title: str,
        *,
        parent_id: str | None = None,
        initial_context: str = "",
        folders: list[str] | None = None,
        agent_kind: str = "claude",
        session_id: str | None = None,
        task_id: str | None = None,
        done_at: str | None = None,
    ) -> Task:
        """Append a main task (or a subtask of `parent_id`) at the end."""
        title = title.strip()
        if not title:
            raise ValueError("task title must not be empty")
        if parent_id is not None and self.get(parent_id) is None:
            raise ValueError(f"no parent task {parent_id}")
        position = self.conn.execute(
            "SELECT COALESCE(MAX(position) + 1, 0) FROM tasks WHERE parent_id IS ?",
            (parent_id,),
        ).fetchone()[0]
        task = Task(
            id=task_id or uuid.uuid4().hex[:8],
            title=title,
            parent_id=parent_id,
            initial_context=initial_context,
            folders=list(folders or []),
            agent_kind=agent_kind,
            session_id=session_id,
            position=position,
            created_at=now_iso(),
            done_at=done_at,
        )
        with self.conn:
            self.conn.execute(
                f"INSERT INTO tasks ({_TASK_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task.id,
                    task.parent_id,
                    task.title,
                    task.initial_context,
                    json.dumps(task.folders),
                    task.agent_kind,
                    task.session_id,
                    task.position,
                    task.created_at,
                    task.done_at,
                    int(task.collapsed),
                ),
            )
        return task

    _UPDATABLE = frozenset(
        {
            "title",
            "initial_context",
            "folders",
            "agent_kind",
            "session_id",
            "position",
            "done_at",
            "collapsed",
        }
    )

    def update_task(self, task_id: str, **fields) -> Task:
        unknown = set(fields) - self._UPDATABLE
        if unknown:
            raise ValueError(f"cannot update {sorted(unknown)}")
        if "title" in fields:
            fields["title"] = fields["title"].strip()
            if not fields["title"]:
                raise ValueError("task title must not be empty")
        if "folders" in fields:
            fields["folders"] = json.dumps(list(fields["folders"]))
        if "collapsed" in fields:
            fields["collapsed"] = int(bool(fields["collapsed"]))
        if fields:
            assignments = ", ".join(f"{name} = ?" for name in fields)
            with self.conn:
                cur = self.conn.execute(
                    f"UPDATE tasks SET {assignments} WHERE id = ?", (*fields.values(), task_id)
                )
            if cur.rowcount == 0:
                raise KeyError(task_id)
        task = self.get(task_id)
        if task is None:
            raise KeyError(task_id)
        return task

    def set_done(self, task_id: str, done: bool) -> Task:
        return self.update_task(task_id, done_at=now_iso() if done else None)

    def delete_task(self, task_id: str) -> None:
        """Delete a task; a main task's subtasks go with it."""
        with self.conn:
            self.conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    # ------------------------------------------------------------------ trash

    def add_trash(self, entry: TrashEntry) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO trash (session_id, agent_kind, task_title, "
                "parent_title, folders, trashed_at, files) VALUES (?,?,?,?,?,?,?)",
                (
                    entry.session_id,
                    entry.agent_kind,
                    entry.task_title,
                    entry.parent_title,
                    json.dumps(entry.folders),
                    entry.trashed_at,
                    json.dumps(entry.files),
                ),
            )

    def get_trash(self, session_id: str) -> TrashEntry | None:
        row = self.conn.execute(
            "SELECT * FROM trash WHERE session_id = ?", (session_id,)
        ).fetchone()
        return _row_to_trash(row) if row else None

    def list_trash(self) -> list[TrashEntry]:
        rows = self.conn.execute("SELECT * FROM trash ORDER BY trashed_at DESC").fetchall()
        return [_row_to_trash(r) for r in rows]

    def remove_trash(self, session_id: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM trash WHERE session_id = ?", (session_id,))

    def trashed_before(self, cutoff_iso: str) -> list[TrashEntry]:
        rows = self.conn.execute(
            "SELECT * FROM trash WHERE trashed_at < ? ORDER BY trashed_at", (cutoff_iso,)
        ).fetchall()
        return [_row_to_trash(r) for r in rows]


def _row_to_task(row: sqlite3.Row) -> Task:
    return Task(
        id=row["id"],
        title=row["title"],
        parent_id=row["parent_id"],
        initial_context=row["initial_context"],
        folders=json.loads(row["folders"]),
        agent_kind=row["agent_kind"],
        session_id=row["session_id"],
        position=row["position"],
        created_at=row["created_at"],
        done_at=row["done_at"],
        collapsed=bool(row["collapsed"]),
    )


def _row_to_trash(row: sqlite3.Row) -> TrashEntry:
    return TrashEntry(
        session_id=row["session_id"],
        agent_kind=row["agent_kind"],
        task_title=row["task_title"],
        parent_title=row["parent_title"],
        folders=json.loads(row["folders"]),
        trashed_at=row["trashed_at"],
        files=json.loads(row["files"]),
    )
