"""Tests for launcher.py against a fake herdr.

`launcher._herdr` is replaced by `FakeHerdr`, which records every command and
answers from a small model of herdr's state (workspaces, tabs, live agents).
The real herdr behaviour these mirror was checked by hand against herdr 0.9.5.
"""

from __future__ import annotations

import pytest

import launcher
from launcher import HerdrError, Target

TARGET = Target("Todo TUI", "Fix navigation", "todo-abc")


class FakeHerdr:
    def __init__(self, *, running=True, workspaces=(), tabs=(), agents=(), start_error=None):
        self.running = running
        self.workspaces = list(workspaces)  # [{"workspace_id", "label"}]
        self.tabs = list(tabs)  # [{"tab_id", "workspace_id", "label"}]
        self.agents = {a["name"]: a for a in agents}
        self.start_error = start_error
        self.calls: list[tuple[str, ...]] = []
        self._pane = 0

    def _new_pane(self) -> str:
        self._pane += 1
        return f"p{self._pane}"

    def __call__(self, *args: str, timeout: float = 15) -> dict:
        self.calls.append(args)
        if not self.running:
            raise HerdrError("connection refused")
        group, cmd = args[0], args[1]
        if (group, cmd) == ("workspace", "list"):
            return {"workspaces": self.workspaces}
        if (group, cmd) == ("tab", "list"):
            ws = args[args.index("--workspace") + 1]
            return {"tabs": [t for t in self.tabs if t["workspace_id"] == ws]}
        if (group, cmd) == ("agent", "get"):
            if args[2] not in self.agents:
                raise HerdrError("not found", "agent_not_found")
            return {"agent": self.agents[args[2]]}
        if (group, cmd) == ("agent", "list"):
            return {"agents": list(self.agents.values())}
        if (group, cmd) == ("workspace", "create"):
            label = args[args.index("--label") + 1]
            ws = f"w{len(self.workspaces) + 1}"
            self.workspaces.append({"workspace_id": ws, "label": label})
            return {
                "workspace": {"workspace_id": ws, "label": label},
                "tab": {"tab_id": f"{ws}:t1", "label": "1"},
                "root_pane": {"pane_id": self._new_pane()},
            }
        if (group, cmd) == ("tab", "create"):
            return {"tab": {"tab_id": "tnew"}, "root_pane": {"pane_id": self._new_pane()}}
        if (group, cmd) == ("pane", "split"):
            return {"pane": {"pane_id": self._new_pane()}}
        if (group, cmd) == ("agent", "start") and self.start_error:
            raise self.start_error
        return {}

    def ran(self, *prefix: str) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[: len(prefix)] == prefix]


@pytest.fixture
def fake(monkeypatch):
    def install(**kwargs) -> FakeHerdr:
        f = FakeHerdr(**kwargs)
        monkeypatch.setattr(launcher, "_herdr", f)
        return f

    return install


def _agent(status="idle", ws="w1", tab="w1:t2", name="todo-abc"):
    return {"name": name, "agent_status": status, "workspace_id": ws, "tab_id": tab}


# ---------------------------------------------------------------- reply parsing


def test_parse_reply_returns_result():
    assert launcher._parse_reply('{"result": {"a": 1}}', "", 0) == {"a": 1}


def test_parse_reply_raises_with_herdr_error_code():
    with pytest.raises(HerdrError) as err:
        launcher._parse_reply('{"error": {"code": "agent_not_ready", "message": "blocked"}}', "", 1)
    assert err.value.code == "agent_not_ready"
    assert "blocked" in str(err.value)


def test_parse_reply_reads_error_json_from_stderr():
    """Regression: herdr sends error replies to stderr, and callers rely on
    the code (e.g. agent_not_found means "no live session for this row")."""
    stderr = '{"error":{"code":"agent_not_found","message":"agent target x not found"}}'
    with pytest.raises(HerdrError) as err:
        launcher._parse_reply("", stderr, 1)
    assert err.value.code == "agent_not_found"


def test_parse_reply_accepts_silent_success():
    """Regression: `herdr pane run` succeeds with no output at all."""
    assert launcher._parse_reply("", "", 0) == {}


def test_parse_reply_raises_on_non_json_output():
    with pytest.raises(HerdrError, match="socket missing"):
        launcher._parse_reply("", "socket missing", 1)


def test_herdr_binary_prefers_path_herdr_gives_plugins(monkeypatch):
    """Regression: plugin commands run with herdr's environment, whose PATH may
    lack ~/.local/bin, so `herdr` alone was not found."""
    monkeypatch.setenv("HERDR_BIN_PATH", "/opt/herdr/bin/herdr")
    assert launcher.herdr_binary() == "/opt/herdr/bin/herdr"


def test_herdr_runs_the_resolved_binary(monkeypatch):
    """The command _herdr actually runs must be herdr_binary(), not a bare name."""
    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return launcher.subprocess.CompletedProcess(argv, 0, '{"result": {}}', "")

    monkeypatch.setenv("HERDR_BIN_PATH", "/opt/herdr/bin/herdr")
    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    launcher._herdr("workspace", "list")
    assert seen == [["/opt/herdr/bin/herdr", "workspace", "list"]]


