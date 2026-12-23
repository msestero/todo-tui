"""`todo` command line: what herdr's plugin manifest and key bindings run.

    todo [menu]   the todo popup for the current herdr workspace
    todo add      the add-todo form, closing after save
    todo session [TASK_ID]
                  run a task's Claude session (in the session popup; the task
                  id comes from the argument or TODO_TUI_TASK)
    todo startup  herdr startup: import old data, purge expired trash, sync
    todo sync     push the list into herdr's sidebar
    todo event    same as sync; run on herdr events (agent status changes)

The current workspace comes from herdr's plugin context
(HERDR_PLUGIN_CONTEXT_JSON) or the workspace-id variables herdr sets for
plugin and key-binding commands.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from collections.abc import Mapping

import flows
import launcher
from db import Store

USAGE = "usage: todo [menu|add|startup|sync|event|session [TASK_ID]]"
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


def run_session(store: Store, task_id: str, *, execvp=os.execvp, chdir=os.chdir) -> int:
    """Replace this process with the task's Claude session. Runs inside the
    session popup, so on failure it shows the error and waits for a key
    instead of letting the popup vanish."""
    try:
        launch = flows.prepare_session(store, task_id)
    except Exception as e:  # noqa: BLE001 - last stop before the popup closes
        print(f"todo: could not open the session: {e}", file=sys.stderr)
        _wait_for_key()
        return 1
    store.close()
    chdir(launch.cwd)
    execvp(launch.argv[0], launch.argv)
    return 0  # only reached when execvp is replaced in tests


def _wait_for_key() -> None:
    if sys.stdin.isatty():
        with contextlib.suppress(EOFError):
            input("Press enter to close.")


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "menu"
    if command == "session":
        task_id = argv[2] if len(argv) > 2 else os.environ.get("TODO_TUI_TASK", "")
        if not task_id or len(argv) > 3:
            print(USAGE, file=sys.stderr)
            return 2
        return run_session(Store(), task_id)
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
