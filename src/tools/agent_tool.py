# Agent 工具：让模型派生子 Agent
"""AgentTool — lets the model spawn sub-agents for isolated task execution.

Matches claude-code's AgentTool / runAgent pattern:
- Sub-agents run with filtered tools (no recursion, no user prompts)
- Auto-approve routine operations; high-risk/outbound commands require approval
- Foreground mode: blocking, returns structured result
- Background mode: daemon thread, returns task_id immediately
"""

from __future__ import annotations

import json
import threading
from src.agent.cancellation import current_token, CancellationToken, TaskCancelled, cancellation_scope, start_background
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from src.tools.base import Tool, ToolResult, ExecutionContent
from src.tools.registry import ToolRegistry

# ---------------------------------------------------------------------------
# Constants — matches claude-code ALL_AGENT_DISALLOWED_TOOLS subset
# ---------------------------------------------------------------------------

DISALLOWED_AGENT_TOOLS: frozenset[str] = frozenset({
    "agent",       # recursion guard — sub-agents cannot spawn sub-agents
    "ask_user",    # sub-agents cannot ask task questions; mandatory approval is separate
})

# ---------------------------------------------------------------------------
# Background task manager
# ---------------------------------------------------------------------------

@dataclass
class BackgroundTask:
    task_id: str
    description: str
    status: str = "running"  # completed | failed | cancelled | timed_out
    result: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.monotonic)
    completed_at: float = 0.0
    cancellation: Any = None
    deadline: float = 0.0
    finished: threading.Event = field(default_factory=threading.Event, repr=False)
    trace: Any = field(default=None, repr=False)
    store: Any = field(default=None, repr=False)
    attempt_id: str = ""


_background_tasks: dict[str, BackgroundTask] = {}
_tasks_lock = threading.Lock()


def _get_background_task(task_id: str) -> BackgroundTask | None:
    with _tasks_lock:
        task = _background_tasks.get(task_id)
        return replace(task) if task else None


def _store_background_task(task: BackgroundTask) -> None:
    with _tasks_lock:
        _background_tasks[task.task_id] = task


def _trace_task(trace, method, *args, **kwargs):
    # Observability must never prevent a terminal state from being published.
    if trace:
        try:
            getattr(trace, method)(*args, **kwargs)
        except BaseException:
            pass


def _finish_background_task(task_id, status, *, result="", error=""):
    """Atomically transition once; late workers cannot overwrite timeout/cancel."""
    now = time.monotonic()
    with _tasks_lock:
        task = _background_tasks.get(task_id)
        if task is None or task.status != "running":
            return False
        if status == "completed" and now >= task.deadline:
            status, result, error = "timed_out", "", "Background agent exceeded its deadline"
        task.status, task.result, task.error = status, result, error
        task.completed_at = now
        task.finished.set()
    if task.store:
        task.store.update(task_id, status=status, expected_attempt=task.attempt_id)
    _trace_task(task.trace, "agent_done", task_id,
                result_preview=(result or error)[:300],
                elapsed_ms=(now - task.created_at) * 1000,
                is_error=status != "completed")
    if status != "completed":
        task.cancellation.cancel()
    return True


def _cleanup_old_tasks(max_age_s: float = 600) -> None:
    """Remove completed tasks older than *max_age_s* seconds."""
    now = time.monotonic()
    with _tasks_lock:
        stale = [
            tid for tid, t in _background_tasks.items()
            if t.status != "running" and now - t.completed_at > max_age_s
        ]
        for tid in stale:
            del _background_tasks[tid]


# ---------------------------------------------------------------------------
# Tool filtering
# ---------------------------------------------------------------------------

def filter_tools_for_agent(tool_registry: ToolRegistry) -> list[Tool]:
    """Return tool list for sub-agent, stripped of DISALLOWED_AGENT_TOOLS.

    Sub-agents inherit all parent tools except:
    - agent (recursion guard)
    - ask_user (no task questions; mandatory permission dialogs remain)
    """
    filtered: list[Tool] = []
    for name, tool in tool_registry.items():
        if name not in DISALLOWED_AGENT_TOOLS:
            filtered.append(tool)
    return filtered


# ---------------------------------------------------------------------------
# Sub-agent runner
# ---------------------------------------------------------------------------