def test_herdr_binary_falls_back_to_path(monkeypatch):
    monkeypatch.delenv("HERDR_BIN_PATH", raising=False)
    monkeypatch.setattr(launcher.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert launcher.herdr_binary() == "/usr/bin/herdr"


# ---------------------------------------------------------------- claude args / context


def test_claude_args_fresh_session_binds_id():
    assert launcher.claude_args("uuid-1", resume=False) == ["--session-id", "uuid-1"]


def test_claude_args_resume():
    assert launcher.claude_args("uuid-1", resume=True) == ["--resume", "uuid-1"]


def test_claude_args_passes_context_as_file(tmp_path):
    """herdr rejects arguments containing line breaks, so the multi-line
    context must travel as a file, on fresh launches and resumes alike."""
    ctx = tmp_path / "ctx.md"
    for resume in (False, True):
        args = launcher.claude_args("x", resume=resume, context_file=ctx)
        assert args[-2:] == ["--append-system-prompt-file", str(ctx)]
        assert not any("\n" in a for a in args)


def test_write_context_uses_cache_dir_and_overwrites(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    first = launcher.write_context("row1", "# Task: one\n- [ ] a")
    second = launcher.write_context("row1", "# Task: two")
    assert first == second == tmp_path / "todo-tui" / "context" / "row1.md"
    assert second.read_text() == "# Task: two"


# ---------------------------------------------------------------- open_row


def test_open_row_focuses_live_session_instead_of_duplicating(fake):
    f = fake(agents=[_agent(ws="w4", tab="w4:t3")])
    assert launcher.open_row(TARGET, ["/a"], ["--resume", "x"]) == "switched"
    assert f.ran("workspace", "focus") == [("workspace", "focus", "w4")]
    assert f.ran("tab", "focus") == [("tab", "focus", "w4:t3")]
    assert not f.ran("agent", "start")
    assert not f.ran("tab", "create")


def test_open_row_creates_workspace_named_after_parent(fake):
    f = fake()
    assert launcher.open_row(TARGET, ["/a"], ["--session-id", "x"]) == "ready"
    (create,) = f.ran("workspace", "create")
    assert create[create.index("--label") + 1] == "Todo TUI"
    assert create[create.index("--cwd") + 1] == "/a"
    # The workspace's first tab is renamed to the row's label.
    assert f.ran("tab", "rename") == [("tab", "rename", "w1:t1", "Fix navigation")]


def test_open_row_adds_tab_to_existing_parent_workspace(fake):
    f = fake(workspaces=[{"workspace_id": "w7", "label": "Todo TUI"}])
    launcher.open_row(TARGET, ["/a"], ["--session-id", "x"])
    assert not f.ran("workspace", "create")
    (create,) = f.ran("tab", "create")
    assert create[create.index("--workspace") + 1] == "w7"
    assert create[create.index("--label") + 1] == "Fix navigation"


def test_open_row_layout_is_claude_left_folders_stacked_right(fake):
    f = fake()
    launcher.open_row(TARGET, ["/a", "/b", "/c"], ["--session-id", "x"])
    splits = f.ran("pane", "split")
    # p1 is the Claude pane; first split goes right of it, the rest stack down.
    assert splits[0][2] == "p1" and "right" in splits[0]
    assert [s[2] for s in splits[1:]] == ["p2", "p3"]
    assert all("down" in s for s in splits[1:])
    assert [s[s.index("--cwd") + 1] for s in splits] == ["/a", "/b", "/c"]
    assert all("--no-focus" in s for s in splits)


def test_open_row_starts_claude_agent_in_first_pane(fake):
    f = fake()
    launcher.open_row(TARGET, ["/a"], ["--session-id", "x"])
    (start,) = f.ran("agent", "start")
    assert start[2] == "todo-abc"
    assert start[start.index("--pane") + 1] == "p1"
    assert start[start.index("--kind") + 1] == "claude"
    assert start[start.index("--") + 1 :] == ("--session-id", "x")


def test_open_row_reports_waiting_when_claude_asks_a_startup_question(fake):
    fake(start_error=HerdrError("blocked during startup", "agent_not_ready"))
    assert launcher.open_row(TARGET, ["/a"], ["--session-id", "x"]) == "waiting"


def test_open_row_raises_other_start_errors(fake):
    fake(start_error=HerdrError("bad", "invalid_agent_argument"))
    with pytest.raises(HerdrError):
        launcher.open_row(TARGET, ["/a"], ["--session-id", "x"])


def test_open_row_requires_a_folder(fake):
    fake()
    with pytest.raises(ValueError):
        launcher.open_row(TARGET, [], [])


def test_ensure_server_starts_herdr_in_a_terminal_when_not_running(fake, monkeypatch):
    f = fake(running=False)
    spawned: list[list[str]] = []

    def spawn(cmd):
        spawned.append(cmd)
        f.running = True

    monkeypatch.setattr(launcher, "_spawn_terminal", spawn)
    monkeypatch.setattr(launcher.time, "sleep", lambda s: None)
    launcher.ensure_server()
    assert spawned == [["herdr"]]


def test_ensure_server_gives_up_if_herdr_never_starts(fake, monkeypatch):
    fake(running=False)
    monkeypatch.setattr(launcher, "_spawn_terminal", lambda cmd: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda s: None)
    with pytest.raises(HerdrError, match="did not start"):
        launcher.ensure_server(wait_seconds=0)


# ---------------------------------------------------------------- close


def test_close_row_closes_live_idle_session_tab(fake):
    f = fake(agents=[_agent(status="done", tab="w1:t5")])
    assert launcher.close_row(TARGET) == "closed"
    assert f.ran("tab", "close") == [("tab", "close", "w1:t5")]


@pytest.mark.parametrize("status", ["working", "blocked"])
def test_close_row_leaves_busy_claude_alone(fake, status):
    f = fake(agents=[_agent(status=status)])
    assert launcher.close_row(TARGET) == "busy"
    assert not f.ran("tab", "close")


def test_close_row_falls_back_to_tab_label_when_claude_exited(fake):
    f = fake(
        workspaces=[{"workspace_id": "w2", "label": "Todo TUI"}],
        tabs=[{"tab_id": "w2:t4", "workspace_id": "w2", "label": "Fix navigation"}],
    )
    assert launcher.close_row(TARGET) == "closed"
    assert f.ran("tab", "close") == [("tab", "close", "w2:t4")]


def test_close_row_absent_when_nothing_open(fake):
    f = fake()
    assert launcher.close_row(TARGET) == "absent"
    assert not f.ran("tab", "close")


def test_close_workspace_closes_when_all_agents_idle(fake):
    f = fake(
        workspaces=[{"workspace_id": "w2", "label": "Todo TUI"}],
        agents=[_agent(status="idle", ws="w2"), _agent(status="working", ws="w9", name="other")],
    )
    assert launcher.close_workspace("Todo TUI") == "closed"
    assert f.ran("workspace", "close") == [("workspace", "close", "w2")]


def test_close_workspace_keeps_workspace_with_busy_agent(fake):
    f = fake(
        workspaces=[{"workspace_id": "w2", "label": "Todo TUI"}],
        agents=[_agent(status="blocked", ws="w2")],
    )
    assert launcher.close_workspace("Todo TUI") == "busy"
    assert not f.ran("workspace", "close")


def test_close_workspace_absent(fake):
    fake()
    assert launcher.close_workspace("Nope") == "absent"


# ---------------------------------------------------------------- open from the menu


def test_open_detached_runs_todo_open_in_background(monkeypatch):
    seen = {}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            seen["argv"], seen["kwargs"] = argv, kwargs

    monkeypatch.setattr(launcher.subprocess, "Popen", FakePopen)
    launcher.open_detached("abc-123")
    assert seen["argv"][0].endswith("/todo") and seen["argv"][1:] == ["open", "abc-123"]
    assert seen["kwargs"]["start_new_session"] is True


def test_open_detached_rejects_odd_task_ids():
    with pytest.raises(ValueError):
        launcher.open_detached("x; rm -rf /")


def test_start_agent_treats_name_taken_as_switched(monkeypatch):
    def taken(*args, **kwargs):
        raise launcher.HerdrError("taken", "agent_name_taken")

    monkeypatch.setattr(launcher, "_herdr", taken)
    assert launcher.start_agent("todo-1", "p1", ["--session-id", "s"]) == "switched"


def test_root_pane_is_first_pane_of_the_tab(monkeypatch):
    panes = [
        {"pane_id": "w1:p1", "tab_id": "w1:t1"},
        {"pane_id": "w1:p4", "tab_id": "w1:t2"},
        {"pane_id": "w1:p5", "tab_id": "w1:t2"},
    ]
    monkeypatch.setattr(launcher, "_herdr", lambda *a, **k: {"panes": panes})
    assert launcher.root_pane("w1", "w1:t2") == "w1:p4"
    assert launcher.root_pane("w1", "w1:t9") is None


def test_create_task_tab_is_unfocused_and_stacks_folder_panes(monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("tab", "create"):
            return {"tab": {"tab_id": "w1:t2"}, "root_pane": {"pane_id": "w1:p3"}}
        return {"pane": {"pane_id": f"w1:p{len(calls) + 3}"}}

    monkeypatch.setattr(launcher, "_herdr", fake)
    assert launcher.create_task_tab("w1", "Part", ["/a", "/b"]) == ("w1:t2", "w1:p3")
    assert "--no-focus" in calls[0] and calls[0][calls[0].index("--label") + 1] == "Part"
    assert [c[:2] for c in calls[1:]] == [("pane", "split"), ("pane", "split")]
