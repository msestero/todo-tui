"""herdr plugin entry point: keep the todo list running in its own workspace.

herdr runs this (see `herdr-plugin.toml`) with the plugin directory as the
working directory:

- `startup`: after herdr starts or restores its session. Makes sure the Todos
  workspace exists and the list is running in it, and focuses it, so herdr
  opens straight into the todo list.
- `open`: the "Open todo list" action, bound to a key in herdr's config. Same
  thing, from anywhere.

The list runs in the first pane of the Todos workspace. If that pane is back at
its shell prompt (the list was quit, or herdr restored the workspace without
its process), the list is started again.
"""

from __future__ import annotations

import sys
from pathlib import Path

import launcher

TODOS_LABEL = "Todos"

# The repo's `todo` launcher script, one level above src/.
TODO_COMMAND = str(Path(__file__).resolve().parent.parent / "todo")


def ensure_todos_workspace(todo_command: str = TODO_COMMAND) -> str:
    """Find or create the Todos workspace, make sure the list runs in it, and
    focus it. Returns "created", "started" or "focused"."""
    workspace_id = launcher.find_workspace(TODOS_LABEL)
    if workspace_id is None:
        created = launcher._herdr(
            "workspace", "create", "--cwd", str(Path.home()),
            "--label", TODOS_LABEL, "--focus",
        )  # fmt: skip
        launcher._herdr("tab", "rename", created["tab"]["tab_id"], TODOS_LABEL)
        launcher._herdr("pane", "run", created["root_pane"]["pane_id"], todo_command)
        return "created"

    outcome = "focused"
    pane_id = _list_pane(workspace_id)
    if pane_id is not None and not _runs_todo_list(pane_id):
        launcher._herdr("pane", "run", pane_id, todo_command)
        outcome = "started"
    launcher._herdr("workspace", "focus", workspace_id)
    return outcome


def _list_pane(workspace_id: str) -> str | None:
    panes = launcher._herdr("pane", "list", "--workspace", workspace_id).get("panes", [])
    return panes[0]["pane_id"] if panes else None


def _runs_todo_list(pane_id: str) -> bool:
    info = launcher._herdr("pane", "process-info", "--pane", pane_id)["process_info"]
    return any(
        "todo.py" in proc.get("cmdline", "") for proc in info.get("foreground_processes", [])
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("startup", "open"):
        print("usage: herdr_plugin.py startup|open", file=sys.stderr)
        return 2
    try:
        print(ensure_todos_workspace())
    except launcher.HerdrError as e:
        print(f"todo-tui: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