def _run_agent(
    prompt: str,
    description: str,
    parent_engine: Any,
    tool_registry: ToolRegistry,
    workspace_dir: Path,
    cost_tracker: Any = None,
    task_id: str | None = None,
    task_attempt_id: str | None = None,
) -> str:
    """Create and run a sub-agent, returning its final text output.

    Matches the memory-extraction sub-agent pattern in
    src/features/memory.py:407-445.
    """
    from src.agent.loop import Engine
    from src.security.permission import PermissionChecker
    from src.context import build_system_prompt

    # 1. Filter tools — strip agent, ask_user
    sub_tools = filter_tools_for_agent(tool_registry)
    sub_registry = ToolRegistry()
    for t in sub_tools:
        sub_registry.register(t)

    # 2. Auto-approve routine work only; mandatory shell approval remains
    sub_permissions = PermissionChecker(auto_approve=True)

    # 3. Build independent system prompt for sub-agent
    sub_prompt = build_system_prompt(
        cwd=str(workspace_dir),
    )

    # 4. Use same provider/model as parent
    provider_factory = getattr(parent_engine, '_provider_factory', None)
    if provider_factory:
        provider = provider_factory()
    else:
        provider = parent_engine._provider

    # 5. Build sub-engine — attach parent trace so sub-agent tool calls
    #    are recorded in the same session log.
    parent_trace = getattr(parent_engine, '_trace', None)
    sub_engine = Engine(
        api_cooldown=getattr(parent_engine, "_api_cooldown", None),
        intent_planner=getattr(parent_engine, "_intent_planner", None),
        constraint_extractor=getattr(parent_engine, "_constraint_extractor", None),
        task_store=getattr(parent_engine, "_task_store", None),
        task_id=task_id,
        task_attempt_id=task_attempt_id,
        tools=sub_tools,
        system_prompt=sub_prompt,
        permission_checker=sub_permissions,
        provider=provider,
        model=parent_engine.get_model(),
        max_tokens=parent_engine._max_tokens,
        tool_registry=sub_registry,
        workspace_dir=workspace_dir,
        trace=parent_trace,
        cost_tracker=cost_tracker or getattr(parent_engine, "_cost_tracker", None),
    )

    # 6. Quiet execution — suppress stdout
    result = sub_engine.run(prompt, quiet=True)

    if sub_engine._task_store.get(sub_engine._last_task_id).status == "failed":
        raise RuntimeError("Sub-agent execution failed; see task state evidence")
    return result or "(no output)"


