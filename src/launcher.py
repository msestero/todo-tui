"""Open todo rows as Claude sessions in herdr (https://herdr.dev).

Layout: one herdr workspace per parent todo (labelled with the parent's text),
one tab per row inside it (the parent's own session and each subtask's). Each
tab has `claude` on the left and one shell per folder stacked on the right.

Every row's Claude runs as a herdr agent named `todo-<row id>`. herdr keeps that
name reserved while Claude runs and frees it when Claude exits, so `agent get`
is a reliable "is this row's session live, and where?" lookup even when two
todos share the same text.

Public surface:
- `Target` - where a row lives in herdr (workspace label, tab label, agent name).
- `open_row(target, folders, claude_args)` - focus the row's live tab, or build
  a new one and start Claude in it.
- `close_row(target)` / `close_workspace(label)` - tidy up finished work, unless
  Claude is still busy there.
- `claude_args(...)` / `write_context(...)` - build what Claude is started with.

All herdr calls go through `_herdr`, which tests replace with a fake.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

# Statuses where closing the tab would throw away work or an unanswered question.
BUSY_STATUSES = frozenset({"working", "blocked"})

# How long `agent start` may wait for Claude to be ready (herdr's own default).
AGENT_START_TIMEOUT_MS = 30_000

_TERMINAL_CANDIDATES = [
    "alacritty",
    "kitty",
    "wezterm",
    "foot",
    "ghostty",
    "gnome-terminal",
    "konsole",
    "xterm",
]


class HerdrError(RuntimeError):
    """A herdr command failed. `code` is herdr's error code when it gave one."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Target:
    workspace_label: str
    tab_label: str
    agent_name: str


@dataclass(frozen=True)
class LiveAgent:
    status: str
    workspace_id: str
    tab_id: str


# ---------------------------------------------------------------- low-level herdr


