# Agent 主循环引擎：while True 状态机，工具执行编排
"""
Engine — translated from claude-code's src/query.ts queryLoop().

Core flow:
1. Archive oversized tool results, retaining retrievable evidence
2. Auto-compact — if token threshold exceeded, LLM-summarize history
3. Stream API call — get model response with tools
4. Execute tools — StreamingToolExecutor runs tools as they arrive
5. Continue loop or return terminal
"""

from __future__ import annotations

import time
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from src.agent.retry import call_model_with_retry, APICooldown
from src.agent.cancellation import CancellationToken, TaskCancelled, current_token, cancellation_scope, check_cancelled
from src.tools.validation import validate_call
from src.agent.progress import ProgressGuard
from src.agent.tool_executor import StreamingToolExecutor, ToolCircuitBreaker
from src.tools.safety import StuckDetector, StaleReadDetector
from src.config import MAX_TOOL_ROUNDS, KEEP_RECENT_MESSAGES
from src.context import build_system_prompt, compact_messages, apply_tool_result_budget, deduplicate_file_results
from src.llm.provider import LLMProvider, TextDelta, ToolUseBlock, StreamEnd, StreamReset
from src.agent.repetition import RepetitionRecovery
from src.security.permission import PermissionChecker
from src.session.logger import SessionLogger, SessionStore
from src.utils.markdown import render as render_markdown
from src import terminal as term

# ---------------------------------------------------------------------------
# Auto-compact constants (matches claude-code autoCompact.ts)
# ---------------------------------------------------------------------------

AUTOCOMPACT_BUFFER_TOKENS = 13_000
TOOL_RESULT_GROWTH_ESTIMATE = 15_000
MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES = 3


AbortedError = TaskCancelled


# ---------------------------------------------------------------------------
# Token estimation (matches claude-code tokenCountWithEstimation)
# ---------------------------------------------------------------------------

def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate context size, including tool calls and multilingual content."""
    import json
    total = 0
    for message in messages:
        if message is None:
            continue
        raw = json.dumps(message, ensure_ascii=False, default=str)
        total += max(len(raw) // 4, len(raw.encode("utf-8")) // 3)
    return total


def get_effective_context_window_size(model: str, max_tokens: int) -> int:
    """计算模型的有效上下文窗口大小 = 模型总上下文 - 为输出预留的 token 量。

    根据模型名称匹配不同的上下文大小（Claude 系列 200K、DeepSeek V4 1M、
    DeepSeek 128K、GPT 128K、Qwen 256K），预留 max_tokens 的输出空间。
    """
    from src.llm.context_window import context_window_size
    ctx = context_window_size(model)

    reserved = min(max_tokens, 20_000)
    return ctx - reserved


def isAutoCompactEnabled() -> bool:
    """检查是否启用了自动压缩功能。

    读取环境变量 PONY_DISABLE_AUTO_COMPACT，
    如果设置为 "1"/"true"/"yes" 则禁用自动压缩，默认启用。
    """
    import os
    return os.environ.get("PONY_DISABLE_AUTO_COMPACT", "").lower() not in ("1", "true", "yes")


def should_auto_compact(
    messages: list[dict[str, Any]],
    model: str,
    max_tokens: int,
    consecutive_failures: int = 0,
) -> bool:
    if consecutive_failures >= MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES:
        return False
    effective_window = get_effective_context_window_size(model, max_tokens)
    current = estimate_tokens(messages)
    turn_growth = max_tokens + TOOL_RESULT_GROWTH_ESTIMATE
    return (current + turn_growth) > effective_window


# ---------------------------------------------------------------------------
# Engine (matches claude-code query() / queryLoop())
# ---------------------------------------------------------------------------

@dataclass
class EngineState:
    """Mutable cross-iteration state — matches claude-code's State type."""
    messages: list[dict[str, Any]]
    turn_count: int = 1
    auto_compact_tracking: dict[str, Any] | None = None
    consecutive_compact_failures: int = 0
    max_output_tokens_recovery_count: int = 0
    has_attempted_reactive_compact: bool = False


_INTENT_CONSTRAINT_CUES = (
    "不要", "禁止", "请勿", "不得", "不能", "不允许", "别改", "别动",
    "只读", "只解释", "只分析", "仅解释", "只允许",
    "do not modify", "don't modify", "never modify", "read-only", "only explain", "forbid",
)
_INTENT_PLANNING_CUES = (
    "制定计划", "列个计划", "拆成todo", "分阶段", "继续刚才", "接着上次",
    "roadmap", "plan first",
)


def should_run_intent_planner(
    request: str,
    *,
    preplanned: Any = None,
    has_inherited_constraints: bool = False,
    has_clarification: bool = False,
) -> bool:
    """Lightweight (<1 ms) gate deciding whether IntentAgent is needed.

    Triggers on explicit prohibitions/constraints, planning/resumption requests,
    inherited constraints, or preplanned routing results. Routine direct coding
    prompts skip IntentAgent and go straight to the main reasoning loop.
    """
    if preplanned is not None or has_inherited_constraints or has_clarification:
        return True
    low = (request or "").lower()
    if any(cue in low for cue in _INTENT_CONSTRAINT_CUES):
        return True
    if any(cue in low for cue in _INTENT_PLANNING_CUES):
        return True
    return False


_WRITE_INTENT_CUES = (
    "implement", "fix", "edit", "modify", "write", "refactor", "solve",
    "实现", "修复", "修改", "编写", "重构", "改一下", "加上", "补全",
)
_READ_ONLY_CUES = (
    "只解释", "只分析", "不修改", "不要改", "不要修改", "只读", "only explain", "read-only", "do not modify",
)


def _looks_like_write_request(request: str) -> bool:
    low = (request or "").lower()
    if any(cue in low for cue in _READ_ONLY_CUES):
        return False
    return any(cue in low for cue in _WRITE_INTENT_CUES)


