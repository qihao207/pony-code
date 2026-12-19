# Todo 工具
"""TodoWrite and TodoUpdate tools — task tracking for complex work.

Matches claude-code's TodoWrite/TodoUpdate: lets the model break down large
tasks into tracked subtasks. Users can see progress.
"""

from __future__ import annotations

from typing import Any

from src.tools.base import Tool, ToolResult


class TodoWriteTool(Tool):
    """Create or replace the task list."""

    def __init__(self) -> None:
        pass

    @property
    def name(self) -> str:
        return "todo_write"

    @property
    def description(self) -> str:
        return (
            "创建或替换当前的任务列表。初次复杂多步规划优先使用 plan_intent；"
            "已有规划步骤时推进进度用 todo_update，仅在中途发现新证据需调整方案时用 todo_write 重规划"
            "（必须提供 replan_reason 与当前 expected_plan_revision）。"
            "每个任务有 subject（标题）、description（描述）、status（pending/in_progress/completed）。"
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "replan_reason": {"type":"string","minLength":1,"maxLength":1000,"description":"替换已有计划的具体原因"},
                "expected_plan_revision": {"type":"integer","minimum":0,"description":"当前任务状态中的plan_revision；替换已有计划必填"},
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "subject": {"type": "string", "description": "任务标题"},
                            "description": {"type": "string", "description": "任务描述"},
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "completed"],
                                "description": "任务状态",
                            },
                        },
                        "required": ["subject", "description", "status"],
                    },
                    "description": "任务列表",
                },
            },
            "required": ["tasks"],
        }

    def is_read_only(self) -> bool:
        return False

    def get_activity_description(self, **kwargs: Any) -> str | None:
        tasks = kwargs.get("tasks", [])
        return f"Writing {len(tasks)} tasks"

    def execute(self, **kwargs: Any) -> ToolResult:
        from src.features.todo import TodoManager
        from src.features.task_state import current_task
        binding = current_task()
        if binding and binding[0].get(binding[1]).execution_mode == "direct":
            return ToolResult(content="当前任务为direct模式，无需Todo。请直接完成任务与必要验证。")
        tasks = kwargs.get("tasks", [])
        if not tasks:
            return ToolResult(content="Error: tasks list is empty", is_error=True)

        try:
            if binding:
                tasks = binding[0].change_todos(binding[1], tasks=tasks,
                    replan_reason=kwargs.get("replan_reason", ""),
                    expected_plan_revision=kwargs.get("expected_plan_revision"))
            else:
                TodoManager.set_tasks(tasks)
        except ValueError as exc:
            return ToolResult(str(exc), is_error=True, error_code="TODO_PLAN_CONFLICT")
        counts = {}
        for t in tasks:
            s = t.get("status", "pending")
            counts[s] = counts.get(s, 0) + 1
        summary = ", ".join(f"{v} {k}" for k, v in counts.items())
        lines = [f"Tasks updated ({summary}):"]
        for i, t in enumerate(tasks, 1):
            status_icon = {"pending": "○", "in_progress": "●", "completed": "✓"}.get(
                t.get("status", "pending"), "?"
            )
            lines.append(f"  {status_icon} [{i}] {t.get('subject', '?')}")
        return ToolResult(content="\n".join(lines))


class TodoUpdateTool(Tool):
    """Update individual task statuses."""

    def __init__(self) -> None:
        pass

    @property
    def name(self) -> str:
        return "todo_update"

    @property
    def description(self) -> str:
        return "更新已有规划步骤的状态；意图识别创建的步骤可直接更新，无需todo_write。可提供expected_plan_revision避免旧编号更新新计划。"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "expected_plan_revision": {"type":"integer","minimum":0,"description":"可选的当前plan_revision，避免计划替换后使用旧编号"},
                "updates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {
                                "type": "integer",
                                "description": "任务编号（1-based，从 todo_write 输出中获取）",
                            },
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "completed"],
                                "description": "新状态",
                            },
                        },
                        "required": ["index", "status"],
                    },
                    "description": "要更新的任务列表",
                },
            },
            "required": ["updates"],
        }

    def is_read_only(self) -> bool:
        return False

    def get_activity_description(self, **kwargs: Any) -> str | None:
        updates = kwargs.get("updates", [])
        return f"Updating {len(updates)} tasks"

    def execute(self, **kwargs: Any) -> ToolResult:
        from src.features.todo import TodoManager
        from src.features.task_state import current_task
        binding = current_task()
        if binding and binding[0].get(binding[1]).execution_mode == "direct":
            return ToolResult(content="当前任务为direct模式，无需Todo。请直接完成任务与必要验证。")
        updates = kwargs.get("updates", [])
        if not updates:
            return ToolResult(content="Error: updates list is empty", is_error=True)

        before = TodoManager.get_tasks()
        try:
            if binding:
                tasks = binding[0].change_todos(binding[1], updates=updates,
                    expected_plan_revision=kwargs.get("expected_plan_revision"))
            else:
                if not before or any(not 1 <= u["index"] <= len(before) for u in updates):
                    raise ValueError("Todo index out of range or no tasks; no updates applied")
                tasks = [dict(t) for t in before]
                for u in updates:
                    tasks[u["index"]-1]["status"] = u["status"]
                TodoManager.set_tasks(tasks)
        except ValueError as exc:
            return ToolResult(str(exc), is_error=True, error_code="TODO_PLAN_CONFLICT")
        lines = ["Tasks updated:"]
        for upd in updates:
            idx = upd["index"]-1
            lines.append(f"  [{idx+1}] {tasks[idx]['subject']}: {before[idx].get('status', '?')} → {tasks[idx]['status']}")
        return ToolResult(content="\n".join(lines))
