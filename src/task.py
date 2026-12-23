"""Task: a main todo or one of its subtasks.

A main task (`parent_id is None`) owns a herdr workspace, its folders and its
own agent session. A subtask (`parent_id` set) has its own session as a tab in
the parent's workspace and works in the parent's folders.

There are no dates: the list holds only tasks being worked on. A finished main
task leaves the list (its sessions go to the trash bin); a finished subtask
stays visible as done (`done_at` set) until its parent finishes.
"""

from __future__ import annotations

from dataclasses import dataclass, field

AGENT_KINDS = ("claude",)


@dataclass
class Task:
    id: str
    title: str
    parent_id: str | None = None
    initial_context: str = ""
    folders: list[str] = field(default_factory=list)
    agent_kind: str = "claude"
    session_id: str | None = None
    position: int = 0
    created_at: str = ""
    done_at: str | None = None
    collapsed: bool = False  # main tasks: subtasks hidden in picker and sidebar
    subtasks: list[Task] = field(default_factory=list)

    @property
    def is_main(self) -> bool:
        return self.parent_id is None

    @property
    def done(self) -> bool:
        return self.done_at is not None

    def progress(self) -> tuple[int, int]:
        """(done subtasks, all subtasks)."""
        return sum(1 for s in self.subtasks if s.done), len(self.subtasks)
