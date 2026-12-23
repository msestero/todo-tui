"""`todo` command line: what herdr's plugin manifest and key bindings run.

    todo [menu]   the todo popup for the current herdr workspace
    todo add      the add-todo form, closing after save
    todo open ID  switch to a task's tab and start its Claude (used by the menu)
    todo focus    herdr's tab.focused hook: start the focused task's Claude
    todo startup  herdr startup: import old data, purge expired trash, sync
    todo sync     push the list into herdr's sidebar
    todo event    same as sync; run on herdr events (agent status changes)

The current workspace comes from herdr's plugin context
(HERDR_PLUGIN_CONTEXT_JSON) or the workspace-id variables herdr sets for
plugin and key-binding commands.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping

import flows
import launcher
from db import Store

USAGE = "usage: todo [menu|add|startup|sync|event|focus|open ID]"
WORKSPACE_ID_VARS = ("TODO_TUI_WORKSPACE", "HERDR_ACTIVE_WORKSPACE_ID", "HERDR_WORKSPACE_ID")


def workspace_label(env: Mapping[str, str] | None = None) -> str | None:
    """Label of the herdr workspace this command was run for, if any."""
    env = os.environ if env is None else env
    context = _plugin_context(env)
    nested = context.get("workspace") if isinstance(context.get("workspace"), dict) else {}
    label = context.get("workspace_label") or nested.get("label")
    if label:
        return str(label)
    workspace_id = context.get("workspace_id") or nested.get("workspace_id")
    if not workspace_id:
        workspace_id = next((env[v] for v in WORKSPACE_ID_VARS if env.get(v)), None)
    if not workspace_id:
        return None
    try:
        return launcher._herdr("workspace", "get", str(workspace_id))["workspace"]["label"]
    except (launcher.HerdrError, KeyError):
        return None


def _plugin_context(env: Mapping[str, str]) -> dict:
    raw = env.get("HERDR_PLUGIN_CONTEXT_JSON")
    if not raw:
        return {}
    try:
        context = json.loads(raw)
    except ValueError:
        return {}
    return context if isinstance(context, dict) else {}


def run_focus(store: Store, env: Mapping[str, str] | None = None) -> int:
    """herdr's tab.focused hook: start the focused tab's Claude if it's a task."""
    env = os.environ if env is None else env
    try:
        data = json.loads(env.get("HERDR_PLUGIN_EVENT_JSON") or "{}").get("data") or {}
    except ValueError:
        data = {}
    workspace_id, tab_id = data.get("workspace_id"), data.get("tab_id")
    if not workspace_id or not tab_id:
        return 0
    try:
        outcome = flows.on_tab_focused(store, str(workspace_id), str(tab_id))
    except (launcher.HerdrError, ValueError, KeyError, OSError) as e:
        print(f"todo: focus: {e}", file=sys.stderr)
        return 1
    if outcome:
        print(outcome)
    return 0


def run_open(store: Store, task_id: str) -> int:
    """Open a task's session (run detached by the picker after it closes)."""
    try:
        print(flows.open_session(store, task_id))
    except (launcher.HerdrError, ValueError, KeyError, OSError) as e:
        print(f"todo: open: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "menu"
    if command == "open":
        if len(argv) != 3:
            print(USAGE, file=sys.stderr)
            return 2
        store = Store()
        try:
            return run_open(store, argv[2])
        finally:
            store.close()
    if command == "focus":
        store = Store()
        try:
            return run_focus(store)
        finally:
            store.close()
    if command not in ("menu", "add", "startup", "sync", "event") or len(argv) > 2:
        print(USAGE, file=sys.stderr)
        return 2
    store = Store()
    try:
        if command in ("menu", "add"):
            from popup import MenuApp

            current = flows.current_main(store, workspace_label())
            MenuApp(store, current.id if current else None, start=command).run()
            return 0
        if command == "startup":
            for message in flows.startup(store):
                print(message)
            return 0
        try:
            flows.sync_now(store)
        except flows.SyncFailed as e:
            print(f"todo: herdr sync failed: {e}", file=sys.stderr)
            return 1
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
