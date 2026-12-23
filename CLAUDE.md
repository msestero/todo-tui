# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

- **CLI:** `./todo <menu|add|sync|startup|event|focus|open ID>` (bash launcher that execs `.venv/bin/python src/todo.py`)
- **Run tests:** `.venv/bin/python -m pytest tests/`
- **Lint / format:** `.venv/bin/ruff check src/ tests/` / `.venv/bin/ruff format src/ tests/`
- **Install (dev):** `./install.sh` sets up `.venv`, installs runtime + dev deps, and wires up the git pre-commit hook. Then `herdr plugin link ~/Projects/todo-tui`.
- **Isolated data:** `TODO_TUI_DB=/tmp/todo.db TODO_TUI_TRASH=/tmp/trash TODO_TUI_DATA=/tmp/none.json`. Tests always use tmp paths and env overrides; never touch the real `~/.claude`, database or herdr config from tests.
- **Isolated herdr:** `XDG_CONFIG_HOME=<tmp>` gives herdr its own config and socket (`herdr config check` and a second server under tmux). Use it to try popups or sidebar config without touching the user's live herdr; capture the screen with `tmux -L <name> capture-pane -p`.

## Workflow (for Claude)

When making changes, follow this loop:

1. **Add or update tests alongside any feature or logic change.** New behavior in `src/` should land with new assertions in `tests/`. Bug fixes get a regression test.
2. **Before claiming a task is done, run:** `.venv/bin/ruff check src/ tests/ && .venv/bin/ruff format --check src/ tests/ && .venv/bin/python -m pytest tests/`. All three must pass.
3. **If green, commit and push immediately.** The user prefers small commits pushed to `master` rather than batched. Use terse commit messages (one short line is fine).
4. **If anything is red, fix it before committing.** Do not skip hooks (`--no-verify`) without being asked.

The git pre-commit hook (`scripts/pre-commit`, symlinked into `.git/hooks/`) runs the same lint + format-check + tests gate, so a `git commit` will fail on red.

UI-only changes that genuinely have no testable logic (pure CSS, label tweaks) don't need new tests, but flows, store, sync, trash logic, key bindings, and form behavior do.

## Architecture

todo-tui is a herdr plugin (`herdr-plugin.toml`). herdr's own sidebar is the todo list: each main task is a herdr workspace labelled with its title, and its subtasks are rendered under it from workspace metadata tokens (`$progress`, `$s1`..`$s15`; empty tokens collapse). Popups (Textual apps in herdr `placement = "popup"` panes) are the only UI. The menu shows each open todo as a card (accent bar, context line, open subtasks with status dots) plus a Trash view (`tab`); `enter` or a click closes it and runs `todo open <id>` detached, `e` edits settings, `left`/`right`/`z` fold a main task (`tasks.collapsed`, schema v2). Sidebar subtask lines are indented with U+2800 because herdr strips leading spaces, and start with a dot (filled when that subtask's Claude is running). There are no dates: only active tasks are stored.

| File | Contents |
|------|----------|
| `src/task.py` | `Task` dataclass (main task or subtask, `done_at`, `progress()`) |
| `src/db.py` | `Store`: SQLite (`tasks`, `trash` tables, `PRAGMA user_version` migrations), `TrashEntry` |
| `src/flows.py` | All behaviour: add/edit/open/complete/delete/startup; every mutation ends in a sync |
| `src/sessions.py` | Trash bin: move Claude transcripts in and out, purge after 30 days |
| `src/context.py` | `build_context` (goal, initial context, subtask part, checklist, AGENTS.md rules), `ensure_agents_md` |
| `src/sync.py` | Store -> herdr: workspace per main task, sidebar tokens, sidebar config block |
| `src/launcher.py` | herdr CLI wrapper: workspaces, tabs, agents, metadata, open/close rows |
| `src/import_json.py` | One-time import of the old JSON list |
| `src/popup.py` | `MenuApp` (todo cards + Trash view), `TaskRow`, `TaskForm` (settings) |
| `src/todo.py` | CLI entry used by the plugin manifest |

Plugin wiring (`herdr-plugin.toml`): `[[startup]]` runs `todo startup` (import once, purge expired trash, sync all); `[[events]]` on `pane.agent_status_changed` runs `todo event` (resync status lines) and on `tab.focused` runs `todo focus` (build the todo's tabs, start the focused tab's Claude; herdr also fires it when a workspace is clicked in the sidebar); actions `menu` / `add` (and `open`, an alias) open the popup panes with the invoking workspace passed as `TODO_TUI_WORKSPACE`. Keys are bound in the user's `~/.config/herdr/config.toml` (`prefix+t` menu, `prefix+a` add). Manifest edits need `herdr plugin link` again; code edits are live.

## Rules worth knowing before editing

- **Tasks.** A main task owns folders (first folder is the workspace cwd; default `~/TodoList/<slug>`), an agent kind (only `claude` today) and a session. A subtask has its own session as a tab in the parent's workspace and works in the parent's folders. Workspaces are found by label, so two main tasks with the same title share one; title edits rename the workspace.
- **Agents are named `todo-<task id>`.** herdr reserves the name while Claude runs, so `herdr agent get todo-<id>` answers "is this task live, and in which tab".
- **Tabs.** `flows.layout` gives the main task the tab labelled with its title (renaming the workspace's first tab if needed) and each open subtask a tab labelled with its title, found by label. `flows.start_in_tab` starts Claude in a tab's first pane under a per-task `flock` (`~/.cache/todo-tui/locks/`), since the menu and the focus hook can race.
- **Sessions are pre-bound.** First open mints a uuid and starts Claude with `--session-id`; later opens use `--resume`. Context goes in via `--append-system-prompt-file` (`~/.cache/todo-tui/context/<task id>.md`, rewritten on every open): herdr refuses agent arguments containing line breaks.
- **Done means trash.** `done_at` set = in the task trash: `list_tasks` and `get` leave done tasks out of the list (`get(..., include_done_subtasks=True)` for all). A subtask: tab closes, session trashed. A main task: workspace closes, it and its open subtasks get one shared microsecond `done_at` (so `restore` brings back exactly those), sessions trashed. `list_done` is the Trash view; `purge_expired_tasks` deletes rows done 30+ days ago. Nothing happens while any Claude there is `working` or `blocked`.
- **Trash.** `sessions.trash_session` moves `<id>.jsonl` and `<id>/` from every `~/.claude/projects/*` dir into `~/.local/share/todo-tui/trash/<id>/`. A trashed session id put on a new task is restored on save, and `--resume` from the new folder continues it there. `purge_expired` runs at startup (30 days).
- **AGENTS.md.** Created in the main task's folder on first open; each session keeps its own section. When asked about subtasks or their state inside a launched session, answer from the injected `# Goal:` / `## Subtasks` prompt, not from todo-tui's database.
- **herdr quirks.** Error replies arrive on stderr as JSON with a `code`; some commands (`pane run`) print nothing on success; plugin commands run with herdr's environment, whose `PATH` may lack `~/.local/bin`, so `launcher.herdr_binary()` prefers `HERDR_BIN_PATH`. `herdr config check` exits 0 even on errors: read its output. Failures of plugin commands show in `herdr plugin log list`.
