"""Mirror the task list into herdr's sidebar.

Every main task is a herdr workspace labelled with its title, so herdr's Spaces
sidebar is the todo list. Subtasks have no workspace of their own; they show as
extra lines under their parent's entry, drawn from `$name` metadata tokens the
plugin reports on the workspace:

    $progress   "3 open" (open subtasks; done ones are in the trash), plus the main task's own agent
                status when it is working or blocked ("2/5 · working"). With no
                subtasks it is just the status, or empty.
    $s1..$s15   one line per open subtask: indented, LIVE_DOT when its
                Claude is running or IDLE_DOT (dimmed) when not, the title, plus
                " · working" / " · blocked" while that subtask's agent is busy.
                With more than 15 subtasks, $s15 becomes "+N more".

herdr strips leading spaces from token values, so the indent is made of
U+2800 (braille blank): it renders as empty space but is not whitespace.

A collapsed main task shows only its $progress (its subtask lines are
cleared), with COLLAPSED_MARK in front so it reads as folded.

herdr hides a sidebar row whose tokens are all unset, so an entry is exactly as
tall as its subtask list. Empty token values are cleared rather than set.

The sidebar layout itself lives in the user's herdr config.toml: see
`sidebar_config_toml()` and `install_sidebar_config()`.

This module only creates, renames and reports metadata on workspaces whose label
is a main task's title. It never closes anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import launcher
from db import Store
from task import Task

METADATA_SOURCE = "todo-tui"
MAX_SUB_LINES = 15  # herdr allows 16 rows per entry; row 1 is the title row.
MAX_VALUE_LEN = 80  # herdr caps metadata values at 80 characters.
BUSY = ("working", "blocked")

TODO_ROOT = Path.home() / "TodoList"

SUB_TOKENS = tuple(f"s{i}" for i in range(1, MAX_SUB_LINES + 1))
ALL_TOKENS = ("progress", *SUB_TOKENS)

CONFIG_BEGIN = "# >>> todo-tui sidebar >>>"
CONFIG_END = "# <<< todo-tui sidebar <<<"

# Colors for the sidebar rules (strict #RRGGBB, as herdr requires).
BLOCKED_FG = "#e06c75"
WORKING_FG = "#e5c07b"
LIVE_FG = "#61afef"


class SyncError(RuntimeError):
    pass


@dataclass
class SyncReport:
    synced: list[str] = field(default_factory=list)  # titles reported
    created: list[str] = field(default_factory=list)  # titles whose workspace was created
    errors: dict[str, str] = field(default_factory=dict)  # title -> message

    @property
    def ok(self) -> bool:
        return not self.errors


# ---------------------------------------------------------------- pure helpers


def agent_name(task: Task) -> str:
    """The herdr agent name a task's session runs under (see launcher)."""
    return f"todo-{task.id}"


def slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return s[:60].strip("-") or "task"


def task_folder(main: Task) -> Path:
    """The main task's working folder: its first folder, or ~/TodoList/<slug>."""
    if main.folders:
        return Path(main.folders[0]).expanduser()
    return TODO_ROOT / slug(main.title)


def _clip(text: str) -> str:
    return text if len(text) <= MAX_VALUE_LEN else text[: MAX_VALUE_LEN - 3] + "..."


def _busy(status: str | None) -> str | None:
    return status if status in BUSY else None


# Subtask lines: indent herdr won't strip, and the done marker the rules dim.
SUB_INDENT = "\u2800\u2800"
LIVE_DOT = "\u25cf"  # the subtask's Claude is running
IDLE_DOT = "\u25cb"  # not started yet
COLLAPSED_MARK = "\u25b8"  # shown before the progress of a collapsed main task


def sidebar_tokens(main: Task, agent_status: dict[str, str]) -> dict[str, str]:
    """All sidebar tokens for one main task. Always returns every key in
    ALL_TOKENS; an empty value means "clear this token".

    `agent_status` maps herdr agent names (`todo-<task id>`) to their status.
    """
    total = len(main.subtasks)  # open subtasks only: done ones are in the trash
    parts = [f"{total} open"] if total else []
    main_busy = _busy(agent_status.get(agent_name(main)))
    if main_busy:
        parts.append(main_busy)
    progress = " · ".join(parts)
    if main.collapsed and total:
        progress = f"{COLLAPSED_MARK} {progress}"
    tokens = {"progress": _clip(progress)}

    subs = [] if main.collapsed else main.subtasks
    shown = subs if len(subs) <= MAX_SUB_LINES else subs[: MAX_SUB_LINES - 1]
    for i, token in enumerate(SUB_TOKENS):
        if i < len(shown):
            sub = shown[i]
            status = agent_status.get(agent_name(sub))
            dot = LIVE_DOT if status else IDLE_DOT
            line = f"{SUB_INDENT}{dot} {sub.title}"
            sub_busy = _busy(status)
            if sub_busy:
                line += f" · {sub_busy}"
            tokens[token] = _clip(line)
        else:
            tokens[token] = ""
    if len(subs) > MAX_SUB_LINES:
        tokens[SUB_TOKENS[-1]] = f"{SUB_INDENT}+{len(subs) - len(shown)} more"
    return tokens


# ---------------------------------------------------------------- herdr sync


def _status_map(agents: list[dict]) -> dict[str, str]:
    return {a["name"]: a.get("agent_status", "") for a in agents if a.get("name")}


