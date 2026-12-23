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

- **Click a todo in herdr's sidebar** to open its workspace. The todo's Claude starts in the first tab, and every open subtask has its own tab next to it. Click a subtask's tab to start its Claude there.
- `prefix+t` opens the todo menu: each todo is a card with its initial context and open subtasks, plus a Trash view.
- `prefix+a` adds a todo.

In the menu:

| Key | Action |
|---|---|
| `enter` / click | Switch to the task's tab and start its Claude |
| `e` | Edit the selected task's settings |
| `space` / `d` | Done: the task leaves the list and goes to the trash |
| `a` / `s` | Add a todo / a subtask to the selected todo |
| `←` / `→` / `z` | Collapse / expand / toggle a todo's subtasks (also in herdr's sidebar) |
| `tab` | Switch between Todos and Trash |
| `r` | (Trash) Restore the selected task |
| `x` `x` | (Trash) Delete the selected task forever |
| `esc` / `q` | Close |

A todo has a **title** (the goal every session on it works toward), an **initial context**, a **folder** (main todos; defaults to `~/TodoList/<title>`), and an optional **session id**.

## How sessions work

- A todo is a herdr workspace. Its own session runs in the tab named after it; each open subtask's session runs in a tab named after the subtask, with a shell per folder on the right. Tabs are created when you visit the workspace, and a task's Claude starts when its tab is focused (herdr's `tab.focused` hook runs `todo focus`).
- Every session is told the main todo's title as its goal, the initial context, the subtask it's working on, and the open subtasks.
- All sessions on a todo share `AGENTS.md` in the todo's folder: they read it to see what the others did and record their own progress there.
- Marking a subtask done closes its tab, moves its session to the session trash, and moves the subtask to the Trash view. Marking a todo done closes its workspace and does the same for it and its open subtasks. Nothing closes while a Claude there is working or waiting on a question.
- Trashed tasks and sessions are kept for 30 days, then deleted for good (checked when herdr starts). Restoring a todo brings back the subtasks that were finished with it; restoring a subtask whose todo is in the trash brings the todo back too. Putting a trashed session id on a new task also brings that session back.

## Data

- Tasks and the trash index: SQLite at `~/.local/share/todo-tui/todo.db` (override with `TODO_TUI_DB`).
- Trashed sessions: `~/.local/share/todo-tui/trash/<session id>/` (override with `TODO_TUI_TRASH`).
- The old JSON list (`~/.config/todo-tui/todos.json`) is imported once on first start and renamed to `todos.json.imported`.

## CLI

`todo menu` (default), `todo add`, `todo open <task id>` (switch to the task's tab and start its Claude), `todo sync` (rebuild the sidebar from the database), `todo startup` (import, purge expired trash, sync), `todo event` and `todo focus` (used by the plugin's event hooks).

## Development

```bash
.venv/bin/python -m pytest tests/
.venv/bin/ruff check src/ tests/ && .venv/bin/ruff format --check src/ tests/
```

Try changes against a throwaway database: `TODO_TUI_DB=/tmp/todo.db TODO_TUI_TRASH=/tmp/trash todo sync`.
