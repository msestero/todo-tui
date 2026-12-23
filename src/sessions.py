"""Trash bin for agent sessions of finished tasks.

When a task is done, its Claude session history is moved out of Claude's
project folders into the trash (`~/.local/share/todo-tui/trash/<session id>/`)
and recorded in the database. Trashed sessions can't be resumed by accident;
referencing the id in a new task restores them. Entries older than
RETENTION_DAYS are purged for good, files included.

Claude keeps each session per project folder:
`<claude projects dir>/<encoded cwd>/<session id>.jsonl`, plus sometimes a
`<session id>/` directory next to it. A session resumed from another folder can
exist in several project folders, so every copy is moved.
"""

from __future__ import annotations

import os
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from db import Store, TrashEntry, now_iso

RETENTION_DAYS = 30

_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")


def claude_projects_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    root = Path(base).expanduser() if base else Path.home() / ".claude"
    return root / "projects"


def trash_dir() -> Path:
    env = os.environ.get("TODO_TUI_TRASH")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "todo-tui" / "trash"


def _check_id(session_id: str) -> str:
    if not isinstance(session_id, str) or not _SESSION_ID.match(session_id):
        raise ValueError(f"not a valid session id: {session_id!r}")
    return session_id


def session_files(session_id: str) -> list[Path]:
    """Every `<id>.jsonl` file and `<id>/` directory directly inside any
    Claude project folder."""
    _check_id(session_id)
    root = claude_projects_dir()
    if not root.is_dir():
        return []
    found: list[Path] = []
    for project in sorted(p for p in root.iterdir() if p.is_dir()):
        transcript = project / f"{session_id}.jsonl"
        if transcript.is_file():
            found.append(transcript)
        folder = project / session_id
        if folder.is_dir():
            found.append(folder)
    return found


def transcript_exists(session_id: str) -> bool:
    """Whether Claude still has this session's conversation (`<id>.jsonl` in
    some project folder), so `claude --resume <id>` can find it."""
    return any(p.suffix == ".jsonl" for p in session_files(session_id))


def in_trash(store: Store, session_id: str) -> bool:
    return store.get_trash(session_id) is not None


def trash_session(
    store: Store,
    session_id: str,
    *,
    task_title: str,
    parent_title: str | None = None,
    folders: list[str] | tuple[str, ...] = (),
    agent_kind: str = "claude",
    now: str | None = None,
) -> TrashEntry:
    """Move a session's files into the trash and record it. The entry is
    recorded even if no files were found, so the id stays known."""
    _check_id(session_id)
    existing = store.get_trash(session_id)
    moved: list[dict[str, str]] = list(existing.files) if existing else []
    session_trash = trash_dir() / session_id
    for path in session_files(session_id):
        target = session_trash / path.parent.name / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            # Already trashed a copy from this project folder: keep both.
            target = target.with_name(f"{target.name}.{len(moved)}")
        shutil.move(str(path), str(target))
        moved.append({"original": str(path), "stored": str(target)})
    entry = TrashEntry(
        session_id=session_id,
        task_title=task_title,
        trashed_at=now or now_iso(),
        agent_kind=agent_kind,
        parent_title=parent_title,
        folders=list(folders),
        files=moved,
    )
    store.add_trash(entry)
    return entry


def restore_session(store: Store, session_id: str) -> bool:
    """Put a trashed session's files back where they came from. A file whose
    original location is taken again is left in the trash folder rather than
    overwritten. Returns False if the session isn't in the trash."""
    _check_id(session_id)
    entry = store.get_trash(session_id)
    if entry is None:
        return False
    kept = False
    for item in entry.files:
        stored, original = Path(item["stored"]), Path(item["original"])
        if not stored.exists():
            continue
        if original.exists():
            kept = True
            continue
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(stored), str(original))
    store.remove_trash(session_id)
    session_trash = trash_dir() / session_id
    if not kept and session_trash.is_dir():
        shutil.rmtree(session_trash)
    return True


def _cutoff(days: int, now: datetime | str | None) -> str:
    if now is None:
        current = datetime.now(UTC)
    elif isinstance(now, str):
        current = datetime.fromisoformat(now)
    else:
        current = now
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return (current.astimezone(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


def delete_session(store: Store, session_id: str) -> bool:
    """Permanently delete a trashed session's files and row. Returns False if
    it was not in the trash."""
    entry = store.get_trash(session_id)
    if entry is None:
        return False
    session_trash = trash_dir() / entry.session_id
    if session_trash.is_dir():
        shutil.rmtree(session_trash)
    for item in entry.files:
        stored = Path(item["stored"])
        if stored.is_dir():
            shutil.rmtree(stored, ignore_errors=True)
        elif stored.exists():
            stored.unlink()
    store.remove_trash(entry.session_id)
    return True


def purge_expired(
    store: Store, *, days: int = RETENTION_DAYS, now: datetime | str | None = None
) -> list[str]:
    """Delete sessions trashed more than `days` ago, files and rows. Returns
    the purged session ids."""
    purged: list[str] = []
    for entry in store.trashed_before(_cutoff(days, now)):
        delete_session(store, entry.session_id)
        purged.append(entry.session_id)
    return purged


def purge_expired_tasks(
    store: Store, *, days: int = RETENTION_DAYS, now: datetime | str | None = None
) -> list[str]:
    """Delete tasks that have been done (in the task trash) for more than
    `days`. Returns the deleted task ids."""
    return store.delete_done_before(_cutoff(days, now))