def _workspace_ids() -> dict[str, str]:
    """label -> workspace id (first match wins for duplicate labels)."""
    ids: dict[str, str] = {}
    for ws in launcher._herdr("workspace", "list").get("workspaces", []):
        ids.setdefault(ws.get("label", ""), ws["workspace_id"])
    return ids


def ensure_folder(store: Store, main: Task) -> Path:
    """Make sure the main task has an existing folder. A task without folders
    gets ~/TodoList/<slug>, created and saved to the task. A configured folder
    that no longer exists is an error (it is never recreated)."""
    folder = task_folder(main)
    if main.folders:
        if not folder.is_dir():
            raise SyncError(f"folder does not exist: {folder}")
        return folder
    folder.mkdir(parents=True, exist_ok=True)
    store.update_task(main.id, folders=[str(folder)])
    main.folders = [str(folder)]
    return folder


def sync_task(
    store: Store,
    main: Task,
    *,
    agents: list[dict] | None = None,
    workspaces: dict[str, str] | None = None,
) -> str:
    """Ensure `main` has its workspace and up-to-date sidebar lines. Returns
    the workspace id. Pass `agents` / `workspaces` to reuse lookups."""
    folder = ensure_folder(store, main)
    if workspaces is None:
        workspaces = _workspace_ids()
    workspace_id = workspaces.get(main.title)
    if workspace_id is None:
        workspace_id = launcher.create_workspace(main.title, str(folder), focus=False)
        workspaces[main.title] = workspace_id
    if agents is None:
        agents = launcher.list_agents()
    tokens = sidebar_tokens(main, _status_map(agents))
    launcher.report_workspace_metadata(
        workspace_id,
        {k: v for k, v in tokens.items() if v},
        [k for k, v in tokens.items() if not v],
        source=METADATA_SOURCE,
    )
    return workspace_id


def sync_all(store: Store) -> SyncReport:
    """Sync every main task. One `workspace list` and one `agent list` call;
    a failure on one task is recorded and the rest still sync."""
    report = SyncReport()
    workspaces = _workspace_ids()
    agents = launcher.list_agents()
    for main in store.list_tasks():
        existed = main.title in workspaces
        try:
            sync_task(store, main, agents=agents, workspaces=workspaces)
        except (SyncError, launcher.HerdrError, OSError) as e:
            report.errors[main.title] = str(e)
            continue
        report.synced.append(main.title)
        if not existed:
            report.created.append(main.title)
    return report


def rename_task_workspace(old_title: str, new_title: str) -> bool:
    """Follow a main task's title edit. Returns True if a workspace was renamed.
    Does nothing if there is no workspace with the old title, or if another
    workspace already has the new one."""
    if old_title == new_title:
        return False
    workspaces = _workspace_ids()
    workspace_id = workspaces.get(old_title)
    if workspace_id is None or new_title in workspaces:
        return False
    launcher.rename_workspace(workspace_id, new_title)
    return True


# ---------------------------------------------------------------- sidebar config


def _sub_row(token: str) -> str:
    rules = (
        f'{{ contains = "blocked", fg = "{BLOCKED_FG}", bold = true }}, '
        f'{{ contains = "working", fg = "{WORKING_FG}" }}, '
        f'{{ contains = "{LIVE_DOT}", fg = "{LIVE_FG}" }}, '
        f'{{ contains = "{IDLE_DOT}", dim = true }}'
    )
    return f'  [{{ token = "${token}", rules = [{rules}] }}],'


def sidebar_config_toml() -> str:
    """The `[ui.sidebar.spaces]` block (between marker comments) that turns
    herdr's Spaces sidebar into the todo list."""
    progress = (
        f'{{ token = "$progress", dim = true, rules = ['
        f'{{ contains = "blocked", fg = "{BLOCKED_FG}", bold = true, dim = false }}, '
        f'{{ contains = "working", fg = "{WORKING_FG}", dim = false }}] }}'
    )
    lines = [
        CONFIG_BEGIN,
        "# Managed by todo-tui: herdr's Spaces sidebar is the todo list.",
        "[ui.sidebar.spaces]",
        "rows = [",
        f'  ["state_icon", "workspace", {progress}],',
        *(_sub_row(t) for t in SUB_TOKENS),
        "]",
        CONFIG_END,
    ]
    return "\n".join(lines) + "\n"


def install_sidebar_config(config_path: Path | str) -> bool:
    """Insert the sidebar block into herdr's config.toml, or replace the one
    between the markers. Returns True if the file changed. Refuses to touch a
    config that already has its own `[ui.sidebar.spaces]` table outside the
    markers, since TOML forbids defining a table twice."""
    path = Path(config_path).expanduser()
    text = path.read_text() if path.exists() else ""
    block = sidebar_config_toml()
    start = text.find(CONFIG_BEGIN)
    end = text.find(CONFIG_END)
    if start != -1 and end != -1 and end > start:
        end_of_block = text.find("\n", end)
        end_of_block = len(text) if end_of_block == -1 else end_of_block + 1
        new = text[:start] + block + text[end_of_block:]
    else:
        if re.search(r"^\s*\[ui\.sidebar\.spaces\]", text, flags=re.MULTILINE):
            raise SyncError(
                f"{path} already defines [ui.sidebar.spaces]; remove it to let todo-tui manage it"
            )
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        new = text + sep + block
    if new == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new)
    return True
