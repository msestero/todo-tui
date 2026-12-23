"""Tests for session context and the shared AGENTS.md (src/context.py)."""

from __future__ import annotations

from context import agents_md_path, build_context, ensure_agents_md, session_heading
from task import Task


def _main(folder=None, initial_context="", subs=()):
    main = Task(
        id="m1",
        title="Ship the redesign",
        initial_context=initial_context,
        folders=[str(folder)] if folder is not None else [],
    )
    main.subtasks = list(subs)
    return main


def _sub(id_, title, done=False, initial_context=""):
    return Task(
        id=id_,
        title=title,
        parent_id="m1",
        initial_context=initial_context,
        done_at="2026-12-23T00:00:00+00:00" if done else None,
    )


def test_main_context_has_goal_title(tmp_path):
    text = build_context(_main(tmp_path))
    assert "# Goal: Ship the redesign" in text
    assert "## Your part" not in text


def test_subtask_context_keeps_main_title_as_goal(tmp_path):
    sub = _sub("s1", "Write tests")
    text = build_context(_main(tmp_path, subs=[sub]), sub)
    assert "# Goal: Ship the redesign" in text
    assert "## Your part: Write tests" in text
    assert "in service of the goal" in text


def test_initial_context_present_or_placeholder(tmp_path):
    assert "Use SQLite." in build_context(_main(tmp_path, initial_context="Use SQLite."))
    assert "(none given)" in build_context(_main(tmp_path))


def test_subtask_initial_context_included(tmp_path):
    sub = _sub("s1", "Write tests", initial_context="Cover the trash bin.")
    assert "Cover the trash bin." in build_context(_main(tmp_path, subs=[sub]), sub)


def test_checklist_states_and_this_session_marker(tmp_path):
    a = _sub("s1", "Done one", done=True)
    b = _sub("s2", "Open one")
    text = build_context(_main(tmp_path, subs=[a, b]), b)
    assert "- [x] Done one\n" in text
    assert "- [ ] Open one (this session)" in text


def test_main_session_has_no_this_session_marker(tmp_path):
    text = build_context(_main(tmp_path, subs=[_sub("s1", "Open one")]))
    assert "(this session)" not in text


def test_subtasks_section_omitted_without_subtasks(tmp_path):
    assert "## Subtasks" not in build_context(_main(tmp_path))


def test_agents_md_path_and_instructions(tmp_path):
    main = _main(tmp_path)
    assert agents_md_path(main) == tmp_path / "AGENTS.md"
    text = build_context(main)
    assert str(tmp_path / "AGENTS.md") in text
    assert "Read it first" in text
    assert '"## Ship the redesign"' in text
    assert "Do not rewrite other sessions' sections." in text


def test_subtask_session_heading(tmp_path):
    sub = _sub("s1", "Write tests")
    main = _main(tmp_path, subs=[sub])
    assert session_heading(main, sub) == "Write tests"
    assert session_heading(main) == "Ship the redesign"
    assert '"## Write tests"' in build_context(main, sub)


def test_agents_md_path_expands_user(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    main = Task(id="m", title="t", folders=["~/proj"])
    assert agents_md_path(main) == tmp_path / "proj" / "AGENTS.md"


def test_no_folder_variant():
    main = _main()
    assert agents_md_path(main) is None
    assert "no shared folder yet" in build_context(main)
    assert ensure_agents_md(main) is None


def test_keeps_answer_from_prompt_rule(tmp_path):
    assert "answer from this prompt" in build_context(_main(tmp_path))


def test_output_is_deterministic(tmp_path):
    sub = _sub("s1", "Write tests")
    main = _main(tmp_path, subs=[sub])
    assert build_context(main, sub) == build_context(main, sub)


def test_no_em_dashes(tmp_path):
    sub = _sub("s1", "Write tests", initial_context="x")
    main = _main(tmp_path, initial_context="y", subs=[sub])
    assert "—" not in build_context(main, sub)
    assert "—" not in build_context(_main())
    ensure_agents_md(main)
    assert "—" not in (tmp_path / "AGENTS.md").read_text()


def test_ensure_agents_md_creates_once_and_never_overwrites(tmp_path):
    main = _main(tmp_path, initial_context="Use SQLite.")
    path = ensure_agents_md(main)
    assert path == tmp_path / "AGENTS.md"
    text = path.read_text()
    assert text.startswith("# Ship the redesign")
    assert "## Goal" in text and "Use SQLite." in text and "## Sessions" in text
    path.write_text("my notes")
    assert ensure_agents_md(main) == path
    assert path.read_text() == "my notes"


def test_ensure_agents_md_missing_folder_returns_none(tmp_path):
    main = _main(tmp_path / "does-not-exist")
    assert ensure_agents_md(main) is None
    assert not (tmp_path / "does-not-exist").exists()
