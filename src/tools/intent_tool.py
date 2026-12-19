"""Main-agent callable tool to invoke IntentAgent on demand for complex multi-step tasks."""
from __future__ import annotations

import json
from typing import Any

from src.features.intent_agent import IntentAgent
from src.features.task_state import current_task
from src.tools.base import Tool, ToolResult


class PlanIntentTool(Tool):
    """Delegate intent analysis and multi-step planning to the isolated IntentAgent."""

    MAX_RESULT_CHARS = 8_000

    def __init__(self, parent_engine: Any = None) -> None:
        self._engine = parent_engine

    def set_engine(self, engine: Any) -> None:
        self._engine = engine

    @property
    def name(self) -> str:
        return "plan_intent"

    @property
    def description(self) -> str:
        return (
            "当你判断当前任务属于复杂多步任务（跨模块改造、多文件协作、需分阶段排查与验证）"
            "且尚未建立步骤计划时，调用此工具拉起独立的意图识别与规划 Agent，"
            "生成结构化目标、约束和多步 Todo 计划并同步写入当前任务状态。"
            "简单单文件任务无需调用。"
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "简述为何判定为复杂多步任务（例如涉及哪些模块或阶段）",
                },
                "request": {
                    "type": "string",
                    "description": "可选：待规划的用户原始请求；省略时自动使用当前任务的原始请求",
                },
            },
            "required": ["reason"],
        }

    def is_read_only(self) -> bool:
        # Does not mutate workspace files; only produces a validated plan in TaskStore.
        return True

    def get_activity_description(self, **kwargs: Any) -> str | None:
        return "Planning multi-step task via IntentAgent"

    def execute(self, **kwargs: Any) -> ToolResult:
        if self._engine is None or getattr(self._engine, "_provider", None) is None:
            return ToolResult(content="Error: Intent planner engine is not initialized.", is_error=True)

        reason = str(kwargs.get("reason") or "").strip()
        binding = current_task()
        orig_request = ""
        if binding is not None:
            store, task_id = binding
            state = store.get(task_id)
            if state.planning_status in {"planned", "succeeded"} or state.steps:
                return ToolResult(
                    content=(
                        f"当前任务已完成初次规划（planning_status={state.planning_status}, "
                        f"plan_revision={state.plan_revision}, steps={len(state.steps)}），"
                        "无需重复调用 plan_intent。推进进度请用 todo_update；"
                        "若因新发现需要中途重规划，请调用 todo_write 并提供 replan_reason 与 "
                        f"expected_plan_revision={state.plan_revision}。"
                    ),
                    is_error=True,
                    error_code="ALREADY_PLANNED",
                )
            orig_request = state.original_request or state.goal
        req_arg = str(kwargs.get("request") or "").strip()
        # Prefer authoritative original_request when available so quote grounding matches verbatim.
        effective_request = orig_request or req_arg
        if not effective_request:
            return ToolResult(content="Error: No task request available for intent planning.", is_error=True)

        planner = getattr(self._engine, "_intent_planner", None) or IntentAgent()
        provider = self._engine._provider
        trace = getattr(self._engine, "_trace", None)

        context: dict[str, Any] = {
            "available_skills": [],
            "invoked_by_main_agent": True,
            "complexity_reason": reason,
            "planning_hint": "主 Agent 已判定该任务为复杂多步任务，请评估并生成清晰的 tracked 多步 Todo（2-6步）及完整约束。",
        }
        try:
            from src.features.skills import get_skill_catalog
            catalog = get_skill_catalog()
            if catalog:
                context["available_skills"] = [
                    {"name": s.name, "description": s.description} for s in catalog[:20]
                ]
        except Exception:
            pass

        try:
            plan = planner.plan(provider, effective_request, context, source="user", trace=trace)
        except Exception as exc:
            return ToolResult(content=f"Error: IntentAgent planning failed: {exc}", is_error=True)

        # Persist validated plan into active TaskStore atomically (append-only constraints).
        if binding is not None:
            store, task_id = binding
            try:
                store.update(
                    task_id,
                    execution_mode=plan["execution_mode"],
                    intents=plan["intents"],
                    goal=plan["goal"],
                    goal_quotes=plan["goal_quotes"],
                    constraints=plan["constraints"],
                    steps=plan["todos"],
                    recommended_skills=plan.get("recommended_skills", []),
                    planning_status="planned",
                    plan_committed=True,
                )
            except Exception as exc:
                return ToolResult(content=f"Error: Failed to persist intent plan: {exc}", is_error=True)

        out = {
            "status": "planned",
            "execution_mode": plan["execution_mode"],
            "intents": plan["intents"],
            "goal": plan["goal"],
            "constraints": plan["constraints"],
            "todos": plan["todos"],
            "needs_clarification": plan["needs_clarification"],
            "clarification_questions": plan["clarification_questions"],
        }
        return ToolResult(
            content="意图识别与多步规划已完成并写入当前任务状态：\n" + json.dumps(out, ensure_ascii=False, indent=2)
        )
