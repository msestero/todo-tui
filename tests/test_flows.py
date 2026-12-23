"""Tests for flows.py against a real Store and fake sessions/sync/context/launcher.

The sibling modules flows imports lazily (sessions, sync, context,
import_json) are replaced per test through sys.modules, so these tests do not
depend on their real implementations.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

import flows
import launcher
from db import Store, TrashEntry


class FakeSessions(types.ModuleType):
    def __init__(self):
        super().__init__("sessions")
        self.trash: dict[str, dict] = {}
        self.restored: list[str] = []
        self.purged: list[str] = []

    def in_trash(self, store, session_id):
        return session_id in self.trash

    def transcript_exists(self, session_id):
        return session_id not in getattr(self, "missing", set())

    def trash_session(
        self,
        store,
        session_id,
        *,
        task_title,
        parent_title=None,
        folders=(),
        agent_kind="claude",
        now=None,
    ):
        self.trash[session_id] = {
            "task_title": task_title,
            "parent_title": parent_title,
            "folders": list(folders),
        }
        return TrashEntry(session_id, task_title, "now", parent_title=parent_title)

    def restore_session(self, store, session_id):
        self.restored.append(session_id)
        return self.trash.pop(session_id, None) is not None

    def purge_expired(self, store, *, days=30, now=None):
        return list(self.purged)

    def purge_expired_tasks(self, store, *, days=30, now=None):
        return list(getattr(self, "purged_tasks", []))

    def delete_session(self, store, session_id):
        self.deleted = [*getattr(self, "deleted", []), session_id]
        return self.trash.pop(session_id, None) is not None


class FakeSync(types.ModuleType):
    def __init__(self, folder: Path):
        super().__init__("sync")
        self.folder = folder
        self.calls: list[tuple] = []
        self.fail: Exception | None = None

    def sync_all(self, store):
        self.calls.append(("sync_all",))
        if self.fail:
            raise self.fail
        return None

    def sync_task(self, store, main, *, agents=None):
        self.calls.append(("sync_task", main.title))
        return "w1"

    def rename_task_workspace(self, old, new):
        self.calls.append(("rename", old, new))

    def task_folder(self, main):
        return self.folder


class FakeContext(types.ModuleType):
    def __init__(self):
        super().__init__("context")
        self.built: list[tuple] = []
        self.agents_md: list[str] = []

    def build_context(self, main, sub=None):
        self.built.append((main.title, sub.title if sub else None))
        return f"# Goal: {main.title}"

    def ensure_agents_md(self, main):
        self.agents_md.append(main.title)
        return None


class FakeImport(types.ModuleType):
    def __init__(self):
        super().__init__("import_json")
        self.report = None

    def import_legacy(self, store, json_path=None, *, now=None):
        return self.report


class FakeLauncher:
    """Stands in for the herdr-facing launcher calls flows makes. Keeps a
    tiny model of one workspace "w1": its tabs and which agents run where."""

    def __init__(self):
        self.closed_rows: list[launcher.Target] = []
        self.closed_ws: list[str] = []
        self.row_outcome = "closed"
        self.ws_outcome = "closed"
        self.start_outcome = "ready"
        self.contexts: dict[str, str] = {}
        self.tabs: list[dict] = [{"tab_id": "w1:t1", "label": "1"}]
        self.created_tabs: list[tuple[str, list[str]]] = []
        self.renamed: list[tuple[str, str]] = []
        self.focused: list[tuple[str, str]] = []
        self.agents: dict[str, launcher.LiveAgent] = {}
        self.started: list[tuple[str, str, list[str]]] = []
        self.workspace_labels = {"w1": "Main"}

    def close_row(self, target):
        self.closed_rows.append(target)
        return self.row_outcome

    def close_workspace(self, label):
        self.closed_ws.append(label)
        return self.ws_outcome

    def write_context(self, row_id, text):
        self.contexts[row_id] = text
        return Path(f"/ctx/{row_id}.md")

    def ensure_server(self):
        return None

    def list_tabs(self, workspace_id):
        return list(self.tabs)

    def rename_tab(self, tab_id, label):
        self.renamed.append((tab_id, label))
        for tab in self.tabs:
            if tab["tab_id"] == tab_id:
                tab["label"] = label

    def create_task_tab(self, workspace_id, label, folders):
        tab_id = f"w1:t{len(self.tabs) + 1}"
        self.tabs.append({"tab_id": tab_id, "label": label})
        self.created_tabs.append((label, list(folders)))
        return tab_id, f"pane-{tab_id}"

    def root_pane(self, workspace_id, tab_id):
        return f"pane-{tab_id}"

    def focus(self, workspace_id, tab_id):
        self.focused.append((workspace_id, tab_id))

    def find_agent(self, name):
        return self.agents.get(name)

    def start_agent(self, name, pane, args):
        self.started.append((name, pane, list(args)))
        return self.start_outcome

    def _herdr(self, *args, **kwargs):
        if args[:2] == ("workspace", "get"):
            if args[2] not in self.workspace_labels:
                raise launcher.HerdrError("not found", "workspace_not_found")
            return {"workspace": {"label": self.workspace_labels[args[2]]}}
        raise AssertionError(f"unexpected herdr call {args}")

    def tab_of(self, label):
        return next(t["tab_id"] for t in self.tabs if t["label"] == label)


@pytest.fixture
def env(tmp_path, monkeypatch):
    fakes = types.SimpleNamespace(
        sessions=FakeSessions(),
        sync=FakeSync(tmp_path / "task-folder"),
        context=FakeContext(),
        import_json=FakeImport(),
        launcher=FakeLauncher(),
    )
    (tmp_path / "task-folder").mkdir()
    for name in ("sessions", "sync", "context", "import_json"):
        monkeypatch.setitem(sys.modules, name, getattr(fakes, name))
    for name in (
        "close_row", "close_workspace", "write_context", "ensure_server", "list_tabs",
        "rename_tab", "create_task_tab", "root_pane", "focus", "find_agent", "start_agent",
        "_herdr",
    ):  # fmt: skip
        monkeypatch.setattr(launcher, name, getattr(fakes.launcher, name))
    store = Store(tmp_path / "todo.db")
    fakes.store = store
    yield fakes
    store.close()


# ---------------------------------------------------------------- add / edit


def test_add_main_saves_and_syncs(env):
    task = flows.add_main(env.store, "Ship it", initial_context="why", folders=["~/p"])
    got = env.store.get(task.id)
    assert (got.title, got.initial_context, got.folders) == ("Ship it", "why", ["~/p"])
    assert env.sync.calls[-1] == ("sync_all",)


def test_add_with_trashed_session_revives_it(env):
    env.sessions.trash["old-sess"] = {}
    task = flows.add_main(env.store, "Again", session_id=" old-sess ")
    assert env.sessions.restored == ["old-sess"]
    assert env.store.get(task.id).session_id == "old-sess"


def test_add_refuses_session_owned_by_live_task(env):
    flows.add_main(env.store, "Owner", session_id="s1")
    with pytest.raises(ValueError, match="Owner"):
        flows.add_main(env.store, "Thief", session_id="s1")


def test_add_sub_under_main_only(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", initial_context="ctx")
    assert env.store.get(sub.id).parent_id == main.id
    with pytest.raises(ValueError):
        flows.add_sub(env.store, sub.id, "Nested")


def test_sync_failure_after_save_raises_sync_failed(env):
    env.sync.fail = launcher.HerdrError("no server")
    with pytest.raises(flows.SyncFailed):
        flows.add_main(env.store, "Saved anyway")
    assert [t.title for t in env.store.list_tasks()] == ["Saved anyway"]


def test_edit_main_title_renames_workspace(env):
    main = flows.add_main(env.store, "Old")
    flows.edit(env.store, main.id, title="New", initial_context="more")
    assert ("rename", "Old", "New") in env.sync.calls
    assert env.store.get(main.id).initial_context == "more"


def test_edit_sub_title_does_not_rename_workspace(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part")
    flows.edit(env.store, sub.id, title="Part 2")
    assert not [c for c in env.sync.calls if c[0] == "rename"]


def test_edit_keeping_own_session_is_allowed(env):
    main = flows.add_main(env.store, "Main", session_id="s1")
    flows.edit(env.store, main.id, session_id="s1")
    assert env.store.get(main.id).session_id == "s1"


# ---------------------------------------------------------------- open


def test_set_collapsed_from_subtask_folds_parent_and_syncs(env, monkeypatch):
    synced = []
    monkeypatch.setattr(flows, "sync_now", lambda st: synced.append(1))
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part")
    synced.clear()
    assert flows.set_collapsed(env.store, sub.id, True).collapsed
    assert env.store.get(main.id).collapsed
    assert not env.store.get(sub.id).collapsed
    flows.set_collapsed(env.store, main.id, True)  # no change: no sync
    assert synced == [1]


def test_open_fresh_main_uses_first_tab_mints_session_and_starts_claude(env):
    main = flows.add_main(env.store, "Main")
    assert flows.open_session(env.store, main.id) == "ready"
    sid = env.store.get(main.id).session_id
    assert sid
    assert env.launcher.renamed == [("w1:t1", "Main")]  # the workspace's first tab
    assert env.launcher.focused == [("w1", "w1:t1")]
    name, pane, args = env.launcher.started[0]
    assert (name, pane) == (f"todo-{main.id}", "pane-w1:t1")
    assert args[:2] == ["--session-id", sid]
    assert args[-2:] == ["--append-system-prompt-file", f"/ctx/{main.id}.md"]
    assert env.context.agents_md == ["Main"]
    assert env.context.built == [("Main", None)]


def test_open_sub_builds_tabs_and_resumes_in_its_own_tab(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    flows.add_sub(env.store, main.id, "Other")
    flows.open_session(env.store, sub.id)
    assert [t["label"] for t in env.launcher.tabs] == ["Main", "Part", "Other"]
    assert env.launcher.focused == [("w1", env.launcher.tab_of("Part"))]
    name, pane, args = env.launcher.started[0]
    assert name == f"todo-{sub.id}" and pane == f"pane-{env.launcher.tab_of('Part')}"
    assert args[:2] == ["--resume", "s-part"]
    assert env.context.built == [("Main", "Part")]
    assert ("sync_task", "Main") in env.sync.calls


def test_layout_reuses_existing_tabs_by_label(env):
    main = flows.add_main(env.store, "Main")
    flows.add_sub(env.store, main.id, "Part")
    env.launcher.tabs = [{"tab_id": "w1:t1", "label": "Main"}, {"tab_id": "w1:t7", "label": "Part"}]
    tabs = flows.layout(env.store, env.store.get(main.id), "w1")
    assert set(tabs.values()) == {"w1:t1", "w1:t7"}
    assert env.launcher.created_tabs == [] and env.launcher.renamed == []


def test_layout_creates_main_tab_when_every_tab_belongs_to_a_subtask(env):
    main = flows.add_main(env.store, "Main")
    flows.add_sub(env.store, main.id, "Part")
    env.launcher.tabs = [{"tab_id": "w1:t1", "label": "Part"}]
    flows.layout(env.store, env.store.get(main.id), "w1")
    assert [label for label, _ in env.launcher.created_tabs] == ["Main"]


def test_open_running_task_just_switches(env):
    main = flows.add_main(env.store, "Main")
    env.launcher.agents[f"todo-{main.id}"] = launcher.LiveAgent("idle", "w1", "w1:t5")
    assert flows.open_session(env.store, main.id) == "switched"
    assert env.launcher.focused == [("w1", "w1:t5")]
    assert env.launcher.started == []


def test_open_with_a_vanished_conversation_starts_a_new_session(env):
    main = flows.add_main(env.store, "Main", session_id="s-gone")
    env.sessions.missing = {"s-gone"}
    flows.open_session(env.store, main.id)
    new_sid = env.store.get(main.id).session_id
    assert new_sid != "s-gone"
    _, _, args = env.launcher.started[0]
    assert args[:2] == ["--session-id", new_sid]


def test_open_restores_trashed_session_first(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    env.sessions.trash["s-part"] = {}
    flows.open_session(env.store, sub.id)
    assert env.sessions.restored == ["s-part"]


def test_new_tabs_get_extra_existing_folders(env, tmp_path):
    extra = tmp_path / "extra"
    extra.mkdir()
    main = flows.add_main(env.store, "Main", folders=[str(env.sync.folder), str(extra), "/nope"])
    sub = flows.add_sub(env.store, main.id, "Part")
    flows.open_session(env.store, sub.id)
    assert env.launcher.created_tabs == [("Part", [str(env.sync.folder), str(extra)])]


def test_open_rejects_unsupported_agent_and_trashed_tasks(env):
    main = flows.add_main(env.store, "Main")
    env.store.update_task(main.id, agent_kind="codex")
    with pytest.raises(ValueError, match="codex"):
        flows.open_session(env.store, main.id)
    other = flows.add_main(env.store, "Other")
    flows.complete(env.store, other.id)
    with pytest.raises(ValueError, match="trash"):
        flows.open_session(env.store, other.id)


def test_start_lock_held_elsewhere_means_switched(env):
    main = flows.add_main(env.store, "Main")
    with flows._start_lock(main.id) as first:
        assert first
        task = env.store.get(main.id)
        assert flows.start_in_tab(env.store, task, task, "w1", "w1:t1") == "switched"
    assert env.launcher.started == []


# ---------------------------------------------------------------- tab focus hook


def test_tab_focus_on_todo_workspace_starts_that_tabs_task(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part")
    flows.layout(env.store, env.store.get(main.id), "w1")
    outcome = flows.on_tab_focused(env.store, "w1", env.launcher.tab_of("Part"))
    assert outcome == "ready"
    assert [name for name, _, _ in env.launcher.started] == [f"todo-{sub.id}"]
    assert env.launcher.focused == []  # the hook never moves focus


def test_tab_focus_on_running_task_does_nothing(env):
    main = flows.add_main(env.store, "Main")
    env.launcher.agents[f"todo-{main.id}"] = launcher.LiveAgent("idle", "w1", "w1:t1")
    assert flows.on_tab_focused(env.store, "w1", "w1:t1") == "switched"
    assert env.launcher.started == []


def test_tab_focus_outside_todos_is_ignored(env):
    env.launcher.workspace_labels["w2"] = "~"
    flows.add_main(env.store, "Main")
    assert flows.on_tab_focused(env.store, "w2", "w2:t1") is None
    assert flows.on_tab_focused(env.store, "w9", "w9:t1") is None
    assert env.launcher.started == []


def test_tab_focus_on_unrelated_tab_in_todo_workspace_is_ignored(env):
    main = flows.add_main(env.store, "Main")
    env.launcher.tabs = [
        {"tab_id": "w1:t1", "label": "Main"},
        {"tab_id": "w1:t2", "label": "scratch"},
    ]
    assert flows.on_tab_focused(env.store, "w1", "w1:t2") is None
    assert env.launcher.started == []
    del main


# ---------------------------------------------------------------- done / trash / restore


def test_complete_sub_closes_tab_trashes_session_and_leaves_list(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    flows.add_sub(env.store, main.id, "Other")
    result = flows.complete(env.store, sub.id)
    assert result.closed and "Part" in result.message and "trash" in result.message
    assert env.store.get(sub.id).done
    assert [s.title for s in env.store.get(main.id).subtasks] == ["Other"]
    assert env.sessions.trash["s-part"]["parent_title"] == "Main"
    assert env.launcher.closed_rows == [launcher.Target("Main", "Part", f"todo-{sub.id}")]


def test_completing_last_sub_keeps_main(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    sub = flows.add_sub(env.store, main.id, "Part")
    flows.complete(env.store, sub.id)
    assert not env.store.get(main.id).done
    assert env.launcher.closed_ws == []


def test_complete_sub_refused_while_claude_busy(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    env.launcher.row_outcome = "busy"
    result = flows.complete(env.store, sub.id)
    assert not result.closed and "busy" in result.message
    assert not env.store.get(sub.id).done
    assert "s-part" not in env.sessions.trash


def test_complete_main_moves_it_and_open_subs_to_trash_together(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    done_before = flows.add_sub(env.store, main.id, "Early")
    flows.complete(env.store, done_before.id)
    flows.add_sub(env.store, main.id, "A", session_id="s-a")
    flows.add_sub(env.store, main.id, "B")
    result = flows.complete(env.store, main.id)
    assert result.closed
    assert env.store.list_tasks() == []
    assert env.launcher.closed_ws == ["Main"]
    assert set(env.sessions.trash) == {"s-main", "s-a"}
    trash = env.store.list_done()
    assert [(t.title, sorted(s.title for s in t.subtasks)) for t, _ in trash] == [
        ("Main", ["A", "B"]),
        ("Early", []),
    ]


def test_complete_main_refused_while_busy(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    env.launcher.ws_outcome = "busy"
    result = flows.complete(env.store, main.id)
    assert not result.closed
    assert not env.store.get(main.id).done
    assert env.sessions.trash == {}


def test_complete_works_when_herdr_unreachable(env, monkeypatch):
    def boom(*_):
        raise launcher.HerdrError("connection refused")

    monkeypatch.setattr(launcher, "close_workspace", boom)
    main = flows.add_main(env.store, "Main")
    assert flows.complete(env.store, main.id).closed


def test_already_trashed_session_not_trashed_twice(env):
    main = flows.add_main(env.store, "Main")
    flows.add_sub(env.store, main.id, "A", session_id="s-a")
    env.sessions.trash["s-a"] = {"task_title": "earlier"}
    flows.complete(env.store, main.id)
    assert env.sessions.trash["s-a"] == {"task_title": "earlier"}


def test_delete_is_done(env):
    assert flows.delete is flows.complete


def test_restore_sub_back_under_its_main(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part")
    flows.complete(env.store, sub.id)
    assert not flows.restore(env.store, sub.id).done
    assert [s.title for s in env.store.get(main.id).subtasks] == ["Part"]


def test_restore_main_brings_back_subs_finished_with_it_only(env):
    main = flows.add_main(env.store, "Main")
    early = flows.add_sub(env.store, main.id, "Early")
    flows.complete(env.store, early.id)
    env.store.update_task(early.id, done_at="2026-01-01T00:00:00+00:00")
    flows.add_sub(env.store, main.id, "Late")
    flows.complete(env.store, main.id)
    flows.restore(env.store, main.id)
    assert [s.title for s in env.store.get(main.id).subtasks] == ["Late"]
    assert [t.title for t, _ in env.store.list_done()] == ["Early"]


def test_restore_sub_of_trashed_main_restores_the_main(env):
    main = flows.add_main(env.store, "Main")
    early = flows.add_sub(env.store, main.id, "Early")
    flows.complete(env.store, early.id)
    env.store.update_task(early.id, done_at="2026-01-01T00:00:00+00:00")
    flows.complete(env.store, main.id)
    flows.restore(env.store, early.id)
    assert [t.title for t in env.store.list_tasks()] == ["Main"]
    assert [s.title for s in env.store.get(main.id).subtasks] == ["Early"]


def test_delete_forever_removes_task_and_its_sessions(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    flows.add_sub(env.store, main.id, "A", session_id="s-a")
    flows.complete(env.store, main.id)
    flows.delete_forever(env.store, main.id)
    assert env.store.get(main.id) is None
    assert sorted(env.sessions.deleted) == ["s-a", "s-main"]
    other = flows.add_main(env.store, "Open")
    with pytest.raises(ValueError):
        flows.delete_forever(env.store, other.id)


def test_trashed_tasks_session_can_be_claimed_by_a_new_task(env):
    old = flows.add_main(env.store, "Old", session_id="s1")
    flows.complete(env.store, old.id)
    new = flows.add_main(env.store, "New", session_id="s1")
    assert env.store.get(new.id).session_id == "s1"
    assert env.store.get(old.id).session_id is None


# ---------------------------------------------------------------- startup / lookup


def test_startup_imports_purges_and_syncs(env):
    env.import_json.report = "3 tasks"
    env.sessions.purged = ["x", "y"]
    env.sessions.purged_tasks = ["t1"]
    messages = flows.startup(env.store)
    assert any("3 tasks" in m for m in messages)
    assert any("purged 2" in m for m in messages)
    assert any("deleted 1 task" in m for m in messages)
    assert env.sync.calls[-1] == ("sync_all",)


def test_startup_reports_sync_failure_instead_of_raising(env):
    env.sync.fail = launcher.HerdrError("no server")
    assert any("sync failed" in m for m in flows.startup(env.store))


def test_current_main_by_workspace_label(env):
    main = flows.add_main(env.store, "Main")
    assert flows.current_main(env.store, "Main").id == main.id
    assert flows.current_main(env.store, "~") is None
    assert flows.current_main(env.store, None) is None