def _start_background_agent(
    prompt: str,
    description: str,
    parent_engine: Any,
    tool_registry: ToolRegistry,
    workspace_dir: Path,
    timeout_s: float = 120.0,
) -> str:
    """Start a supervised task with a finite deadline (no automatic replay)."""
    if not 0 < timeout_s <= 3600:
        raise ValueError("timeout_s must be between 0 and 3600 seconds")
    from src.features.task_state import current_task
    binding = current_task()
    store = getattr(parent_engine, "_task_store", None)
    parent = binding[0].get(binding[1]) if binding else None
    task_id = store.create(prompt, parent=parent) if store else uuid.uuid4().hex[:12]
    if store:
        if store._recovery:
            store._recovery.begin(task_id)
        store.update(task_id, status="running", expected_attempt=store.get(task_id).attempt_id)
    token = CancellationToken(current_token() or getattr(parent_engine, "_cancellation", None))
    task = BackgroundTask(task_id=task_id, description=description, cancellation=token,
                          deadline=time.monotonic() + timeout_s,
                          trace=getattr(parent_engine, "_trace", None), store=store,
                          attempt_id=store.get(task_id).attempt_id if store else "")
    _store_background_task(task)
    cost_tracker = getattr(parent_engine, "_cost_tracker", None)
    remove_cancel = token.register(lambda: _finish_background_task(
        task_id, "cancelled", error="Task cancelled"))

    def _watchdog():
        try:
            if not task.finished.wait(max(0, task.deadline - time.monotonic())):
                _finish_background_task(task_id, "timed_out",
                                        error=f"Background agent exceeded {timeout_s:g}s deadline")
        finally:
            remove_cancel()
            if not token.has_resources:
                token.detach()

    def _runner():
        try:
            _trace_task(task.trace, "agent_start", task_id, description, "background")
            with cancellation_scope(token):
                token.check()
                result = _run_agent(
                    prompt=prompt, description=description, parent_engine=parent_engine,
                    tool_registry=tool_registry, workspace_dir=workspace_dir,
                    cost_tracker=cost_tracker,
                    task_id=task_id if store else None,
                    task_attempt_id=task.attempt_id or None,
                )
                token.check()
            _finish_background_task(task_id, "completed", result=result)
        except TaskCancelled:
            _finish_background_task(task_id, "cancelled", error="Task cancelled")
        except BaseException as exc:
            # Includes SystemExit/KeyboardInterrupt in daemon workers.
            _finish_background_task(task_id, "failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            _finish_background_task(task_id, "failed", error="Background worker exited without a result")
            remove_cancel()
            if not token.has_resources:
                token.detach()

    try:
        start_background(_watchdog, name=f"agent-watchdog-{task_id}")
        start_background(_runner, name=f"agent-{task_id}")
    except BaseException as exc:
        _finish_background_task(task_id, "failed", error=f"Unable to start worker: {exc}")
        remove_cancel()
        raise
    return task_id


# ---------------------------------------------------------------------------
# AgentTool
# ---------------------------------------------------------------------------

class AgentTool(Tool):
    """A tool that lets the model spawn sub-agents for isolated tasks.

    Sub-agents inherit all parent tools except agent (recursion guard) and
    ask_user (routine work is auto-approved; risky commands still prompt).  They execute in
    foreground (blocking → structured result) or background (daemon thread
    → task_id).
    """

    def __init__(
        self,
        parent_engine: Any = None,
        tool_registry: ToolRegistry | None = None,
        workspace_dir: Path | None = None,
    ) -> None:
        self._pending_tasks: set[str] = set()
        self._pending_lock = threading.Lock()
        self._parent_engine = parent_engine
        self._tool_registry = tool_registry
        self._workspace_dir = workspace_dir

    def collect_background_results(self, results):
        """Join this batch's owned launches; preserve call order and IDs."""
        from src.agent.cancellation import check_cancelled
        from src.security.approvals import service_approvals
        for index, (call_id, name, args, content, elapsed) in enumerate(results):
            if name != "agent" or not args.get("run_in_background") or getattr(content, "is_error", False):
                continue
            try:
                task_id = json.loads(str(content))["task_id"]
            except (ValueError, KeyError, TypeError):
                continue
            with self._pending_lock:
                owned = task_id in self._pending_tasks
            if not owned:
                continue
            started = time.monotonic()
            task = _get_background_task(task_id)
            while task and task.status == "running":
                check_cancelled()
                service_approvals()
                task.finished.wait(.05)
                task = _get_background_task(task_id)
            check_cancelled()
            if task is None:
                result = ToolResult("Background task result unavailable", True, error_code="UNKNOWN_TASK")
            else:
                result = ToolResult(json.dumps({
                    "task_id": task_id, "description": task.description,
                    "status": task.status, "result": task.result, "error": task.error,
                }, ensure_ascii=False), is_error=task.status != "completed",
                    error_code={"failed": "AGENT_FAILED", "cancelled": "TASK_CANCELLED",
                                "timed_out": "AGENT_TIMEOUT"}.get(task.status))
            with self._pending_lock:
                self._pending_tasks.discard(task_id)
            yield index, (call_id, name, args, ExecutionContent(result), elapsed + time.monotonic() - started)

    def set_engine(self, engine: Any) -> None:
        """Wire up the parent Engine reference after construction."""
        self._parent_engine = engine

    # ------------------------------------------------------------------
    # Tool metadata
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "agent"

    @property
    def description(self) -> str:
        return (
            "派子 agent 独立执行子任务，返回结构化结果。\n\n"
            "IMPORTANT — 何时使用:\n"
            "- 任务可拆分为独立的并行子任务（如同时审查安全、性能、可维护性）\n"
            "- 大规模代码库探索，需要分头搜索不同目录\n"
            "- 子任务有清晰完成标准且不依赖当前对话的隐式上下文\n\n"
            "IMPORTANT — 何时不用:\n"
            "- 简单操作（读一个文件、改一行代码）——直接用专用工具更快\n"
            "- 需要完整对话历史的任务——子 agent 不知道你们之前聊了什么\n\n"
            "并行规则: 多个独立子任务时 MUST 在一条消息中发出多个 agent 调用，"
            "并设置 run_in_background=true，让它们并行执行。"
            "子 agent 拥有除 agent/ask_user 外的全部工具，"
            "常规操作静默；高危或对外传输命令仍须用户逐次确认。后台任务默认 120 秒超时。引擎会在下一轮模型请求前等待并返回全部后台结果，无需轮询 task_id。"
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "minLength": 1,
                            "description": "查询已启动的后台任务，只需提供 task_id"},
                "timeout_s": {"type": "number", "minimum": 0.01, "maximum": 3600,
                              "description": "后台任务总时限（秒），默认 120，最大 3600"},
                "description": {
                    "type": "string",
                    "description": "3-5 词描述子任务，用于追踪和日志",
                },
                "prompt": {
                    "type": "string",
                    "description": (
                        "子 agent 的完整任务指令。"
                        "必须包含：目标任务、执行步骤、成功标准、输出格式要求。"
                        "子 agent 不知道当前对话历史，所有上下文需要在 prompt 中传递。"
                    ),
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "true 时子 agent 在后台 daemon 线程启动，"
                        "立即返回 task_id；引擎自动等待并汇总结果，无需轮询。"
                        "false（默认）时阻塞等待子 agent 完成。"
                    ),
                },
            },
            "anyOf": [{"required": ["description", "prompt"]}, {"required": ["task_id"]}],
        }

    @property
    def maxResultSizeChars(self) -> int:
        return 32_000

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def is_read_only(self) -> bool:
        return False  # sub-agents may perform writes

    def get_activity_description(self, **kwargs: Any) -> str | None:
        if kwargs.get("task_id"):
            return f"Agent status: {kwargs['task_id']}"
        desc = kwargs.get("description", "task")
        bg = " (bg)" if kwargs.get("run_in_background") else ""
        return f"Agent: {desc[:40]}{bg}"

    def execute(
        self,
        description: str = "",
        prompt: str = "",
        run_in_background: bool = False,
        task_id: str = "",
        timeout_s: float = 120.0,
        **kwargs: Any,
    ) -> ToolResult:
        if task_id:
            task = _get_background_task(task_id)
            if task is None:
                return ToolResult("Unknown background task", True, error_code="UNKNOWN_TASK")
            return ToolResult(json.dumps({"task_id": task.task_id, "status": task.status,
                                         "result": task.result, "error": task.error}, ensure_ascii=False),
                              is_error=task.status in {"failed", "cancelled", "timed_out"},
                              error_code={"failed": "AGENT_FAILED", "cancelled": "TASK_CANCELLED",
                                          "timed_out": "AGENT_TIMEOUT"}.get(task.status))
        if not prompt:
            return ToolResult(content="Error: prompt 不能为空", is_error=True)

        if self._parent_engine is None:
            return ToolResult(
                content="Error: agent 工具未连接到主引擎（engine 引用未设置）",
                is_error=True,
            )

        registry = self._tool_registry
        if registry is None:
            return ToolResult(content="Error: 工具注册表不可用", is_error=True)

        ws = self._workspace_dir or Path.cwd()

        # Cleanup old background tasks opportunistically
        _cleanup_old_tasks()

        if run_in_background:
            task_id = _start_background_agent(
                prompt=prompt,
                description=description,
                parent_engine=self._parent_engine,
                tool_registry=registry,
                workspace_dir=ws,
                timeout_s=timeout_s,
            )
            with self._pending_lock:
                self._pending_tasks.add(task_id)
            return ToolResult(content=json.dumps({
                "task_id": task_id, "status": "started", "description": description,
                "message": "后台子任务已启动；引擎将自动等待并返回结果，无需轮询。",
            }, ensure_ascii=False))

        # Foreground execution — block until done.
        # Print a status line so the terminal doesn't look frozen while
        # the sub-agent works (matches claude-code agent progress display).
        import sys as _sys
        _sys.stdout.write(f"\r\033[K  ⏳ Agent: {description[:60]}...")
        _sys.stdout.flush()

        try:
            task_id = uuid.uuid4().hex[:12]
            parent_trace = getattr(self._parent_engine, '_trace', None)
            if parent_trace:
                parent_trace.agent_start(task_id, description, "foreground")

            start = time.monotonic()
            result = _run_agent(
                prompt=prompt,
                description=description,
                parent_engine=self._parent_engine,
                tool_registry=registry,
                workspace_dir=ws,
            )
            elapsed_ms = (time.monotonic() - start) * 1000

            # Clear the status line
            _sys.stdout.write(f"\r\033[K")
            _sys.stdout.flush()

            if parent_trace:
                parent_trace.agent_done(
                    task_id,
                    result_preview=result[:300],
                    elapsed_ms=elapsed_ms,
                )

            return ToolResult(content=(
                f"子 agent 完成 ({elapsed_ms/1000:.1f}s)。\n\n"
                f"--- 结果 ---\n{result}"
            ))
        except (TaskCancelled, KeyboardInterrupt):
            raise
        except Exception as exc:
            return ToolResult(
                content=f"子 agent 执行失败: {exc}",
                is_error=True,
            )
