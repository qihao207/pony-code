"""Validate, execute and collect tool calls without losing error status."""
from __future__ import annotations
import json
import time
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Any
from src import terminal as term
from src.llm.provider import ToolUseBlock
from src.tools.base import ToolResult, ExecutionContent
from src.tools.validation import validate_call
from src.tools.safety import StuckDetector, StaleReadDetector
from src.agent.cancellation import current_token, CancellationToken, TaskCancelled, cancellation_scope


class ToolCircuitBreaker:
    """Per-turn soft limits and failure-escalation breaker for runaway tools."""

    DEFAULT_LIMITS: dict[str, tuple[str, int, str]] = {
        "web_search": (
            "web_search",
            2,
            "本轮 web_search 已达上限（2 次），已熔断。请停止继续联网搜索，直接基于已有信息与本地代码完成任务。",
        ),
        "web_fetch": (
            "web_fetch",
            2,
            "本轮 web_fetch 已达上限（2 次），已熔断。请停止继续抓取网页，直接基于已有信息完成任务。",
        ),
        "glob": (
            "dir_explore",
            4,
            "本轮目录探索（glob/list_files）已达上限（4 次），已熔断。请不要继续搜寻不存在的文件，直接基于已知文件推进。",
        ),
        "list_files": (
            "dir_explore",
            4,
            "本轮目录探索（glob/list_files）已达上限（4 次），已熔断。请不要继续搜寻不存在的文件，直接基于已知文件推进。",
        ),
        "run_shell": (
            "run_shell",
            10,
            "本轮 run_shell 已达上限（10 次），已熔断。请停止继续写/跑探测脚本，直接完成核心代码修改并收尾。",
        ),
        "agent": (
            "agent",
            2,
            "本轮子代理派生（agent）已达上限（2 次），已熔断。请在主会话中直接完成剩余工作。",
        ),
    }

    def __init__(self, enabled: bool = True, limits: dict[str, tuple[str, int, str]] | None = None):
        self.enabled = enabled
        self._limits = dict(self.DEFAULT_LIMITS if limits is None else limits)
        self._counts: dict[str, int] = {}
        self._blocked: dict[str, str] = {}
        self._denied_counts: dict[str, int] = {}
        self._consecutive_shell_fails = 0

    def blocked_tools(self) -> set[str]:
        if not self.enabled:
            return set()
        blocked = set(self._blocked)
        for tname, (bucket, max_calls, _) in self._limits.items():
            if self._counts.get(bucket, 0) >= max_calls:
                blocked.add(tname)
        return blocked

    def check_blocked(self, tool_name: str) -> str | None:
        if not self.enabled:
            return None
        if tool_name in self._blocked:
            return self._blocked[tool_name]
        rule = self._limits.get(tool_name)
        if rule is not None:
            bucket, max_calls, message = rule
            if self._counts.get(bucket, 0) >= max_calls:
                self._blocked[tool_name] = message
                return message
        return None

    def check(self, tool_name: str) -> str | None:
        if not self.enabled:
            return None
        if tool_name in self._blocked:
            return self._blocked[tool_name]
        rule = self._limits.get(tool_name)
        if rule is None:
            return None
        bucket, max_calls, message = rule
        used = self._counts.get(bucket, 0)
        if used >= max_calls:
            self._blocked[tool_name] = message
            return message
        self._counts[bucket] = used + 1
        return None

    def record_result(self, tool_name: str, *, is_error: bool, error_code: str | None = None) -> None:
        """Escalate repeated failures / unavailable sandboxes / denials into immediate trips."""
        if not self.enabled:
            return
        if not is_error:
            if tool_name in ("write_file", "edit_file"):
                self._consecutive_shell_fails = 0
            elif tool_name == "run_shell":
                self._consecutive_shell_fails = 0
                self._denied_counts["run_shell"] = 0
            return

        if error_code == "SANDBOX_UNAVAILABLE":
            self._blocked[tool_name] = (
                f"{tool_name} 沙箱在当前环境不可用（SANDBOX_UNAVAILABLE），本轮已自动熔断。"
                "请勿再次调用，直接用文件工具完成修改并总结。"
            )
            return

        if error_code == "PERMISSION_DENIED":
            n = self._denied_counts.get(tool_name, 0) + 1
            self._denied_counts[tool_name] = n
            limit = 1 if tool_name == "web_fetch" else (4 if tool_name == "run_shell" else 2)
            if n >= limit:
                self._blocked[tool_name] = (
                    f"{tool_name} 权限被拒（{n} 次），本轮已自动熔断。请勿重复尝试该工具，直接推进核心任务。"
                )
            return

        if tool_name == "run_shell" and error_code in ("PROCESS_EXIT", "TOOL_TIMEOUT"):
            self._consecutive_shell_fails += 1
            if self._consecutive_shell_fails >= 3:
                self._blocked["run_shell"] = (
                    "run_shell 已连续失败 3 次（未先修改代码），本轮已熔断。请停止重复试错，直接静态分析并修正目标代码。"
                )


