"""What each agent session is told about its task.

`build_context` renders the markdown appended to the agent's system prompt
(via `--append-system-prompt-file`) on every launch and resume, so it reflects
the live state of the task. Every session, main or subtask, gets the main
task's title as its goal, the initial context, the subtask checklist, and
instructions for the shared `AGENTS.md` notes file in the main task's folder.

Output is deterministic (no timestamps) so the same task renders the same text.
"""

from __future__ import annotations

from pathlib import Path

from task import Task

AGENTS_MD = "AGENTS.md"


def agents_md_path(main: Task) -> Path | None:
    """The shared notes file: AGENTS.md in the main task's first folder."""
    if not main.folders:
        return None
    return Path(main.folders[0]).expanduser() / AGENTS_MD


def session_heading(main: Task, sub: Task | None = None) -> str:
    """The AGENTS.md section heading a session keeps its notes under."""
    return sub.title if sub is not None else main.title


def build_context(main: Task, sub: Task | None = None) -> str:
    lines = [f"# Goal: {main.title}", ""]
    lines += [
        "This session is part of a todo-tui task. The title above is the main goal "
        "every session on this task works toward.",
        "",
        "## Initial context",
        "",
        main.initial_context.strip() or "(none given)",
        "",
    ]

    if sub is not None:
        lines += [
            f"## Your part: {sub.title}",
            "",
            "This session works on this subtask, in service of the goal above.",
            "",
        ]
        if sub.initial_context.strip():
            lines += [sub.initial_context.strip(), ""]

    if main.subtasks:
        lines += ["## Subtasks", ""]
        for s in main.subtasks:
            mark = "x" if s.done else " "
            marker = " (this session)" if sub is not None and s.id == sub.id else ""
            lines.append(f"- [{mark}] {s.title}{marker}")
        lines.append("")

    lines += _agents_md_section(main, sub)
    lines += [
        "## Answering questions about this task",
        "",
        "When asked about the subtasks or their state, answer from this prompt. "
        "Do not read todo-tui's database to find out.",
    ]
    return "\n".join(lines) + "\n"


def _agents_md_section(main: Task, sub: Task | None) -> list[str]:
    lines = ["## Shared notes: AGENTS.md", ""]
    path = agents_md_path(main)
    if path is None:
        lines += [
            "This task has no shared folder yet, so there is no AGENTS.md to keep. "
            "Keep your notes in your replies until a folder is attached.",
            "",
        ]
        return lines
    heading = session_heading(main, sub)
    lines += [
        f"Every session on this goal shares the notes file `{path}`.",
        "",
        "- Read it first to see what other sessions on this goal have done.",
        f'- Keep it updated as you work, under a section headed "## {heading}" '
        "for this session: progress, decisions, and next steps. Create the section "
        "if it is missing.",
        "- Do not rewrite other sessions' sections.",
        "",
    ]
    return lines


def ensure_agents_md(main: Task) -> Path | None:
    """Create the shared AGENTS.md if it is missing. Never overwrites an
    existing file. Returns its path, or None when the task has no folder or the
    folder does not exist."""
    path = agents_md_path(main)
    if path is None or not path.parent.is_dir():
        return None
    if path.exists():
        return path
    body = [
        f"# {main.title}",
        "",
        "## Goal",
        "",
        main.title,
        "",
    ]
    if main.initial_context.strip():
        body += [main.initial_context.strip(), ""]
    body += [
        "## Sessions",
        "",
        "Each agent session working on this goal keeps its own section below, "
        "headed with the task or subtask it works on: progress, decisions, and "
        "next steps. Sessions update their own section and leave the others alone.",
        "",
    ]
    path.write_text("\n".join(body))
    return path
