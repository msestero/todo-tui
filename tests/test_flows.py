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
    """Stands in for the herdr-facing launcher calls flows makes."""

    def __init__(self):
        self.opened: list[tuple] = []
        self.closed_rows: list[launcher.Target] = []
        self.closed_ws: list[str] = []
        self.row_outcome = "closed"
        self.ws_outcome = "closed"
        self.open_outcome = "ready"
        self.contexts: dict[str, str] = {}

    def open_row(self, target, folders, args):
        self.opened.append((target, list(folders), list(args)))
        return self.open_outcome

    def close_row(self, target):
        self.closed_rows.append(target)
        return self.row_outcome

    def close_workspace(self, label):
        self.closed_ws.append(label)
        return self.ws_outcome

    def write_context(self, row_id, text):
        self.contexts[row_id] = text
        return Path(f"/ctx/{row_id}.md")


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
    for name in ("open_row", "close_row", "close_workspace", "write_context"):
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


def test_open_fresh_main_mints_session_and_starts_claude(env):
    main = flows.add_main(env.store, "Main")
    assert flows.open_session(env.store, main.id) == "ready"
    sid = env.store.get(main.id).session_id
    assert sid
    target, folders, args = env.launcher.opened[0]
    assert target == launcher.Target("Main", "Main", f"todo-{main.id}")
    assert folders == [str(env.sync.folder)]
    assert args[:2] == ["--session-id", sid]
    assert args[-2:] == ["--append-system-prompt-file", f"/ctx/{main.id}.md"]
    assert env.context.agents_md == ["Main"]
    assert env.context.built == [("Main", None)]


def test_open_sub_resumes_in_parent_workspace_with_goal(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    flows.open_session(env.store, sub.id)
    target, _, args = env.launcher.opened[0]
    assert target == launcher.Target("Main", "Part", f"todo-{sub.id}")
    assert args[:2] == ["--resume", "s-part"]
    assert env.context.built == [("Main", "Part")]
    assert ("sync_task", "Main") in env.sync.calls


def test_prepare_session_gives_claude_command_in_main_folder(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part")
    launch = flows.prepare_session(env.store, sub.id)
    sid = env.store.get(sub.id).session_id
    assert launch.cwd == str(env.sync.folder)
    assert launch.argv[:3] == ["claude", "--session-id", sid]
    assert launch.argv[-2:] == ["--append-system-prompt-file", f"/ctx/{sub.id}.md"]
    assert env.context.built == [("Main", "Part")]
    assert env.launcher.opened == []  # no herdr tab: the popup runs the command


def test_prepare_session_resumes_and_restores_from_trash(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    env.sessions.trash["s-main"] = {}
    launch = flows.prepare_session(env.store, main.id)
    assert launch.argv[1:3] == ["--resume", "s-main"]
    assert env.sessions.restored == ["s-main"]


def test_open_restores_trashed_session_first(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    env.sessions.trash["s-part"] = {}
    flows.open_session(env.store, sub.id)
    assert env.sessions.restored == ["s-part"]


def test_open_adds_extra_existing_folders(env, tmp_path):
    extra = tmp_path / "extra"
    extra.mkdir()
    main = flows.add_main(env.store, "Main", folders=[str(env.sync.folder), str(extra), "/nope"])
    flows.open_session(env.store, main.id)
    assert env.launcher.opened[0][1] == [str(env.sync.folder), str(extra)]


def test_open_rejects_unsupported_agent(env):
    main = flows.add_main(env.store, "Main")
    env.store.update_task(main.id, agent_kind="codex")
    with pytest.raises(ValueError, match="codex"):
        flows.open_session(env.store, main.id)


# ---------------------------------------------------------------- complete


def test_complete_sub_closes_tab_and_trashes_session(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    flows.add_sub(env.store, main.id, "Other")
    result = flows.complete(env.store, sub.id)
    assert result.closed and "Part" in result.message
    assert env.store.get(sub.id).done
    assert env.sessions.trash["s-part"]["parent_title"] == "Main"
    assert env.launcher.closed_rows == [launcher.Target("Main", "Part", f"todo-{sub.id}")]


def test_complete_sub_refused_while_claude_busy(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    env.launcher.row_outcome = "busy"
    result = flows.complete(env.store, sub.id)
    assert not result.closed and "busy" in result.message
    assert not env.store.get(sub.id).done
    assert "s-part" not in env.sessions.trash


def test_completing_last_sub_completes_main(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    result = flows.complete(env.store, sub.id)
    assert result.closed
    assert env.store.get(main.id) is None
    assert set(env.sessions.trash) == {"s-main", "s-part"}
    assert env.launcher.closed_ws == ["Main"]


def test_last_sub_done_but_main_busy_keeps_main(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    sub = flows.add_sub(env.store, main.id, "Part")
    env.launcher.ws_outcome = "busy"
    result = flows.complete(env.store, sub.id)
    assert env.store.get(sub.id).done
    assert env.store.get(main.id) is not None
    assert "busy" in result.message


def test_complete_main_trashes_all_sessions_and_removes_task(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    flows.add_sub(env.store, main.id, "A", session_id="s-a")
    flows.add_sub(env.store, main.id, "B")
    result = flows.complete(env.store, main.id)
    assert result.closed
    assert env.store.list_tasks() == []
    assert set(env.sessions.trash) == {"s-main", "s-a"}
    assert env.sessions.trash["s-main"]["parent_title"] is None


def test_complete_main_refused_while_busy(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    env.launcher.ws_outcome = "busy"
    result = flows.complete(env.store, main.id)
    assert not result.closed
    assert env.store.get(main.id) is not None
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


def test_uncomplete_sub(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part")
    flows.add_sub(env.store, main.id, "Other")
    flows.complete(env.store, sub.id)
    assert not flows.uncomplete(env.store, sub.id).done
    with pytest.raises(ValueError):
        flows.uncomplete(env.store, main.id)


# ---------------------------------------------------------------- delete


def test_delete_sub_removes_it_and_trashes_session(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part", session_id="s-part")
    result = flows.delete(env.store, sub.id)
    assert result.closed
    assert env.store.get(sub.id) is None
    assert "s-part" in env.sessions.trash


def test_delete_main_like_complete(env):
    main = flows.add_main(env.store, "Main", session_id="s-main")
    result = flows.delete(env.store, main.id)
    assert result.closed and result.message.startswith("Deleted")
    assert env.store.get(main.id) is None


def test_delete_refused_while_busy(env):
    main = flows.add_main(env.store, "Main")
    sub = flows.add_sub(env.store, main.id, "Part")
    env.launcher.row_outcome = "busy"
    assert not flows.delete(env.store, sub.id).closed
    assert env.store.get(sub.id) is not None


# ---------------------------------------------------------------- startup / lookup


def test_startup_imports_purges_and_syncs(env):
    env.import_json.report = "3 tasks"
    env.sessions.purged = ["x", "y"]
    messages = flows.startup(env.store)
    assert any("3 tasks" in m for m in messages)
    assert any("purged 2" in m for m in messages)
    assert env.sync.calls[-1] == ("sync_all",)


def test_startup_reports_sync_failure_instead_of_raising(env):
    env.sync.fail = launcher.HerdrError("no server")
    assert any("sync failed" in m for m in flows.startup(env.store))


def test_current_main_by_workspace_label(env):
    main = flows.add_main(env.store, "Main")
    assert flows.current_main(env.store, "Main").id == main.id
    assert flows.current_main(env.store, "~") is None
    assert flows.current_main(env.store, None) is None
