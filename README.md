# todo-tui

A [herdr](https://herdr.dev) plugin that turns herdr's sidebar into your todo list. Every main todo is a herdr workspace with its own Claude session; subtasks show as lines under it in the sidebar and get their own Claude sessions as tabs in that workspace. No dates: the list only holds what you're actively working on, and finished sessions wait in a trash bin for 30 days in case you want them back.

```
 spaces
 · Todo TUI · 2/5
   [x] Fix navigation
   [ ] Show status · blocked
 · Suite Unknown
 · Encrypt cookies · 0/1
   [ ] Multiple profiles
```

## Install

```bash
git clone git@github.com:msestero/todo-tui.git
cd todo-tui
./install.sh                          # creates .venv, symlinks `todo` onto PATH
herdr plugin link ~/Projects/todo-tui
```

Then add to `~/.config/herdr/config.toml` (the sidebar block can be installed with `sync.install_sidebar_config`, which keeps it between `# >>> todo-tui sidebar >>>` markers):

```toml
[ui]
sidebar_width = 36

[[keys.command]]
key = "prefix+t"
type = "plugin_action"
command = "todo-tui.menu"
description = "todo menu"

[[keys.command]]
key = "prefix+a"
type = "plugin_action"
command = "todo-tui.add"
description = "add todo"
```

and run `herdr server reload-config`.

## Use

- `prefix+t` opens the task picker: every todo with its subtasks indented under it, the cursor on the todo of the workspace you're in.
- `prefix+a` adds a todo.

In the popup:

| Key | Action |
|---|---|
| `enter` / `c` | Open the selected task's Claude session in a popup |
| `e` | Edit the selected task's settings |
| `←` / `→` / `z` | Collapse / expand / toggle the selected todo's subtasks (also folds them in herdr's sidebar) |
| `a` | Add a main todo |
| `s` | Add a subtask to the selected todo |
| `space` | Check off (or un-check a subtask) |
| `d` | Delete the selected task |
| `esc` / `q` | Close |

A todo has a **title** (the goal every session on it works toward), an **initial context**, a **folder** (main todos; defaults to `~/TodoList/<title>`), and an optional **session id**.

## How sessions work

- Opening a task runs its Claude session in a popup over the current workspace, started in the todo's folder. It resumes the task's session if it has one; close the popup with Claude's own exit (`/exit` or ctrl+d twice).
- Every session is told the main todo's title as its goal, the initial context, the subtask it's working on, and the subtask checklist.
- All sessions on a todo share `AGENTS.md` in the todo's folder: they read it to see what the others did and record their own progress there.
- Checking off a subtask closes its tab and moves its session to the trash. Finishing the last subtask, or checking off the main todo, closes the workspace, trashes every session and removes the todo. Nothing closes while a Claude there is working or waiting on a question.
- The trash keeps sessions for 30 days, then deletes them for good (checked when herdr starts). Putting a trashed session id on a new todo or subtask brings it back, and it resumes in the new workspace.

## Data

- Tasks and the trash index: SQLite at `~/.local/share/todo-tui/todo.db` (override with `TODO_TUI_DB`).
- Trashed sessions: `~/.local/share/todo-tui/trash/<session id>/` (override with `TODO_TUI_TRASH`).
- The old JSON list (`~/.config/todo-tui/todos.json`) is imported once on first start and renamed to `todos.json.imported`.

## CLI

`todo menu` (default), `todo add`, `todo sync` (rebuild the sidebar from the database), `todo startup` (import, purge expired trash, sync), `todo event` (used by the plugin's event hook).

## Development

```bash
.venv/bin/python -m pytest tests/
.venv/bin/ruff check src/ tests/ && .venv/bin/ruff format --check src/ tests/
```

Try changes against a throwaway database: `TODO_TUI_DB=/tmp/todo.db TODO_TUI_TRASH=/tmp/trash todo sync`.
