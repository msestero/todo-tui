"""Tests for src/sync.py: sidebar tokens, herdr sync against a fake herdr, and
the sidebar config block."""

from __future__ import annotations

import tomllib

import pytest

import launcher
import sync
from db import Store
from task import Task


class FakeHerdr:
    def __init__(self, *, workspaces=(), agents=()):
        self.workspaces = [dict(w) for w in workspaces]
        self.agents = list(agents)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str, timeout: float = 15) -> dict:
        self.calls.append(args)
        group, cmd = args[0], args[1]
        if (group, cmd) == ("workspace", "list"):
            return {"workspaces": self.workspaces}
        if (group, cmd) == ("agent", "list"):
            return {"agents": self.agents}
        if (group, cmd) == ("workspace", "create"):
            label = args[args.index("--label") + 1]
            ws = f"w{len(self.workspaces) + 1}"
            self.workspaces.append({"workspace_id": ws, "label": label})
            return {
                "workspace": {"workspace_id": ws, "label": label},
                "tab": {"tab_id": f"{ws}:t1", "label": "1"},
                "root_pane": {"pane_id": f"{ws}:p1"},
            }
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


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "todo.db")
    yield s
    s.close()


@pytest.fixture
def todo_root(tmp_path, monkeypatch):
    root = tmp_path / "TodoList"
    monkeypatch.setattr(sync, "TODO_ROOT", root)
    return root


def _main(title="Main", subs=(), task_id="m1") -> Task:
    main = Task(id=task_id, title=title)
    for i, (sub_title, done) in enumerate(subs):
        main.subtasks.append(
            Task(id=f"s{i}", title=sub_title, parent_id=task_id, done_at="t" if done else None)
        )
    return main


def _tokens_of(call: tuple[str, ...]) -> tuple[dict[str, str], list[str]]:
    sets, clears = {}, []
    for i, arg in enumerate(call):
        if arg == "--token":
            name, _, value = call[i + 1].partition("=")
            sets[name] = value
        elif arg == "--clear-token":
            clears.append(call[i + 1])
    return sets, clears


# ---------------------------------------------------------------- sidebar_tokens


def test_tokens_always_cover_every_key():
    assert set(sync.sidebar_tokens(_main(), {})) == set(sync.ALL_TOKENS)
    assert len(sync.SUB_TOKENS) == sync.MAX_SUB_LINES == 15


def test_no_subtasks_means_empty_progress_and_lines():
    tokens = sync.sidebar_tokens(_main(), {})
    assert all(v == "" for v in tokens.values())


def test_progress_counts_open_subtasks_and_lines_show_dots():
    tokens = sync.sidebar_tokens(_main(subs=[("first", False), ("second", False)]), {})
    ind, idle = sync.SUB_INDENT, sync.IDLE_DOT
    assert tokens["progress"] == "2 open"
    assert tokens["s1"] == f"{ind}{idle} first"
    assert tokens["s2"] == f"{ind}{idle} second"
    assert tokens["s3"] == ""


def test_running_subtask_gets_live_dot_and_busy_status():
    main = _main(subs=[("a", False), ("b", False), ("c", False), ("d", False)])
    status = {"todo-s0": "working", "todo-s1": "blocked", "todo-s2": "idle"}
    tokens = sync.sidebar_tokens(main, status)
    ind, live, idle = sync.SUB_INDENT, sync.LIVE_DOT, sync.IDLE_DOT
    assert tokens["s1"] == f"{ind}{live} a · working"
    assert tokens["s2"] == f"{ind}{live} b · blocked"
    assert tokens["s3"] == f"{ind}{live} c"
    assert tokens["s4"] == f"{ind}{idle} d"


def test_main_task_status_goes_on_progress():
    assert sync.sidebar_tokens(_main(subs=[("a", False)]), {"todo-m1": "blocked"})["progress"] == (
        "1 open · blocked"
    )
    assert sync.sidebar_tokens(_main(), {"todo-m1": "working"})["progress"] == "working"
    assert sync.sidebar_tokens(_main(), {"todo-m1": "done"})["progress"] == ""


def test_overflow_collapses_into_more_line():
    main = _main(subs=[(f"sub {i}", False) for i in range(20)])
    tokens = sync.sidebar_tokens(main, {})
    assert tokens["s14"] == f"{sync.SUB_INDENT}{sync.IDLE_DOT} sub 13"
    assert tokens["s15"] == f"{sync.SUB_INDENT}+6 more"
    assert tokens["progress"] == "20 open"