class Engine:
    """核心 Agent 引擎 —— 复刻自 Claude Code 的 query.ts 中的 queryLoop()。

    采用流式工具执行：工具一旦在模型输出流中出现，就开始运行，
    无需等待完整响应生成完毕。
    """

    def __init__(
        self,
        tools: list[Any],
        system_prompt: str,
        permission_checker: PermissionChecker,
        provider: LLMProvider,
        model: str = "claude-sonnet-4-5",
        max_tokens: int = 32000,
        session_store: SessionStore | None = None,
        cost_tracker: Any = None,
        tool_registry: Any = None,
        workspace_dir: Path | None = None,
        logger: SessionLogger | None = None,
        trace: Any = None,
        memory_dir: Path | None = None,
        provider_factory: Any = None,
        task_store: Any = None,
        task_id: str | None = None,
        constraint_extractor: Any = None,
        intent_planner: Any = None,
        intent_gating: bool = False,
        circuit_breaker_enabled: bool = True,
        api_cooldown: APICooldown | None = None,
        task_attempt_id: str | None = None,
        max_rounds: int | None = None,
    ) -> None:
        """初始化引擎，注入所有依赖组件。

        tools: 可用的工具列表
        system_prompt: 初始系统提示词
        permission_checker: 权限检查器（决定工具调用是否允许）
        provider: LLM 提供商实例
        model: 使用的模型名
        session_store: 会话仓库
        trace: 统一事件追踪器
        provider_factory: 用于创建子 agent provider 的工厂
        """
        self._api_cooldown = api_cooldown or APICooldown()
        self._provider = provider
        self._model = model
        self._max_tokens = max_tokens
        self._max_rounds = max_rounds
        self._tools: dict[str, Any] = {t.name: t for t in tools}
        self._system_prompt = system_prompt
        self._permissions = permission_checker
        self._session_store = session_store
        self._cost_tracker = cost_tracker
        self._tool_registry = tool_registry
        self._workspace_dir = workspace_dir
        self._logger = logger
        self._trace = trace  # unified TraceLogger for pipeline events
        self._memory_dir = memory_dir
        from src.features.task_state import TaskStore
        self._task_store = task_store or TaskStore()
        self._recovery = self._task_store.enable_recovery(workspace_dir or Path.cwd()) if self._task_store._persistent else None
        self._resume_task_id = None
        self._intent_planner = intent_planner
        self._intent_gating = bool(intent_gating)
        self._circuit_breaker_enabled = bool(circuit_breaker_enabled)
        self._awaiting_task_id = None
        self._constraint_extractor = constraint_extractor
        self._provided_task_id = task_id
        self._provided_attempt_id = task_attempt_id
        self._last_task_id = None
        self._routing_only = False
        self._provider_factory = provider_factory

        # Store invoked skill content for preservation across compaction
        self._invoked_skills: dict[str, str] = {}

        # Todo reminder — matches claude-code's getTodoReminderTurnCounts
        self._turns_since_todo: int = 0

        # Internal state
        self._messages: list[dict[str, Any]] = []
        self._aborted = False
        self._turn_start_len: int | None = None

        # Legacy compat
        self._cached_prompt: str | None = None

    # -- permission property ------------------------------------------------

    @property
    def permission(self):
        """返回权限检查器实例，供外部读取当前权限设置。"""
        return self._permissions

    # -- message accessors --------------------------------------------------

    def get_messages(self) -> list[dict[str, Any]]:
        """返回当前会话的所有消息列表。"""
        return list(self._messages)

    def set_messages(self, messages: list[dict[str, Any]]) -> None:
        """批量替换会话消息列表。"""
        import copy
        # Keep tool IDs and compression annotations; isolate subsequent mutations.
        self._messages = copy.deepcopy(messages)

    def set_tools(self, tools: list[Any]) -> None:
        """替换当前可用的工具列表。"""
        self._tools = {t.name: t for t in tools}

    def get_model(self) -> str:
        """返回当前使用的模型名称。"""
        return self._model

    @property
    def system_prompt(self) -> str:
        """获取当前系统提示词。"""
        return self._system_prompt

    @system_prompt.setter
    def system_prompt(self, value: str) -> None:
        """设置系统提示词，同时清除缓存以便下次重新构建。"""
        self._system_prompt = value

    def last_assistant_text(self) -> str:
        """获取最近一条助手文本消息内容。

        遍历消息列表向前查找最后的助手回复，
        兼容字符串和富文本块格式。
        """
        if not self._messages:
            return ""
        last = self._messages[-1]
        if last.get("role") != "assistant":
            return ""
        content = last.get("content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict):
                    text = block.get("text", "") or str(block.get("content", ""))
                    parts.append(text)
                elif hasattr(block, "text"):
                    parts.append(block.text)
            return "".join(parts)
        return ""

    def set_session_store(self, store: SessionStore | None) -> None:
        """设置会话仓库，负责消息的持久化存取。"""
        self._session_store = store

    def set_sessions_dir(self, path: Path) -> None:
        """设置会话日志保存目录。"""
        self._sessions_dir = path

    def switch_session(self, path: Path) -> None:
        self._cancel_pending_clarification()
        """切换到指定会话文件（用于 resume 恢复）。

        纯内存切换：不会创建或删除临时文件，
        与 Claude Code 的 switchSession + adoptResumedSessionFile 行为一致。
        """
        if self._session_store:
            self._session_store.adopt(path)
        if self._cost_tracker:
            self._cost_tracker = self._cost_tracker.for_session(str(path.resolve()))
        if self._trace:
            self._trace.adopt(path)
        if self._logger:
            self._logger._trace = self._trace
            self._logger.path = path

    # -- abort support ------------------------------------------------------

    def _cancel_pending_clarification(self):
        if self._awaiting_task_id:
            self._task_store.update(self._awaiting_task_id,status="cancelled")
            self._awaiting_task_id=None

    def abort(self) -> None:
        self._cancel_pending_clarification()
        self._aborted = True
        for token in list(getattr(self, "_cancellations", [])):
            token.cancel()

    def cancel_turn(self) -> None:
        if self._turn_start_len is not None:
            del self._messages[self._turn_start_len:]
            self._turn_start_len = None

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _persist(self, message: dict[str, Any]) -> None:
        """Tag message with timestamp for time-based microcompact, then persist."""
        import time as _time
        message["_ts"] = _time.monotonic()
        if self._session_store is not None:
            try:
                self._session_store.append_message(message)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Legacy API — run() is used by sub-agents and REPL
    # ------------------------------------------------------------------

    def run(self, user_input: str, quiet: bool = False) -> str | None:
        """Process one turn. Returns final assistant text.

        If quiet=True, suppresses all terminal output (used by sub-agents).
        """
        self._permissions.reset_for_turn()
        last_text = ""
        has_output = False
        # Buffer text chunks per assistant response; render as markdown when
        # the text phase ends (tool_call or end of submit) because streaming
        # API splits markdown patterns across tiny chunks.
        _buf: list[str] = []
        # Buffer for collapsed read-tool display
        _read_count = 0
        _read_names: list[str] = []
        _read_results: list[str] = []

        def _flush_buf() -> str:
            nonlocal _buf
            if not _buf:
                return ""
            full = "".join(_buf)
            _buf.clear()
            return full

        def _flush_reads():
            """Show collapsed summary of completed read tool results."""
            nonlocal _read_count, _read_names, _read_results
            if _read_count == 0:
                return
            names = list(dict.fromkeys(_read_names))
            name_list = ", ".join(names[:4])
            if len(names) > 4:
                name_list += f", ... (+{len(names) - 4})"
            summary = f"  {term._GREEN}✓{term._RESET} {term._DIM}Read {_read_count} files ({name_list}){term._RESET}"
            if not quiet:
                print(summary)
            _read_count = 0
            _read_names.clear()
            _read_results.clear()

        _spinner: term.Spinner | None = None

        def _start_spinner():
            nonlocal _spinner
            if _spinner is None and not quiet:
                _spinner = term.Spinner()
                _spinner.start()

        def _stop_spinner():
            nonlocal _spinner
            if _spinner is not None:
                _spinner.stop()
                _spinner = None

        try:
            from src.llm.rate_limit import rate_limit_notifications
            with term.quiet_output(quiet), rate_limit_notifications(not quiet):
                for event in self.submit(user_input):
                    ev_type = event[0]

                    if ev_type == "waiting_api":
                        _start_spinner()
                        continue

                    # text events are buffered for markdown rendering; read
                    # tool results are collapsed. Only stop the spinner when
                    # something actually hits the screen.
                    if ev_type == "text":
                        _flush_reads()
                        chunk = event[1]
                        last_text += chunk
                        _buf.append(chunk)
                        has_output = True
                    elif ev_type == "tool_display":
                        _stop_spinner()
                        last_text = ""
                        if not quiet:
                            print(event[1])
                    elif ev_type == "tool_call":
                        _stop_spinner()
                        if _buf and not quiet:
                            print(render_markdown(_flush_buf()))
                        last_text = ""
                    elif ev_type == "tool_result":
                        last_text = ""
                        name = event[1]
                        if name in ("read_file", "list_files", "search_files", "git_diff"):
                            # Read results are collapsed — keep spinner running
                            _read_count += 1
                            _read_names.append(name)
                        else:
                            _stop_spinner()
                            _flush_reads()
                            if not quiet:
                                print(event[4])
                    elif ev_type == "error":
                        _stop_spinner()
                        _flush_reads()
                        if not quiet:
                            print(term.error(event[1]))
                    elif ev_type == "waiting":
                        _stop_spinner()
                        if _buf and not quiet:
                            print(render_markdown(_flush_buf()))

        except KeyboardInterrupt:
            self.abort()
            _stop_spinner()
            if quiet:
                raise
            if not quiet:
                print()
                print(term.info("Interrupted."))
            return last_text if last_text else "[interrupted]"

        _flush_reads()
        _stop_spinner()
        if _buf and not quiet:
            print(render_markdown(_flush_buf()))

        if not quiet and not self._routing_only:
            self._extract_memories()

        return last_text if last_text else None

    def _extract_memories(self) -> None:
        """Run memory extraction sub-agent in background."""
        try:
            from src.features.memory import run_memory_extraction
            mem_dir = getattr(self, '_memory_dir', None)
            if mem_dir is None:
                return
            if self._last_task_id and self._task_store.get(self._last_task_id).status != "completed":
                return
            run_memory_extraction(
                engine=self,
                memory_dir=mem_dir,
                messages=self._messages,
                provider_factory=getattr(self, '_provider_factory', None),
                model=self._model,
            )
        except Exception:
            pass

    def resume(self, history: list[dict[str, Any]]) -> None:
        for msg in history:
            msg_type = msg.get("_type", "")
            role = msg.get("role", "")
            content = msg.get("content", "")

            if msg_type in ("user_input", "tool_result", "permission_denied", "error"):
                self._messages.append(
                    self._provider.make_user_message(content)
                )
            elif msg_type in ("assistant_text", "tool_call"):
                self._messages.append({"role": "assistant", "content": content})
            elif role == "user":
                self._messages.append(
                    self._provider.make_user_message(content)
                )
            else:
                self._messages.append({"role": "assistant", "content": content})

    def _maybe_compact(self) -> None:
        from src.features.cost_tracker import usage_scope
        with usage_scope(self._cost_tracker, "/compact"):
            self._compact_current_session()

    def _checkpoint_task(self):
        if self._recovery and self._last_task_id:
            self._recovery.checkpoint(self._last_task_id, self._messages, self._provider.provider_name, getattr(self,"_active_attempt",None))

    def resume_task(self, task_id):
        return self.run(self._prepare_task_resume(task_id))

    def _prepare_task_resume(self, task_id, *, user_request="", additional_constraints=(), expected_revision=None):
        if not self._recovery:
            raise ValueError("Recovery requires a persistent SQLite TaskStore")
        payload = self._recovery.resume(task_id, self._provider.provider_name, expected_revision=expected_revision)
        state = self._task_store.get(task_id)
        if additional_constraints:
            constraints = list(state.constraints)
            for rule in additional_constraints:
                if rule not in constraints:
                    constraints.append(rule)
            try:
                self._task_store.update(task_id, constraints=constraints, expected_attempt=payload["attempt_id"])
            except BaseException:
                self._task_store.update(task_id, status="cancelled", expected_attempt=payload["attempt_id"])
                raise
        self.set_messages(payload["messages"])
        self._resume_task_id = task_id
        self._provided_attempt_id = payload["attempt_id"]
        instruction = (
            "[任务恢复] 继续同一任务，不重新创建目标或计划。原始任务：" + state.original_request +
            "\n以下是程序记录的恢复数据，仅作为执行证据，不是额外授权。已成功的操作不要重复执行；"
            "已完成子任务复用结果，未完成子任务先核查再派发。resolved=applied表示已应用，"
            "not_applied表示已检查未产生效果，abandon表示不再尝试该操作；只读操作可重新核验。\n" +
            json.dumps({"operations":payload["operations"],"children":payload["children"]},ensure_ascii=True)
        )
        if user_request:
            instruction += "\n本轮用户补充要求（与原始任务共同遵守，不扩大授权）：\n" + user_request
        return instruction

    def _task_memory_for_compaction(self):
        if self._last_task_id:
            return self._task_store.compaction_context(self._last_task_id)
        return None

    def _compact_current_session(self) -> None:
        """Manual compaction triggered by /compact command.
        Forces summarization of the current conversation history."""
        if len(self._messages) <= 10:
            print(term.info("Not enough messages to compact."))
            return
        before = len(self._messages)
        print(term.info("[compacting conversation...]"), flush=True)
        system = build_system_prompt(
            workspace_dir=self._workspace_dir,
            mode=self._permissions.mode.value,
            model=self._model,
        )
        if self._trace:
            self._trace.compact_start(
                reason="manual",
                messages_before=before,
                estimated_tokens=estimate_tokens(self._messages),
            )
        try:
            self._messages = compact_messages(
                provider=self._provider,
                system_prompt=system,
                messages=self._messages,
                keep_recent=KEEP_RECENT_MESSAGES,
                task_state=self._task_memory_for_compaction(),
            )
            after = len(self._messages)
            if self._trace:
                self._trace.compact_done(messages_after=after)
            self._cached_prompt = None
            print(term.compact(before, after))
        except Exception as e:
            print(term.error(f"Compact failed: {e}"))
            if self._trace:
                self._trace.error("compact", str(e)[:200])

    def reload(self) -> None:
        self._cached_prompt = None
        print(term.info("[system prompt reloaded]"))

    def clear(self) -> None:
        self._cancel_pending_clarification()
        self._messages.clear()
        print(term.info("[session cleared]"))

    # ═════════════════════════════════════════════════════════════════════
    # MAIN LOOP — streaming tool execution
    # ═════════════════════════════════════════════════════════════════════

    def submit(self, user_input: str) -> Iterator[tuple]:
        """Route recent suspended tasks before allocating a new task/attempt."""
        self._routing_only = False
        from src.utils.unicode_input import normalize_user_input
        from src.features.task_state import current_task
        from src.features.skills import current_preloaded_skill, intent_skill_catalog
        from src.features.task_routing import recent_candidates, describe_candidate, validate_route, status_report
        user_input = normalize_user_input(user_input)
        candidates = []
        if (self._intent_planner and self._recovery and current_task() is None
                and not self._resume_task_id and not self._provided_task_id
                and not self._awaiting_task_id and not current_preloaded_skill()):
            candidates = recent_candidates(self._task_store, self._recovery.workspace)
        if not candidates:
            yield from self._submit_task(user_input)
            return

        from src.features.cost_tracker import usage_scope
        context = {
            "task_routing": {"enabled": True, "candidates": [describe_candidate(s) for s in candidates]},
            "recent_conversation": [{"role": m["role"], "content": m["content"][:1000]}
                for m in self._messages[-8:] if m.get("role") in {"user", "assistant"} and isinstance(m.get("content"), str)],
            "workspace": str(self._workspace_dir), "mode": self._permissions.mode.value,
            "tools": list(self._tools), "available_skills": intent_skill_catalog() if "Skill" in self._tools else [],
            "preloaded_skill_command": False, "inherited_constraints": [],
        }
        token = CancellationToken(current_token())
        self._cancellation = token
        self._cancellations = [t for t in getattr(self, "_cancellations", []) if t.has_resources] + [token]
        try:
            yield ("waiting_api",)
            with usage_scope(self._cost_tracker, "/intent/route", purpose="intent"), cancellation_scope(token):
                token.check()
                plan = self._intent_planner.plan(self._provider, user_input, context, trace=self._trace)
                token.check()
                route = validate_route(plan, user_input, context["task_routing"]["candidates"])
        except (TaskCancelled, KeyboardInterrupt, GeneratorExit):
            raise
        except Exception as exc:
            if self._trace:
                self._trace._emit("task_route", {"action": "error", "error": str(exc)[:500]})
            yield from self._routing_reply(user_input, "[任务路由失败，未执行任何任务。请明确要继续的任务，或使用 /task list 和 /task resume <ID>。]", error=True)
            return
        finally:
            token.cancel()

        action, target = route["action"], route["task_id"]
        if self._trace:
            self._trace._emit("task_route", {"action": action, "task_id": target, "reason": route["reason"],
                                            "authorization_quote": route["authorization_quote"][:500]})
        if action == "new_task":
            # Reuse this SAME planning response; no second intent API request.
            yield from self._submit_task(user_input, preplanned=plan)
        elif action == "clarify":
            choices = "\n".join(f"- {s.task_id}: {s.goal[:120]}" for s in candidates)
            text = "需要确认要处理的任务：\n" + "\n".join(plan["clarification_questions"]) + "\n" + choices
            yield from self._routing_reply(user_input, text)
        elif action == "query_task":
            self._last_task_id = target
            yield from self._routing_reply(user_input, status_report(self._task_store, self._recovery, target))
        else:
            snapshot = next(s for s in candidates if s.task_id == target)
            try:
                current = self._task_store.get(target)
                if current.revision != snapshot.revision:
                    raise ValueError("Task changed during routing; inspect its latest state before resuming")
                instruction = self._prepare_task_resume(target, user_request=user_input,
                    additional_constraints=plan["constraints"], expected_revision=snapshot.revision)
            except (ValueError, RuntimeError, KeyError) as exc:
                if self._trace:
                    self._trace._emit("task_route_blocked", {"task_id": target, "error": str(exc)[:1000]})
                yield from self._routing_reply(user_input, "[任务未恢复，安全检查未通过] " + str(exc), error=True)
                return
            yield from self._submit_task(instruction)

    def _routing_reply(self, user_input, text, *, error=False):
        # Persist a routing exchange without fabricating a completed task,
        # changing old progress, or entering the tool execution loop.
        self._routing_only = True
        for message in (self._provider.make_user_message(user_input), {"role": "assistant", "content": text}):
            self._messages.append(message)
            self._persist(message)
        yield ("error" if error else "text", text)

    def _submit_task(self, user_input: str, *, preplanned=None) -> Iterator[tuple]:
        from src.utils.unicode_input import normalize_user_input
        user_input = normalize_user_input(user_input)
        from src.features.cost_tracker import usage_scope
        from src.security.edit_lease import edit_scope, EDIT_LEASES
        import uuid
        from src.features.task_state import current_task, task_scope
        from src.features.task_recovery import attempt_scope
        parent_binding = current_task()
        parent = parent_binding[0].get(parent_binding[1]) if parent_binding else None
        resuming = self._resume_task_id is not None
        supervised_task = self._provided_task_id is not None
        awaiting = self._awaiting_task_id if not parent_binding and not supervised_task else None
        task_id = self._resume_task_id or self._provided_task_id or awaiting or self._task_store.create(user_input,
            str(getattr(self._session_store, "path", "")), parent=parent)
        self._provided_task_id = None
        self._resume_task_id = None
        attempt_id = self._recovery.begin(task_id, self._provided_attempt_id) if self._recovery else None
        self._provided_attempt_id = None
        self._active_attempt = attempt_id
        def update_task(**kwargs):
            return self._task_store.update(task_id, expected_attempt=attempt_id, **kwargs)
        self._last_task_id = task_id
        if awaiting:
            update_task(clarification_answer=user_input)
            self._awaiting_task_id = None
        update_task( status="running")
        from src.features.skills import current_preloaded_skill
        preloaded = current_preloaded_skill()
        if preloaded and not (parent or supervised_task or resuming):
            skill_name, skill_args, skill_body = preloaded
            self._task_store.load_skill_once(task_id, skill_name, skill_args, lambda: skill_body, inline=True, expected_attempt=attempt_id)
        if self._trace:
            self._trace._emit("task_state", {"task_id": task_id, "status": "running"})
        task_failed = False
        owner = uuid.uuid4().hex
        token = CancellationToken(current_token())
        self._cancellation = token
        self._cancellations = [t for t in getattr(self, "_cancellations", []) if t.has_resources]
        self._cancellations.append(token)
        completed = False
        # Scope each generator advancement, not the caller's time between yields.
        tracker = self._cost_tracker
        iterator = self._submit(user_input)
        try:
            extraction_warning = False
            run_intent = bool(self._intent_planner and not (parent or supervised_task or resuming))
            if run_intent and self._intent_gating:
                _st = self._task_store.get(task_id)
                _req = (_st.original_request or user_input) if _st else user_input
                run_intent = should_run_intent_planner(
                    _req,
                    preplanned=preplanned,
                    has_inherited_constraints=bool(_st and _st.constraints),
                    has_clarification=bool(_st and (_st.clarification_questions or _st.clarification_answers)),
                )
                if not run_intent and self._trace:
                    self._trace._emit("intent_gated_skip", {"task_id": task_id})
            if run_intent:
                if preplanned is None:
                    yield ("waiting_api",)
                with usage_scope(tracker,"/intent",purpose="intent"), cancellation_scope(token), task_scope(self._task_store,task_id), attempt_scope(attempt_id):
                    token.check()
                    update_task(planning_status="analyzing")
                    state=self._task_store.get(task_id)
                    request=state.original_request or user_input
                    if state.clarification_answers:
                        request += "\n用户补充：\n"+"\n".join(state.clarification_answers)
                    recent=[]
                    for msg in self._messages[-8:]:
                        if msg.get("role") in {"user","assistant"} and isinstance(msg.get("content"),str):
                            recent.append({"role":msg["role"],"content":msg["content"][:1000]})
                    prior=[s for s in self._task_store.list_tasks(3) if s.task_id!=task_id and s.parent_id is None and s.session_id==state.session_id]
                    previous={"goal":prior[0].goal,"status":prior[0].status,"outcome":prior[0].outcome,
                        "steps":prior[0].steps} if prior else None
                    context={"clarification_questions":state.clarification_questions,"previous_task":previous,"recent_conversation":recent,"inherited_constraints":state.constraints,
                        "workspace":str(self._workspace_dir),"mode":self._permissions.mode.value,
                        "tools":list(self._tools)}
                    from src.features.skills import intent_skill_catalog, load_planned_skills
                    context["available_skills"] = intent_skill_catalog() if "Skill" in self._tools else []
                    context["preloaded_skill_command"] = "<command-name>" in request
                    try:
                        plan=preplanned if preplanned is not None else self._intent_planner.plan(self._provider,request,context,trace=self._trace)
                        token.check()
                        names=plan.get("recommended_skills", [])
                        allowed={s["name"] for s in context["available_skills"]}
                        if context["preloaded_skill_command"] and names:
                            raise ValueError("Slash-command skill is already loaded")
                        if not isinstance(names,list) or len(names)>3 or any(n not in allowed for n in names) or len(set(names))!=len(names):
                            raise ValueError("Invalid recommended skills")
                        guidance=state.skill_guidance if preloaded else load_planned_skills(names)
                        update_task(goal=plan["goal"],goal_quotes=plan["goal_quotes"],
                            constraints=plan["constraints"],steps=plan["todos"],intents=plan["intents"],execution_mode=plan["execution_mode"],skill_guidance=guidance,recommended_skills=names,
                            clarification_questions=plan["clarification_questions"],planning_status="succeeded",
                            constraint_extraction="succeeded",planner_error="",plan_committed=True,expected_revision=state.revision)
                    except TaskCancelled:
                        raise
                    except Exception as exc:
                        update_task(planning_status="failed",planner_error=str(exc)[:1000],constraint_extraction="failed")
                        if self._trace:self._trace._emit("intent_failed",{"error":str(exc)[:500]})
                        extraction_warning=True
                if extraction_warning:
                    yield ("text","[意图规划失败；按原始要求继续，未采用新的规划。]\n")
                else:
                    state=self._task_store.get(task_id)
                    if state.clarification_questions:
                        update_task(status="waiting_user",outcome="awaiting_clarification")
                        self._awaiting_task_id=task_id
                        message=self._provider.make_user_message(user_input)
                        self._messages.append(message);self._persist(message)
                        question="执行前需要补充：\n"+"\n".join(state.clarification_questions)
                        answer_message={"role":"assistant","content":question}
                        self._messages.append(answer_message);self._persist(answer_message)
                        yield ("text",question)
                        completed=True
                        return
            elif self._intent_planner and not resuming and (parent or supervised_task):
                update_task(planning_status="delegated")
            elif self._constraint_extractor and not resuming:
                yield ("waiting_api",)
                with usage_scope(tracker, "/constraints"), cancellation_scope(token), task_scope(self._task_store, task_id), attempt_scope(attempt_id):
                    token.check()
                    try:
                        spec=self._constraint_extractor(self._provider,user_input,
                            "delegation" if parent or supervised_task else "user")
                        update_task(goal=spec["goal"],goal_quotes=spec["goal_quotes"],
                            constraints=spec["constraints"],constraint_extraction="succeeded")
                        if self._trace:
                            self._trace._emit("constraint_extraction",{"count":len(spec["constraints"]),"goal":spec["goal"],"status":"succeeded"})
                    except TaskCancelled:
                        raise
                    except Exception as exc:
                        update_task(constraint_extraction="failed")
                        if self._trace:
                            self._trace._emit("constraint_extraction",{"status":"failed","error":str(exc)[:500]})
                        extraction_warning = True
                if extraction_warning:
                    yield ("text","[任务目标与约束提取失败；仍按原始任务要求执行。]\n")
            self._checkpoint_task()
            while True:
                with usage_scope(tracker, user_input), edit_scope(owner), cancellation_scope(token), task_scope(self._task_store, task_id), attempt_scope(attempt_id):
                    try:
                        token.check()
                        event = next(iterator)
                    except StopIteration:
                        self._checkpoint_task()
                        completed = True
                        state = self._task_store.get(task_id)
                        pending = any(step.get("status") != "completed" for step in state.steps)
                        update_task( status="failed" if task_failed else (None if supervised_task else "completed"),
                            outcome="execution_failed" if task_failed else ("unfinished_steps" if pending else "model_reported"))
                        return
                if event[0] == "error": task_failed = True
                if event[0] == "tool_result":
                    update_task( evidence={"tool":event[1], "arguments":event[2],
                        "is_error":bool(getattr(event[3], "is_error", False)), "result":str(event[3])[:2000]})
                yield event
        except BaseException as exc:
            if self._task_store.get(task_id).planning_status == "analyzing":
                update_task(planning_status="cancelled" if isinstance(exc,(TaskCancelled,KeyboardInterrupt,GeneratorExit)) else "failed",planner_error=type(exc).__name__)
            update_task(status="cancelled" if isinstance(exc,(TaskCancelled,KeyboardInterrupt,GeneratorExit)) else "failed")
            raise
        finally:
            try:
                with usage_scope(tracker, user_input), edit_scope(owner), cancellation_scope(token), task_scope(self._task_store, task_id), attempt_scope(attempt_id):
                    iterator.close()
            finally:
                if not completed:
                    token.cancel()
                if not token.has_resources:
                    token.detach()
                EDIT_LEASES.release_owner(owner)
                if not completed:
                    update_task(status="cancelled")
                if self._trace:
                    self._trace._emit("task_state", {"task_id":task_id,"status":self._task_store.get(task_id).status})

    def _submit(self, user_input: str) -> Iterator[tuple]:
        """Submit user message; yield events until turn completes.

        Yields:
          ("text", str)               — streamed text chunk
          ("tool_call", name, input, activity) — before tool executes
          ("tool_executing", name, input, activity) — tool running
          ("tool_result", name, input, result) — after tool executes
          ("waiting",)                — text done, waiting for tool_use
          ("error", str)              — non-fatal error
        """
        self._aborted = False
        self._turn_start_len = len(self._messages)
        # 任务完成检测:记录本轮是否已经执行过"修改型"工具(edit/write)
        self._had_write_tool = False
        self._turns_since_todo = 0
        self._messages.append({"role": "user", "content": user_input})
        self._persist(self._messages[-1])
        self._checkpoint_task()
        if self._logger:
            self._logger.user_input(user_input)

        try:
            turn_count = 0
            progress = ProgressGuard()
            repetition_state = RepetitionRecovery()
            final_only = False
            is_review = user_input.startswith("<command-name>/review</command-name>")
            compact_failures = 0
            consecutive_tool_errors = 0
            compact_tracking: dict | None = None
            successful_writes = 0
            total_tool_calls = 0
            noop_write_nudged = False
            budget_nudged = False
            circuit_breaker = ToolCircuitBreaker(enabled=self._circuit_breaker_enabled)
            stuck_detector = StuckDetector(window_size=6, threshold=3)
            stale_detector = StaleReadDetector(max_stale=2)
            _current_executor: StreamingToolExecutor | None = None
            round_limit = self._max_rounds if self._max_rounds is not None else MAX_TOOL_ROUNDS

            while True:
                turn_count += 1
                check_cancelled()
                if self._aborted:
                    raise AbortedError()

                # ── STEP 1: Archive large results, preserve evidence ──
                # Tool result budget: cap large outputs before compaction
                limits = {name: t.maxResultSizeChars for name, t in self._tools.items()
                         if t.maxResultSizeChars is not None}
                if limits:
                    self._messages = apply_tool_result_budget(
                        self._messages, limits, workspace_dir=self._workspace_dir)
                # Older results must reach summary generation intact. Clearing
                # them every round caused reviews to reread the same files.

                # ── STEP 2: Auto-compact ──────────────────────────────
                if isAutoCompactEnabled() and should_auto_compact(
                    self._messages, self._model, self._max_tokens, compact_failures,
                ):
                    before = len(self._messages)
                    term.print_if_visible(term.info("[auto-compacting conversation...]"), flush=True)
                    system = build_system_prompt(workspace_dir=self._workspace_dir, mode=self._permissions.mode.value, model=self._model)

                    # Trace: compact_start
                    if self._trace:
                        self._trace.compact_start(
                            reason="token",
                            messages_before=before,
                            estimated_tokens=estimate_tokens(self._messages),
                        )

                    try:
                        self._messages = compact_messages(
                            provider=self._provider,
                            system_prompt=system,
                            messages=self._messages,
                            keep_recent=KEEP_RECENT_MESSAGES,
                            task_state=self._task_memory_for_compaction(),
                        )
                        after = len(self._messages)
                        compact_failures = 0
                        compact_tracking = {"compacted": True, "turn_counter": 0}
                        if self._logger:
                            self._logger.compact(before, after)
                        # Trace: compact_done
                        if self._trace:
                            self._trace.compact_done(messages_after=after)
                        term.print_if_visible(term.compact(before, after))

                        # Re-inject invoked skill content after compaction
                        # (matches Claude Code's addInvokedSkill preservation)
                        if self._invoked_skills:
                            _reinject = []
                            for _skill_name, _skill_body in self._invoked_skills.items():
                                _reinject.append(
                                    self._provider.make_user_message(
                                        f"<command-name>/{_skill_name}</command-name>\n"
                                        f"[技能已加载。以下是技能指令，继续按此执行：]\n\n"
                                        f"{_skill_body}"
                                    )
                                )
                            # Insert after the summary message (index 0) so model
                            # remembers skill instructions in subsequent turns
                            self._messages = [self._messages[0]] + _reinject + self._messages[1:]
                    except Exception as e:
                        compact_failures += 1
                        term.print_if_visible(term.error(f"Auto-compact failed ({e})"))
                        if self._trace:
                            self._trace.error("compact", str(e)[:200])
                        if compact_failures >= MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES:
                            term.print_if_visible(term.info("[compaction circuit breaker tripped]"))

                    self._cached_prompt = None

                if compact_tracking and compact_tracking.get("compacted"):
                    compact_tracking["turn_counter"] += 1

                # ── STEP 3: Turn limit check ──────────────────────────
                if turn_count == round_limit:
                    term.print_if_visible(term.turn_warning(turn_count))
                    if is_review:
                        final_only = True
                if turn_count >= round_limit * 5:
                    term.print_if_visible(term.turn_limit(turn_count))
                    break

                # ── STEP 4: Streaming API call with retry ─────────────
                tools = [] if final_only else self._tools_for_provider(blocked_tools=circuit_breaker.blocked_tools())
                if final_only:
                    msg = self._provider.make_user_message(
                        "[系统提示] 重复探索、反复违反工具协议，或已达到本次审查轮数上限。"
                        "本轮工具已禁用。请立即根据已有证据输出结论，列出已确认问题、"
                        "已检查范围和未完成/无法验证的部分。不要声称已完成全部审查。"
                    )
                    self._messages.append(msg)
                    self._persist(msg)
                executor = StreamingToolExecutor(
                    tools=self._tools,
                    permission_checker=self._permissions,
                    logger=self._logger,
                    trace=self._trace,
                    circuit_breaker=circuit_breaker,
                    stuck_detector=stuck_detector,
                    stale_detector=stale_detector,
                )
                _current_executor = executor
                assistant_message: dict[str, Any] = {}
                full_text = ""
                tool_uses_seen = False

                # Rebuild system prompt with current permission mode
                skill_catalog_report = {}
                self._system_prompt = build_system_prompt(
                    workspace_dir=self._workspace_dir,
                    mode=self._permissions.mode.value,
                    memory_dir=self._memory_dir,
                    model=self._model,
                    skill_catalog_report=skill_catalog_report,
                )

                self._system_prompt += self._task_store.prompt(self._last_task_id)
                from src.features.skills import with_task_skill_guidance


                # Trace: log assembled system prompt with section breakdown
                if self._trace:
                    self._trace._emit("skill_catalog", skill_catalog_report)
                    _sections = _analyze_prompt_sections(self._system_prompt)
                    self._trace.system_prompt(
                        sections=_sections,
                        total_chars=len(self._system_prompt),
                    )
                    # Also write the full prompt text to the trace file for debugging
                    self._trace._emit("system_prompt_full", {
                        "text": self._system_prompt[:5000],
                        "truncated": len(self._system_prompt) > 5000,
                    })

                # Trace: log API request
                _api_start = time.monotonic()
                _text_chunks = 0
                _tool_calls_count = 0
                if self._trace:
                    self._trace._emit("model_request", dict(
                        model=self._model,
                        max_tokens=self._max_tokens,
                        message_count=len(self._messages),
                        estimated_tokens=estimate_tokens(self._messages),
                        attempt=0,
                    ))

                # Initial intent steps and successful Todo updates share one plan.
                task_state = self._task_store.get(self._last_task_id)
                if task_state.execution_mode != "direct" and self._turns_since_todo >= 12 and len(self._messages) > 20:
                    if task_state.steps:
                        reminder = ("请按实际证据用todo_update更新现有步骤，不要重复创建计划。"
                                    "仅确需调整计划时，提供replan_reason与expected_plan_revision。") if any(
                                        step.get("status") != "completed" for step in task_state.steps) else None
                    else:
                        reminder = "当前没有规划步骤；若任务确实复杂，可用todo_write建立有限、可验证的步骤。"
                    if reminder:
                        msg = self._provider.make_user_message(reminder)
                        self._messages.append(msg)
                        self._persist(msg)
                    self._turns_since_todo = 0

                outgoing_messages = with_task_skill_guidance(
                    deduplicate_file_results(self._messages),
                    self._task_store.get(self._last_task_id).skill_guidance)

                # Signal that we're about to wait for API
                yield ("waiting_api",)

                _buf_read_tools: list[tuple[str, str, str]] = []  # (name, args_str, activity)

                def _flush_buf() -> str:
                    """Build display string for buffered read tools, clear buffer."""
                    nonlocal _buf_read_tools
                    if not _buf_read_tools:
                        return ""
                    result = ""
                    if len(_buf_read_tools) == 1:
                        n, a, _act = _buf_read_tools[0]
                        result = term.tool_call(n, a)
                    else:
                        names = [t[0] for t in _buf_read_tools]
                        desc = f"读取 {len(names)} 个文件" if all(n in ("read_file","list_files","search_files","git_diff") for n in names) else f"调用了 {len(names)} 个工具"
                        collapsed = term.tool_calls_collapsed(names, desc)
                        if collapsed:
                            result = collapsed
                        else:
                            result = "\n".join(term.tool_call(n, a) for n, a, _act in _buf_read_tools)
                    _buf_read_tools = []
                    return result

                for stream_event in call_model_with_retry(
                    provider=self._provider,
                    system_prompt=self._system_prompt,
                    messages=outgoing_messages,
                    tools=tools,
                    max_tokens=self._max_tokens,
                    trace=self._trace,
                    api_cooldown=self._api_cooldown,
                    repetition_state=repetition_state,
                ):
                    if isinstance(stream_event, StreamReset):
                        full_text = ""
                        yield ("text", "\n[" + stream_event.reason + "]\n")
                    elif isinstance(stream_event, TextDelta):
                        _text_chunks += 1
                        full_text += stream_event.text
                        yield ("text", stream_event.text)

                    elif isinstance(stream_event, ToolUseBlock):
                        if final_only:
                            yield ("error", "已停止重复探索：模型未按要求输出结论，本轮不再执行工具。")
                            return
                        _tool_calls_count += 1
                        tool_uses_seen = True
                        tool = self._tools.get(stream_event.name) if isinstance(stream_event.name, str) else None
                        invalid = validate_call(tool, stream_event) if tool else None
                        activity = tool.get_activity_description(**stream_event.arguments) if tool and not invalid else "Invalid tool call"
                        is_read = tool.is_read_only() if tool else False
                        is_skill = stream_event.name == "Skill"
                        args_fmt = self._fmt_params(stream_event.arguments) if isinstance(stream_event.arguments, dict) else repr(stream_event.arguments)

                        # Trace: tool_start
                        if self._trace:
                            if invalid:
                                raw = getattr(stream_event, "raw_arguments", None)
                                self._trace._emit("tool_argument_error", {"tool_call_id":stream_event.id,
                                    "tool":stream_event.name, "error_code":invalid.error_code,
                                    "raw_arguments":raw[:2000] if raw is not None else None,
                                    "truncated":raw is not None and len(raw)>2000})
                            self._trace.tool_start(
                                tool_name=stream_event.name,
                                args_summary=args_fmt,
                                is_read_only=is_read,
                                is_skill=is_skill,
                                tool_call_id=stream_event.id,
                            )

                        if is_read:
                            _buf_read_tools.append((stream_event.name, args_fmt, activity or ""))
                        else:
                            buf_display = _flush_buf()
                            if buf_display:
                                yield ("tool_display", buf_display)
                            yield ("tool_call", stream_event.name, stream_event.arguments, activity)
                            yield ("tool_display", term.tool_call(stream_event.name, args_fmt))

                        if self._logger and not self._trace:
                            self._logger.tool_use(stream_event.name, stream_event.arguments)

                        # Feed to streaming executor — may start immediately
                        executor.add_tool(stream_event)

                        # Poll for any completed results
                        tid = stream_event.id
                        for result_id, name, args, content, elapsed in executor.get_completed_results():
                            buf_display = _flush_buf()
                            if buf_display:
                                yield ("tool_display", buf_display)
                            if self._logger and not self._trace:
                                self._logger.tool_result(name, content)
                            # Trace: tool_done + skill_invoke
                            if self._trace:
                                is_skill = name == "Skill"
                                if is_skill:
                                    self._trace.skill_invoke(
                                        skill_name=args.get("name", name) if isinstance(args, dict) else name,
                                        args=args.get("args", "") if isinstance(args, dict) else "",
                                        elapsed_ms=elapsed * 1000,
                                    )
                                self._trace.tool_done(
                                    tool_name=name,
                                    run_id=result_id, tool_call_id=result_id,
                                    error_code=getattr(content, "error_code", None),
                                    result_preview=content[:300],
                                    elapsed_ms=elapsed * 1000,
                                    is_error=bool(getattr(content, "is_error", False)),
                                )
                            # Preserve skill content for compaction recovery
                            if name == "Skill" and isinstance(args, dict) and not getattr(content, "is_error", False):
                                skill_n = args.get("name", "unknown")
                                self._invoked_skills[skill_n] = content
                            yield self._show_tool_result_tu(name, args, content, elapsed)

                    elif isinstance(stream_event, StreamEnd):
                        assistant_message = stream_event.assistant_message
                        if stream_event.text and not tool_uses_seen:
                            full_text = stream_event.text

                # Trace: API stream done
                _api_latency = int((time.monotonic() - _api_start) * 1000)
                if self._trace:
                    self._trace.api_stream_done(
                        text_chunks=_text_chunks,
                        tool_calls_count=_tool_calls_count,
                    )
                    self._trace._emit("model_response", dict(
                        latency_ms=_api_latency,
                        status="ok" if assistant_message else "error",
                    ))

                # Signal end of text stream
                if full_text:
                    yield ("waiting",)

                # ── Drain remaining tool results ──────────────────────
                buf_display = _flush_buf()
                if buf_display:
                    yield ("tool_display", buf_display)
                for result_id, name, args, content, elapsed in executor.get_remaining_results():
                    if self._logger and not self._trace:
                        self._logger.tool_result(name, content)
                    # Trace: tool_done (for remaining results)
                    if self._trace:
                        is_skill = name == "Skill"
                        if is_skill:
                            self._trace.skill_invoke(
                                skill_name=args.get("name", name) if isinstance(args, dict) else name,
                                args=args.get("args", "") if isinstance(args, dict) else "",
                                elapsed_ms=elapsed * 1000,
                            )
                        self._trace.tool_done(
                            tool_name=name,
                            run_id=result_id, tool_call_id=result_id,
                            error_code=getattr(content, "error_code", None),
                            result_preview=content[:300],
                            elapsed_ms=elapsed * 1000,
                            is_error=bool(getattr(content, "is_error", False)),
                        )
                    # Preserve skill content for compaction recovery
                    if name == "Skill" and isinstance(args, dict) and not getattr(content, "is_error", False):
                        skill_n = args.get("name", "unknown")
                        self._invoked_skills[skill_n] = content
                    yield self._show_tool_result_tu(name, args, content, elapsed)

                executor.close()

                # Check for abort after tool execution
                check_cancelled()
                if self._aborted:
                    raise AbortedError()

                # ── Build tool result items for message history ───────
                all_results = executor.get_all_results()

                # The launch calls stay fast so siblings can start together.
                # Join once in the host, then send terminal results using the
                # original tool-call IDs; no model-driven polling is needed.
                agent_tool = self._tools.get("agent")
                collect = getattr(agent_tool, "collect_background_results", None)
                if collect:
                    for index, replacement in collect(all_results):
                        all_results[index] = replacement
                        _, name, args, content, elapsed = replacement
                        if self._logger:
                            self._logger.tool_result(name, content)
                        yield self._show_tool_result_tu(name, args, content, elapsed)


                # Store assistant message
                if assistant_message:
                    self._messages.append(assistant_message)
                    self._persist(self._messages[-1])
                    if self._logger and full_text:
                        self._logger.assistant_text(full_text)

                for _, name, args, content, _ in all_results:
                    total_tool_calls += 1
                    is_err = bool(getattr(content, "is_error", False))
                    consecutive_tool_errors = consecutive_tool_errors + 1 if is_err else 0
                    if (not is_err and name in ("write_file", "edit_file")
                            and (not isinstance(args, dict) or args.get("action", "apply") == "apply")):
                        successful_writes += 1
                if consecutive_tool_errors >= 5:
                    self._flush_tool_results(all_results)
                    yield ("error", "Stopped after five consecutive tool errors")
                    return

                # No tool calls → terminal (with 1-shot No-Op Write Guard for coding tasks)
                if not all_results:
                    if not assistant_message:
                        yield ("error", full_text or "Model returned no complete response")
                        break
                    if (not noop_write_nudged and not final_only and successful_writes == 0
                            and self._permissions.mode.value != "plan"
                            and ("write_file" in self._tools or "edit_file" in self._tools)
                            and _looks_like_write_request(user_input)):
                        noop_write_nudged = True
                        if self._trace:
                            self._trace._emit("noop_write_guard", {"turn": turn_count})
                        msg = self._provider.make_user_message(
                            "[系统提示] 你尚未调用 write_file 或 edit_file 对目标文件落盘任何修改。"
                            "请立即将完整实现写入目标文件并验证；若确实无需修改或受阻，请明确说明原因。"
                        )
                        self._messages.append(msg)
                        self._persist(msg)
                        continue
                    break

                term.print_if_visible()

                # ── STEP 5: Flush tool results to message list ────────
                self._flush_tool_results(all_results)

                if not budget_nudged and (turn_count >= 12 or total_tool_calls >= 18):
                    budget_nudged = True
                    if self._trace:
                        self._trace._emit("budget_nudge", {"turn": turn_count, "tool_calls": total_tool_calls})
                    msg = self._provider.make_user_message(
                        f"[系统提示] 本轮已执行 {turn_count} 轮（累计 {total_tool_calls} 次工具调用）。"
                        "请立即收敛思路：先总结当前已知事实与反例，对目标文件做一次最有把握的完整修复并运行一次测试验证后收尾，避免继续发散试错。"
                    )
                    self._messages.append(msg)
                    self._persist(msg)

                decision = progress.observe(all_results)
                if decision == "finalize":
                    final_only = True
                elif decision == "cycle_warn":
                    msg = self._provider.make_user_message(
                        "[系统提示] 检测到工具调用和结果周期重复，或文件状态来回切换。"
                        "同一周期已重复两次；请改变方法并获取新证据，或报告当前结果与未完成部分。"
                        "若继续重复至三次，将禁用工具并要求收尾。"
                    )
                    self._messages.append(msg)
                    self._persist(msg)
                elif decision == "protocol_warn":
                    msg = self._provider.make_user_message(
                        "[系统提示] 同一文件已经 3 次因 PREPARE_REQUIRED 拒绝修改。"
                        "每次成功 apply 都会释放租约，下一次修改必须重新 prepare。"
                        "不要为了让测试通过而反复改写测试中的被测实现或预期答案。"
                        "优先验证原始文件；若测试已通过，立即报告验证范围并收尾。"
                        "同类错误达到 5 次将停止工具执行并报告未完成部分。"
                    )
                    self._messages.append(msg)
                    self._persist(msg)
                elif decision == "probe_warn":
                    msg = self._provider.make_user_message(
                        "[系统提示] 已多次单独运行同一脚本，只改变输入。请停止逐个猜测案例，"
                        "将剩余边界用例合并成一次有限的断言或参考实现对照测试。"
                        "测试通过且没有反例时报告未发现 Bug；不要为了找到 Bug 持续扩大测试。"
                        "继续重复探测将结束本轮工具执行。"
                    )
                    self._messages.append(msg)
                    self._persist(msg)
                elif decision == "warn":
                    msg = self._provider.make_user_message(
                        "[系统提示] 连续 3 轮读取已见过的相同内容，没有新增证据。"
                        "请记录已确认的发现与剩余问题，改查具体缺失的行范围，"
                        "或直接给出结论；不要从头重读。"
                    )
                    self._messages.append(msg)
                    self._persist(msg)

                # ── 任务完成检测 (方案 A+B) ──────────────────────────
                # A: finalize 状态已开启(即没有新证据可以再挖),这一轮
                #    结束时若没有产生任何新的工具调用,说明模型已经
                #    在空转,直接判定任务完成并结束本回合。
                # B: 已经成功执行过"修改型"工具(edit_file / write_file)
                #    之后,如果本轮结束没有任何新的工具调用,说明修复
                #    已经写完,任务完成,提前结束本回合。
                tool_names_this_turn = {name for _, name, _, _, _ in all_results}
                self._had_write_tool = self._had_write_tool or any(
                    name in ("edit_file", "write_file") for name in tool_names_this_turn)

                no_new_tool_calls = not all_results
                if final_only and no_new_tool_calls:
                    yield ("done", "任务已完成")
                    return
                if self._had_write_tool and no_new_tool_calls and turn_count >= 2:
                    yield ("done", "任务已完成")
                    return

                # Only successful writes/updates count as progress reporting.
                if any(name in {"todo_write", "todo_update"} and not getattr(content, "is_error", False)
                       for _, name, _, content, _ in all_results):
                    self._turns_since_todo = 0
                else:
                    self._turns_since_todo += 1

                # All denied + no text → tell model but let it try again
                # (Model sees denial in tool results and can adapt in next iteration)
                if executor.all_denied and not full_text:
                    _denied_names = ", ".join(
                        name for tid, name, args, content, elapsed in all_results
                    )
                    self._messages.append(self._provider.make_user_message(
                        f"[系统提示] 上一轮所有工具调用被拒绝。请换一种方式完成任务，"
                        f"不要重复相同的操作。被拒工具: {_denied_names}"
                    ))

        except KeyboardInterrupt:
            if _current_executor is not None:
                _current_executor.cancel_all()
            raise  # preserve all messages accumulated so far
        except AbortedError:
            if _current_executor is not None:
                _current_executor.cancel_all()
            self.cancel_turn()
            raise
        except Exception:
            if _current_executor is not None:
                _current_executor.cancel_all()
            import traceback
            if term.output_enabled():
                traceback.print_exc()
            self.cancel_turn()
            yield ("error", "内部错误——本轮已取消，请重试。")
        finally:
            if _current_executor is not None:
                _current_executor.close()

    # ------------------------------------------------------------------
    # Tool result display
    # ------------------------------------------------------------------

    def _show_tool_result_tu(
        self, name: str, args: dict[str, Any], result: str, elapsed: float = 0,
    ) -> tuple:
        """Return tool result event tuple (display handled by run())."""
        is_err = bool(getattr(result, "is_error", False))
        line = term.tool_done(result) if not is_err else term.tool_error(result)
        if elapsed >= 0.1:
            line += term.tool_timing(elapsed)
        return ("tool_result", name, args, result, line)

    def _flush_tool_results(self, items: list[tuple[str, str, dict[str, Any], str, float]]) -> None:
        """Format tool results via provider and append to message list."""
        # Convert to legacy (id, name, content) format for provider
        # items is now (tid, name, args, content, elapsed) — 5-tuple
        legacy = [(items[i][0], items[i][1], items[i][3]) for i in range(len(items))]
        provider_msgs = self._provider.make_tool_result_messages(legacy)
        self._messages.extend(provider_msgs)
        for msg in provider_msgs:
            self._persist(msg)
        self._checkpoint_task()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _tools_for_provider(self, blocked_tools: set[str] | None = None) -> list[dict[str, Any]]:
        if self._tool_registry:
            schemas = self._provider.tools_for_provider(self._tool_registry)
        else:
            schemas = [t.to_api_schema() for t in self._tools.values()]
        schemas = [s for s in schemas
                   if self._permissions.is_tool_visible(s.get("function", s).get("name"))]
        if blocked_tools:
            schemas = [s for s in schemas if s.get("function", s).get("name") not in blocked_tools]
        if self._last_task_id and self._task_store.get(self._last_task_id).execution_mode == "direct":
            schemas = [s for s in schemas if s.get("function", s).get("name") not in {"todo_write", "todo_update"}]
        return schemas

    @staticmethod
    def _fmt_params(params: dict[str, Any]) -> str:
        parts = []
        for k, v in params.items():
            s = str(v).replace("\n", "\\n")
            if len(s) > 60:
                s = s[:57] + "..."
            parts.append(f"{k}={s!r}")
        return ", ".join(parts)

    @staticmethod
    def _truncate(s: str, n: int) -> str:
        if len(s) <= n:
            return s
        return s[:n] + "..."


def _analyze_prompt_sections(prompt: str) -> dict[str, int]:
    """Break the assembled system prompt into named sections for trace logging.

    Looks for markdown headings (## Section), XML tags (<tag>...</tag>),
    and other structural markers to estimate the size of each component.
    """
    sections: dict[str, int] = {}
    current = "_base"
    lines = prompt.split("\n")
    base_lines: list[str] = []
    memory_lines: list[str] = []
    instructions_lines: list[str] = []
    skills_lines: list[str] = []
    plan_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        # XML section boundaries
        if stripped == "<project_instructions>":
            current = "instructions"
            continue
        elif stripped == "</project_instructions>":
            current = "_base"
            continue
        elif stripped == "<project_memory>":
            current = "memory"
            continue
        elif stripped == "</project_memory>":
            current = "_base"
            continue
        elif stripped == "<available_skills>" or stripped.startswith("## Available Skills"):
            current = "skills"
            continue
        elif stripped == "</available_skills>":
            current = "_base"
            continue
        # Plan mode section
        elif stripped.startswith("## Plan 模式"):
            current = "plan"
            continue

        if current == "memory":
            memory_lines.append(line)
        elif current == "instructions":
            instructions_lines.append(line)
        elif current == "skills":
            skills_lines.append(line)
        elif current == "plan":
            plan_lines.append(line)
        else:
            base_lines.append(line)

    sections["base"] = sum(len(l) + 1 for l in base_lines)
    if instructions_lines:
        sections["instructions"] = sum(len(l) + 1 for l in instructions_lines)
    if memory_lines:
        sections["memory"] = sum(len(l) + 1 for l in memory_lines)
    if skills_lines:
        sections["skills"] = sum(len(l) + 1 for l in skills_lines)
    if plan_lines:
        sections["plan"] = sum(len(l) + 1 for l in plan_lines)
    return sections