def _herdr(*args: str, timeout: float = 15) -> dict:
    """Run `herdr <args>` and return the `result` object of its JSON reply."""
    binary = herdr_binary()
    try:
        proc = subprocess.run([binary, *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise HerdrError(f"herdr not found (tried {binary!r})") from e
    except subprocess.TimeoutExpired as e:
        raise HerdrError(f"herdr {args[0]} {args[1]} timed out") from e
    return _parse_reply(proc.stdout, proc.stderr, proc.returncode)


def herdr_binary() -> str:
    """herdr passes its own path to plugin commands as HERDR_BIN_PATH; herdr's
    environment may not have ~/.local/bin on PATH, so prefer that."""
    return os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr") or "herdr"


def _parse_reply(stdout: str, stderr: str, returncode: int) -> dict:
    """herdr prints successful replies on stdout and error replies on stderr,
    both as one JSON object. Some commands (e.g. `pane run`) print nothing on
    success."""
    if returncode == 0 and not stdout.strip() and not stderr.strip():
        return {}
    reply = None
    for stream in (stdout, stderr):
        try:
            reply = json.loads(stream)
            break
        except json.JSONDecodeError:
            continue
    if not isinstance(reply, dict):
        detail = (stderr or stdout).strip() or f"exit code {returncode}"
        raise HerdrError(f"herdr failed: {detail}")
    if "error" in reply:
        err = reply["error"]
        raise HerdrError(err.get("message", "unknown herdr error"), err.get("code"))
    return reply.get("result", {})


# ---------------------------------------------------------------- lookups


def server_running() -> bool:
    try:
        _herdr("workspace", "list")
    except HerdrError:
        return False
    return True


def find_workspace(label: str) -> str | None:
    for ws in _herdr("workspace", "list").get("workspaces", []):
        if ws.get("label") == label:
            return ws["workspace_id"]
    return None


def find_tab(workspace_id: str, label: str) -> str | None:
    for tab in _herdr("tab", "list", "--workspace", workspace_id).get("tabs", []):
        if tab.get("label") == label:
            return tab["tab_id"]
    return None


def find_agent(name: str) -> LiveAgent | None:
    try:
        agent = _herdr("agent", "get", name)["agent"]
    except HerdrError as e:
        if e.code == "agent_not_found":
            return None
        raise
    return LiveAgent(agent["agent_status"], agent["workspace_id"], agent["tab_id"])


def agents_in_workspace(workspace_id: str) -> list[dict]:
    agents = _herdr("agent", "list").get("agents", [])
    return [a for a in agents if a.get("workspace_id") == workspace_id]


def focus(workspace_id: str, tab_id: str) -> None:
    _herdr("workspace", "focus", workspace_id)
    _herdr("tab", "focus", tab_id)


def list_tabs(workspace_id: str) -> list[dict]:
    """The workspace's tabs, in order: dicts with tab_id, label, focused."""
    return _herdr("tab", "list", "--workspace", workspace_id).get("tabs", [])


def root_pane(workspace_id: str, tab_id: str) -> str | None:
    """A tab's first pane (where its Claude runs), or None."""
    for pane in _herdr("pane", "list", "--workspace", workspace_id).get("panes", []):
        if pane.get("tab_id") == tab_id:
            return pane["pane_id"]
    return None


def create_task_tab(workspace_id: str, label: str, folders: list[str]) -> tuple[str, str]:
    """A new unfocused tab for a task: its first pane (left, for Claude) plus a
    shell per folder on the right. Returns (tab id, first pane id)."""
    created = _herdr(
        "tab", "create", "--workspace", workspace_id, "--cwd", folders[0],
        "--label", label, "--no-focus",
    )  # fmt: skip
    pane = created["root_pane"]["pane_id"]
    _stack_folder_panes(pane, folders)
    return created["tab"]["tab_id"], pane


def rename_tab(tab_id: str, label: str) -> None:
    _herdr("tab", "rename", tab_id, label)


def start_agent(agent_name: str, pane: str, claude_args: list[str]) -> str:
    """Start Claude as herdr agent `agent_name` in `pane`. Returns "ready",
    "waiting" (stopped at a startup question) or "switched" (the name is
    already taken: another start won the race)."""
    try:
        return _start_claude(agent_name, pane, claude_args)
    except HerdrError as e:
        if e.code == "agent_name_taken":
            return "switched"
        raise


def list_agents() -> list[dict]:
    """Every live agent herdr knows about (one call, for status lookups)."""
    return _herdr("agent", "list").get("agents", [])


# ---------------------------------------------------------------- workspaces / metadata


def create_workspace(label: str, cwd: str, focus: bool = False) -> str:
    """Create a workspace labelled `label` (its first tab gets the same label).
    Returns the workspace id."""
    created = _herdr(
        "workspace", "create", "--cwd", cwd, "--label", label,
        "--focus" if focus else "--no-focus",
    )  # fmt: skip
    tab = created["tab"]
    if tab.get("label") != label:
        _herdr("tab", "rename", tab["tab_id"], label)
    return created["workspace"]["workspace_id"]


def rename_workspace(workspace_id: str, label: str) -> None:
    _herdr("workspace", "rename", workspace_id, label)


def report_workspace_metadata(
    workspace_id: str,
    set_tokens: dict[str, str],
    clear_tokens: list[str] | tuple[str, ...] = (),
    source: str = "todo-tui",
) -> None:
    """Set and clear `$name` sidebar tokens on a workspace in one call.
    Values are display-only text; herdr caps them at 80 characters."""
    if not set_tokens and not clear_tokens:
        return
    args = ["workspace", "report-metadata", workspace_id, "--source", source]
    for name, value in set_tokens.items():
        args += ["--token", f"{name}={value}"]
    for name in clear_tokens:
        args += ["--clear-token", name]
    _herdr(*args)


# ---------------------------------------------------------------- open


def open_row(target: Target, folders: list[str], claude_args: list[str]) -> str:
    """Show this row's Claude session in herdr. Returns what happened:

    - "switched": Claude was already running for this row; its tab is focused.
    - "ready": a new tab was built and Claude is ready for input.
    - "waiting": a new tab was built, but Claude stopped at a startup question
      (e.g. "Trust this folder?") that needs an answer in the tab.
    """
    if not folders:
        raise ValueError("open_row requires at least one folder")
    ensure_server()

    live = find_agent(target.agent_name)
    if live is not None:
        focus(live.workspace_id, live.tab_id)
        return "switched"

    claude_pane = _create_tab(target, folders[0])
    _stack_folder_panes(claude_pane, folders)
    return _start_claude(target.agent_name, claude_pane, claude_args)


def _create_tab(target: Target, cwd: str) -> str:
    """Create the row's tab (and the parent's workspace if needed), focused.
    Returns the id of the tab's first pane, where Claude will run."""
    workspace_id = find_workspace(target.workspace_label)
    if workspace_id is None:
        created = _herdr(
            "workspace", "create", "--cwd", cwd,
            "--label", target.workspace_label, "--focus",
        )  # fmt: skip
        tab_id = created["tab"]["tab_id"]
        if created["tab"].get("label") != target.tab_label:
            _herdr("tab", "rename", tab_id, target.tab_label)
        return created["root_pane"]["pane_id"]
    created = _herdr(
        "tab", "create", "--workspace", workspace_id, "--cwd", cwd,
        "--label", target.tab_label, "--focus",
    )  # fmt: skip
    return created["root_pane"]["pane_id"]


def _stack_folder_panes(claude_pane: str, folders: list[str]) -> None:
    """Right column: a shell in the first folder, then one per extra folder below."""
    anchor = _split(claude_pane, "right", folders[0], ratio="0.5")
    for folder in folders[1:]:
        anchor = _split(anchor, "down", folder)


def _split(pane: str, direction: str, cwd: str, ratio: str | None = None) -> str:
    args = ["pane", "split", pane, "--direction", direction, "--cwd", cwd, "--no-focus"]
    if ratio is not None:
        args += ["--ratio", ratio]
    return _herdr(*args)["pane"]["pane_id"]


def _start_claude(agent_name: str, pane: str, claude_args: list[str]) -> str:
    try:
        _herdr(
            "agent", "start", agent_name, "--kind", "claude", "--pane", pane,
            "--timeout", str(AGENT_START_TIMEOUT_MS), "--", *claude_args,
            timeout=AGENT_START_TIMEOUT_MS / 1000 + 10,
        )  # fmt: skip
    except HerdrError as e:
        if e.code == "agent_not_ready":
            return "waiting"
        raise
    return "ready"


def claude_args(session_id: str, resume: bool, context_file: Path | None = None) -> list[str]:
    """Arguments for `claude` (after herdr's `--`). The context goes in a file
    because herdr refuses arguments that contain line breaks."""
    args = ["--resume" if resume else "--session-id", session_id]
    if context_file is not None:
        args += ["--append-system-prompt-file", str(context_file)]
    return args


def context_dir() -> Path:
    return cache_dir() / "context"


def cache_dir() -> Path:
    """todo-tui's cache folder (context files, start locks)."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "todo-tui"


def write_context(row_id: str, text: str) -> Path:
    """Write a row's Claude context to its own file, replacing any older one."""
    path = context_dir() / f"{row_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


# ---------------------------------------------------------------- close


def close_row(target: Target) -> str:
    """Close a finished row's tab. Returns "closed", "busy" (Claude is still
    working or waiting on a question, so the tab stays), or "absent"."""
    live = find_agent(target.agent_name)
    if live is not None:
        if live.status in BUSY_STATUSES:
            return "busy"
        _herdr("tab", "close", live.tab_id)
        return "closed"
    workspace_id = find_workspace(target.workspace_label)
    if workspace_id is None:
        return "absent"
    tab_id = find_tab(workspace_id, target.tab_label)
    if tab_id is None:
        return "absent"
    _herdr("tab", "close", tab_id)
    return "closed"


def close_workspace(label: str) -> str:
    """Close a finished parent's workspace, unless any Claude in it is busy.
    Returns "closed", "busy" or "absent"."""
    workspace_id = find_workspace(label)
    if workspace_id is None:
        return "absent"
    if any(a.get("agent_status") in BUSY_STATUSES for a in agents_in_workspace(workspace_id)):
        return "busy"
    _herdr("workspace", "close", workspace_id)
    return "closed"


# ---------------------------------------------------------------- server / terminal


def ensure_server(wait_seconds: float = 8.0) -> None:
    """If herdr isn't running, open a terminal running it and wait for it."""
    if server_running():
        return
    _spawn_terminal(["herdr"])
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        time.sleep(0.25)
        if server_running():
            return
    raise HerdrError("herdr did not start; open it with `herdr` and try again")


def _find_terminal() -> str | None:
    env = os.environ.get("TERMINAL")
    if env and shutil.which(env):
        return env
    for candidate in _TERMINAL_CANDIDATES:
        if shutil.which(candidate):
            return candidate
    return None


def _spawn_terminal(command: list[str]) -> None:
    term = _find_terminal()
    if term is None:
        raise HerdrError("No terminal emulator found. Set $TERMINAL.")
    flag = "--" if os.path.basename(term) == "gnome-terminal" else "-e"
    subprocess.Popen([term, flag, *command], start_new_session=True)


# ---------------------------------------------------------------- open from the menu


def open_detached(task_id: str) -> None:
    """Run `todo open <task id>` in the background, so the menu popup can
    close first (focusing a tab under an open popup leaves the popup on top)."""
    if not task_id.replace("-", "").isalnum():
        raise ValueError(f"bad task id {task_id!r}")
    todo = Path(__file__).resolve().parent.parent / "todo"
    subprocess.Popen(
        [str(todo), "open", task_id],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