def test_exactly_fifteen_subtasks_all_shown():
    main = _main(subs=[(f"sub {i}", False) for i in range(15)])
    assert sync.sidebar_tokens(main, {})["s15"] == f"{sync.SUB_INDENT}{sync.IDLE_DOT} sub 14"


def test_subtask_lines_have_no_checkboxes_and_a_non_whitespace_indent():
    """herdr strips leading whitespace, so the indent must not be whitespace."""
    tokens = sync.sidebar_tokens(_main(subs=[("a", False), ("b", False)]), {})
    for line in (tokens["s1"], tokens["s2"]):
        assert "[x]" not in line and "[ ]" not in line
        assert line.startswith(sync.SUB_INDENT) and line.strip() == line
    assert not sync.SUB_INDENT.isspace()


def test_long_values_are_clipped_to_herdr_cap():
    tokens = sync.sidebar_tokens(_main(subs=[("x" * 200, False)]), {})
    assert len(tokens["s1"]) == sync.MAX_VALUE_LEN
    assert tokens["s1"].endswith("...")


# ---------------------------------------------------------------- folders


def test_slug():
    assert sync.slug("Fix the Nav-bar!  Now") == "fix-the-nav-bar-now"
    assert sync.slug("!!!") == "task"


def test_task_folder_prefers_first_folder(tmp_path):
    assert sync.task_folder(Task(id="a", title="A", folders=[str(tmp_path), "/x"])) == tmp_path
    assert sync.task_folder(Task(id="a", title="A", folders=["~/p"])).is_absolute()


def test_task_folder_defaults_under_todo_root(todo_root):
    assert sync.task_folder(Task(id="a", title="My Task")) == todo_root / "my-task"


def test_ensure_folder_creates_and_saves_default(store, todo_root):
    main = store.add_task("New thing")
    folder = sync.ensure_folder(store, main)
    assert folder == todo_root / "new-thing" and folder.is_dir()
    assert store.get(main.id).folders == [str(folder)]


def test_ensure_folder_rejects_missing_configured_folder(store, tmp_path):
    main = store.add_task("A", folders=[str(tmp_path / "gone")])
    with pytest.raises(sync.SyncError, match="does not exist"):
        sync.ensure_folder(store, main)
    assert not (tmp_path / "gone").exists()


# ---------------------------------------------------------------- sync_task / sync_all


def test_sync_task_creates_workspace_in_folder_and_reports(store, todo_root, fake):
    f = fake()
    main = store.add_task("Write report")
    store.add_task("outline", parent_id=main.id)
    finished = store.add_task("draft", parent_id=main.id)
    store.set_done(finished.id, True)  # in the trash: not shown
    main = store.get(main.id)
    ws = sync.sync_task(store, main)
    (create,) = f.ran("workspace", "create")
    assert create[create.index("--label") + 1] == "Write report"
    assert create[create.index("--cwd") + 1] == str(todo_root / "write-report")
    assert "--no-focus" in create
    (report,) = f.ran("workspace", "report-metadata")
    assert report[2] == ws
    assert report[report.index("--source") + 1] == "todo-tui"
    sets, clears = _tokens_of(report)
    assert sets == {"progress": "1 open", "s1": f"{sync.SUB_INDENT}{sync.IDLE_DOT} outline"}
    assert set(clears) == set(sync.SUB_TOKENS[1:])


def test_sync_task_reuses_existing_workspace(store, todo_root, fake):
    f = fake(workspaces=[{"workspace_id": "w9", "label": "Existing"}])
    main = store.add_task("Existing")
    assert sync.sync_task(store, main) == "w9"
    assert not f.ran("workspace", "create")


def test_sync_all_uses_one_list_call_each_and_collects_errors(store, todo_root, tmp_path, fake):
    f = fake(
        workspaces=[{"workspace_id": "w1", "label": "Old"}],
        agents=[{"name": "todo-x", "agent_status": "working"}],
    )
    store.add_task("Old")
    store.add_task("Fresh")
    store.add_task("Broken", folders=[str(tmp_path / "missing")])
    report = sync.sync_all(store)
    assert report.synced == ["Old", "Fresh"]
    assert report.created == ["Fresh"]
    assert "Broken" in report.errors and not report.ok
    assert len(f.ran("workspace", "list")) == 1
    assert len(f.ran("agent", "list")) == 1
    assert len(f.ran("workspace", "report-metadata")) == 2


def test_sync_never_closes_or_renames(store, todo_root, fake):
    f = fake(workspaces=[{"workspace_id": "w1", "label": "Unrelated"}])
    store.add_task("Mine")
    sync.sync_all(store)
    assert not f.ran("workspace", "close")
    assert not f.ran("workspace", "rename")