class StreamingToolExecutor:
    def __init__(
        self,
        tools,
        permission_checker,
        logger=None,
        trace=None,
        max_workers=10,
        circuit_breaker=None,
        stuck_detector=None,
        stale_detector=None,
    ):
        self._tools, self._permissions = tools, permission_checker
        self._logger, self._trace = logger, trace
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._token = current_token() or CancellationToken()
        self._futures, self._blocks, self._results = {}, {}, {}
        self._order, self._pending_serial = [], []
        self._yielded, self._running_concurrent = set(), set()
        self._denied, self._start_times = {}, {}
        self._stuck = stuck_detector if stuck_detector is not None else StuckDetector()
        self._stale = stale_detector if stale_detector is not None else StaleReadDetector()
        self._circuit_breaker = circuit_breaker

    def _error(self, tid, message, code):
        self._results[tid] = ExecutionContent(ToolResult(message, True, error_code=code))

    def add_tool(self, block):
        self._token.check()
        # A replayed call ID must never execute twice, even for mutating tools.
        if block.id in self._blocks:
            if self._blocks[block.id] != block:
                raise ValueError("Conflicting tool calls reuse the same call ID")
            return
        self._order.append(block.id)
        self._blocks[block.id] = block
        tool = self._tools.get(block.name) if isinstance(block.name, str) else None
        if tool is None:
            self._error(block.id, f"未知工具 '{block.name}'. Available: {', '.join(self._tools)}", "UNKNOWN_TOOL")
            return
        invalid = validate_call(tool, block)
        if invalid:
            self._results[block.id] = ExecutionContent(invalid)
            return
        if self._circuit_breaker is not None:
            blocked = self._circuit_breaker.check_blocked(block.name)
            if blocked:
                self._error(block.id, blocked, "CIRCUIT_BREAKER")
                return
        decision = self._permissions.check(tool, block.arguments)
        self._token.check()
        if self._trace:
            self._trace.tool_permission(block.name, str(block.arguments)[:80], decision,
                                        str(getattr(self._permissions, 'mode', '')))
        if decision != "allow":
            self._denied[block.id] = block.name
            if self._circuit_breaker is not None:
                self._circuit_breaker.record_result(block.name, is_error=True, error_code="PERMISSION_DENIED")
            deny_reason = getattr(self._permissions, "last_deny_reason", "") or "权限被拒绝。"
            self._error(block.id, deny_reason, "PERMISSION_DENIED")
            return
        is_prepare = block.name in ("write_file", "edit_file") and isinstance(block.arguments, dict) and block.arguments.get("action") == "prepare"
        if not is_prepare and self._stuck.check(block.name, block.arguments):
            self._error(block.id, f"{block.name} 已用相同参数调用了 3 次，请停止重复调用并换思路。", "REPEATED_CALL")
            return
        if self._circuit_breaker is not None:
            tripped = self._circuit_breaker.check(block.name)
            if tripped:
                self._error(block.id, tripped, "CIRCUIT_BREAKER")
                return
        if tool.is_read_only() and not self._pending_serial:
            self._start_tool(block)
        else:
            self._pending_serial.append(block)

    def _elapsed(self, tid):
        started = self._start_times.get(tid)
        return time.monotonic() - started if started is not None else 0

    def _item(self, tid):
        block = self._blocks[tid]
        return tid, block.name, block.arguments, self._results[tid], self._elapsed(tid)

    def _record(self, tid, result):
        # Observe on the consumer thread, never mutate detector state in workers.
        tname = self._blocks[tid].name
        if self._circuit_breaker is not None:
            self._circuit_breaker.record_result(
                tname,
                is_error=bool(getattr(result, "is_error", False)),
                error_code=getattr(result, "error_code", None),
            )
        if not result.is_error:
            if tname in ("write_file", "edit_file"):
                self._stale.invalidate_on_write()
            elif tname == "run_shell":
                cmd_str = str((self._blocks[tid].arguments or {}).get("command", "")).lower()
                if any(tok in cmd_str for tok in ("python", "pytest", "unittest")):
                    is_repo_suite = any(
                        tok in cmd_str for tok in ("tests/", "testing/", "test/", "tests\\", "testing\\", "unittest discover")
                    )
                    if is_repo_suite:
                        nudge = "\n[测试套件已通过（exit_code=0）。若目标源码无需继续修改，清理临时脚本后请立即停止工具调用并简短总结，不要追加额外测试脚本或重复 read_file。]"
                    else:
                        nudge = "\n[验证命令已通过（exit_code=0）。若仓库存在对应的已有测试套件（如 tests/ 或 testing/），建议运行受影响模块的相关回归测试以防引入回归（勿重复新建探测脚本）；若无现有测试套件或回归已通过，清理临时脚本后请立即停止工具调用并简短总结。]"
                    result = ExecutionContent(ToolResult(str(result) + nudge))
            warning = self._stale.check(tname, result)
            if warning:
                result = ExecutionContent(ToolResult(warning))
        self._results[tid] = result

    def _collect(self, tid, wait=False):
        future = self._futures[tid]
        while True:
            from src.security.approvals import service_approvals
            service_approvals()
            self._token.check()
            try:
                result = future.result(timeout=0.05 if wait else 0)
                break
            except FutureTimeout:
                if not wait:
                    return False
            except TaskCancelled:
                raise
            except Exception as exc:
                result = ExecutionContent(ToolResult(str(exc), True, error_code="TOOL_EXCEPTION"))
                break
        self._record(tid, result)
        self._running_concurrent.discard(tid)
        return True

    def get_completed_results(self):
        completed = []
        for tid, future in list(self._futures.items()):
            if tid not in self._results and future.done() and self._collect(tid):
                self._yielded.add(tid)
                completed.append(self._item(tid))
        return completed

    def get_remaining_results(self):
        for tid in list(self._running_concurrent):
            if tid not in self._results:
                self._collect(tid, wait=True)
        for block in self._pending_serial:
            self._token.check()
            self._start_times[block.id] = time.monotonic()
            spinner = term.Spinner()
            spinner.start()
            try:
                self._record(block.id, self._execute_one(block))
            finally:
                spinner.stop()
        self._pending_serial.clear()
        remaining = [self._item(tid) for tid in self._order
                     if tid in self._results and tid not in self._yielded]
        self._yielded.update(item[0] for item in remaining)
        return remaining

    def get_all_results(self):
        return [self._item(tid) for tid in self._order if tid in self._results]

    def close(self):
        self._executor.shutdown(wait=False, cancel_futures=True)

    def cancel_all(self):
        self._token.cancel()
        for future in self._futures.values():
            future.cancel()
        self._pending_serial.clear()
        self.close()

    def discard(self):
        self.cancel_all()

    @property
    def all_denied(self):
        return bool(self._order) and all(tid in self._denied for tid in self._order)

    @property
    def consecutive_errors(self):
        count = 0
        for tid in self._order:
            if tid in self._results:
                count = count + 1 if self._results[tid].is_error else 0
        return count

    def _start_tool(self, block):
        self._start_times[block.id] = time.monotonic()
        self._futures[block.id] = self._executor.submit(copy_context().run, self._execute_one, block)
        self._running_concurrent.add(block.id)

    def _execute_one(self, block):
        try:
            with cancellation_scope(self._token):
                self._token.check()
                from src.features.task_state import current_task
                binding = current_task()
                recovery = binding[0]._recovery if binding else None
                read_only = self._tools[block.name].is_read_only() or (
                    block.name in {"write_file","edit_file"} and block.arguments.get("action") in {"prepare","release"})
                cached = recovery.cached_effect(binding[1],block.name,block.arguments,read_only) if recovery else None
                if cached is not None:
                    return ExecutionContent(ToolResult(cached))
                operation_id = recovery.tool_started(binding[1], block.id, block.name,
                    block.arguments, read_only) if recovery else None
                result = self._tools[block.name].execute(**block.arguments)
                self._token.check()
            if not isinstance(result, ToolResult):
                result = ToolResult(str(result))
            content = ExecutionContent(result)
            if recovery:
                recovery.tool_finished(binding[1], operation_id, content)
            return content
        except TaskCancelled:
            raise
        except Exception as exc:
            if self._logger:
                self._logger.error(f"{type(exc).__name__}: {exc}")
            return ExecutionContent(ToolResult(str(exc), True, error_code="TOOL_EXCEPTION"))


# ---------------------------------------------------------------------------
# Legacy batch execution (for non-streaming use)
# ---------------------------------------------------------------------------

def partition_tool_calls(
    tool_uses: list[Any],
    tools: dict[str, Any],
) -> list[tuple[bool, list[Any]]]:
    """Partition tool calls into (is_concurrent, [calls]) batches.

    Consecutive read-only tools form parallel batches.
    Non-read-only tools each get their own serial batch.
    """
    batches: list[tuple[bool, list[Any]]] = []
    for tu in tool_uses:
        t = tools.get(tu.name)
        is_concurrent = t is not None and t.is_read_only()
        if batches and batches[-1][0] == is_concurrent and is_concurrent:
            batches[-1][1].append(tu)
        else:
            batches.append((is_concurrent, [tu]))
    return batches
