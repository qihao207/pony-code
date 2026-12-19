# Todo 任务管理工具
"""TodoManager — access current TaskState steps, with a legacy memory fallback."""

from __future__ import annotations

from typing import Any


class TodoManager:
    """Manages a task list for the current session.

    Engine tasks read/write TaskState.steps; standalone callers use memory.
    Matches claude-code's TodoWrite/TodoUpdate pattern.
    """

    _tasks: list[dict[str, Any]] = []
    _instance: TodoManager | None = None

    def __new__(cls) -> TodoManager:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._tasks = []
        return cls._instance

    @classmethod
    def set_tasks(cls, tasks: list[dict[str, Any]]) -> None:
        from src.features.task_state import current_task
        binding = current_task()
        if binding:
            binding[0].update(binding[1], steps=tasks)
        else:
            cls._tasks = list(tasks)

    @classmethod
    def get_tasks(cls) -> list[dict[str, Any]]:
        from src.features.task_state import current_task
        binding = current_task()
        if binding:
            return binding[0].get(binding[1]).steps
        return list(cls._tasks)

    @classmethod
    def get_display(cls) -> str | None:
        tasks = cls.get_tasks()
        if not tasks:
            return None
        lines = ["  Tasks:"]
        for i, t in enumerate(tasks, 1):
            icon = {"pending": "○", "in_progress": "●", "completed": "✓"}.get(
                t.get("status", "pending"), "?"
            )
            lines.append(f"    {icon} [{i}] {t.get('subject', '?')}")
        return "\n".join(lines)