def test_rename_task_workspace(fake):
    f = fake(workspaces=[{"workspace_id": "w3", "label": "Old"}])
    assert sync.rename_task_workspace("Old", "New") is True
    assert f.ran("workspace", "rename") == [("workspace", "rename", "w3", "New")]


def test_rename_task_workspace_skips_missing_or_taken(fake):
    f = fake(
        workspaces=[{"workspace_id": "w1", "label": "A"}, {"workspace_id": "w2", "label": "B"}]
    )
    assert sync.rename_task_workspace("Nope", "X") is False
    assert sync.rename_task_workspace("A", "B") is False
    assert sync.rename_task_workspace("A", "A") is False
    assert not f.ran("workspace", "rename")


# ---------------------------------------------------------------- launcher helpers


def test_report_metadata_builds_one_call(fake):
    f = fake()
    launcher.report_workspace_metadata("w1", {"a": "x=y"}, ["b"], source="src")
    assert f.calls == [
        (
            "workspace",
            "report-metadata",
            "w1",
            "--source",
            "src",
            "--token",
            "a=x=y",
            "--clear-token",
            "b",
        )
    ]


def test_report_metadata_noop_when_nothing_to_send(fake):
    f = fake()
    launcher.report_workspace_metadata("w1", {}, [])
    assert f.calls == []


def test_create_workspace_labels_first_tab(fake):
    f = fake()
    ws = launcher.create_workspace("Label", "/c", focus=True)
    assert ws == "w1"
    assert "--focus" in f.ran("workspace", "create")[0]
    assert f.ran("tab", "rename") == [("tab", "rename", "w1:t1", "Label")]


# ---------------------------------------------------------------- sidebar config


def test_sidebar_config_is_valid_toml_with_sixteen_rows():
    parsed = tomllib.loads(sync.sidebar_config_toml())
    rows = parsed["ui"]["sidebar"]["spaces"]["rows"]
    assert len(rows) == 16
    assert rows[0][:2] == ["state_icon", "workspace"]
    assert rows[0][2]["token"] == "$progress"
    assert [r[0]["token"] for r in rows[1:]] == [f"${t}" for t in sync.SUB_TOKENS]
    rules = rows[1][0]["rules"]
    assert rules[0]["contains"] == "blocked" and rules[1]["contains"] == "working"
    assert {"contains": sync.IDLE_DOT, "dim": True} in rules


def test_install_sidebar_config_appends_then_is_idempotent(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('onboarding = false\n\n[[keys.command]]\nkey = "prefix+t"\n')
    assert sync.install_sidebar_config(cfg) is True
    text = cfg.read_text()
    assert text.startswith('onboarding = false\n\n[[keys.command]]\nkey = "prefix+t"\n')
    assert text.count(sync.CONFIG_BEGIN) == 1
    tomllib.loads(text)
    assert sync.install_sidebar_config(cfg) is False


def test_install_sidebar_config_replaces_managed_block(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"a = 1\n{sync.CONFIG_BEGIN}\nold stuff\n{sync.CONFIG_END}\nb = 2\n")
    assert sync.install_sidebar_config(cfg) is True
    text = cfg.read_text()
    assert "old stuff" not in text
    assert text.startswith("a = 1\n") and text.endswith("b = 2\n")
    assert text.count(sync.CONFIG_BEGIN) == 1


def test_install_sidebar_config_creates_missing_file(tmp_path):
    cfg = tmp_path / "herdr" / "config.toml"
    assert sync.install_sidebar_config(cfg) is True
    tomllib.loads(cfg.read_text())


def test_install_sidebar_config_refuses_foreign_spaces_table(tmp_path):
    cfg = tmp_path / "config.toml"
    original = '[ui.sidebar.spaces]\nrows = [["workspace"]]\n'
    cfg.write_text(original)
    with pytest.raises(sync.SyncError):
        sync.install_sidebar_config(cfg)
    assert cfg.read_text() == original


def test_collapsed_main_hides_subtask_lines_and_marks_progress():
    main = _main(subs=[("a", False), ("b", False)])
    main.collapsed = True
    tokens = sync.sidebar_tokens(main, {"todo-m1": "working"})
    assert tokens["progress"] == f"{sync.COLLAPSED_MARK} 2 open · working"
    assert all(tokens[t] == "" for t in sync.SUB_TOKENS)


def test_collapsed_main_without_subtasks_has_no_mark():
    main = _main()
    main.collapsed = True
    assert sync.sidebar_tokens(main, {})["progress"] == ""
