# API 调用重试逻辑（指数退避 + jitter）
"""API-call retry logic — extracted from Engine.

Matches claude-code's withRetry.ts pattern:
- Exponential backoff with jitter
- Retry-After header support
- Auth errors → immediate abort
- Context overflow → reduce max_tokens
- Rate-limit / server errors → retry with backoff
"""

from __future__ import annotations

import random
import re
import time
import threading
from typing import Any, Iterator

from src.llm.provider import TextDelta, ToolUseBlock, StreamEnd, StreamReset
from src.agent.repetition import TextRepetitionGuard, RepetitionDetected, RepetitionRecovery
from src.agent.cancellation import current_token, check_cancelled, TaskCancelled

# ---------------------------------------------------------------------------
# Retry constants (matches claude-code withRetry)
# ---------------------------------------------------------------------------

class APICooldown:
    """A team shares server backoff without sharing messages or providers."""
    def __init__(self):
        self._lock = threading.Lock()
        self._until = 0.0

    def defer(self, seconds):
        with self._lock:
            self._until = max(self._until, time.monotonic() + max(0, seconds))

    def wait(self):
        while True:
            check_cancelled()
            with self._lock:
                remaining = self._until - time.monotonic()
            if remaining <= 0:
                return
            token = current_token()
            if token:
                token.wait(min(remaining, .05))
            else:
                time.sleep(min(remaining, .05))


MAX_RETRIES = 10
BASE_DELAY = 0.5
MAX_DELAY = 32.0
JITTER_FACTOR = 0.25

_CONTEXT_OVERFLOW_RE = re.compile(
    r"prompt is too long|max_tokens.*exceeds.*context|input.*too large|request too large",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Error classifiers
# ---------------------------------------------------------------------------

def _compute_retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with jitter, respecting Retry-After."""
    if retry_after is not None and retry_after > 0:
        return retry_after
    delay = min(BASE_DELAY * (2 ** attempt), MAX_DELAY)
    jitter = delay * random.uniform(0, JITTER_FACTOR)
    return delay + jitter


def _parse_retry_after(exc: Exception) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except (ValueError, TypeError):
        return None


def _is_auth_error(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) in (401, 403):
        return True
    exc_name = type(exc).__name__.lower()
    if "auth" in exc_name or "unauthorized" in exc_name or "forbidden" in exc_name:
        return True
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in ("authentication", "unauthorized", "invalid api key", "incorrect api key")
    )


def _is_retryable(err_msg: str, exc: Exception) -> bool:
    if getattr(exc, "status_code", None) in (408, 409, 429, 500, 502, 503, 504, 529):
        return True
    exc_name = type(exc).__name__.lower()
    if any(kw in exc_name for kw in ("rate", "timeout", "server", "overloaded", "capacity")):
        return True
    msg_lower = err_msg.lower()
    return any(
        kw in msg_lower
        for kw in (
            "rate limit", "too many requests", "server error", "internal error",
            "service unavailable", "timeout", "overloaded", "capacity",
            "retry", "try again", "503", "502", "504", "429",
        )
    )


# ---------------------------------------------------------------------------
# Streaming model call with retry
# ---------------------------------------------------------------------------

_HIDE_RETRY_UNTIL_ATTEMPT = 0  # report every retry; do not silently wait


class _CallAborted(Exception):
    """Internal signal to stop retries."""


def call_model_with_retry(
    provider: Any,
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    max_tokens: int,
    trace: Any = None,
    api_cooldown: APICooldown | None = None,
    repetition_state: RepetitionRecovery | None = None,
) -> Iterator[TextDelta | ToolUseBlock | StreamEnd | StreamReset]:
    """Call the model with retry logic. Yields stream events.

    On auth error or unrecoverable error, yields a single StreamEnd with
    empty assistant_message and returns.
    """
    current_max_tokens = max_tokens
    repetition_state = repetition_state if repetition_state is not None else RepetitionRecovery()
    request_prompt = system_prompt

    attempt = -1
    while attempt + 1 < MAX_RETRIES:
        attempt += 1
        check_cancelled()
        if api_cooldown:
            api_cooldown.wait()
        try:
            stream = provider.send_message_stream(
                system_prompt=request_prompt,
                messages=messages,
                tools=tools,
                max_tokens=current_max_tokens,
            )
            # Commit tool calls only after the WHOLE response succeeded. A
            # failed stream can be retried without replaying local side effects.
            pending = []
            final = None
            repetition = TextRepetitionGuard()
            try:
                from src.llm.observation import observe_requests
                iterator = iter(stream)
                while True:
                    # Scope each advancement, not the time the caller owns a
                    # yielded text event (other engines may run in between).
                    with observe_requests(trace, "main", attempt+1):
                        try: event = next(iterator)
                        except StopIteration: break
                    check_cancelled()
                    if isinstance(event, ToolUseBlock):
                        pending.append(event)
                    elif isinstance(event, StreamEnd):
                        # Some providers/test adapters only return final text.
                        # Independently inspect that representation as well.
                        TextRepetitionGuard().feed(event.text)
                        final = event
                    else:
                        if isinstance(event, TextDelta):
                            repetition.feed(event.text)
                        yield event
            finally:
                close = getattr(stream, "close", None)
                if close:
                    close()
            if final is None:
                raise RuntimeError("Incomplete model stream; retry request")
            calls = {}
            for event in pending:
                if not isinstance(event.id, str) or not event.id:
                    raise ValueError("Model tool call requires a nonempty string ID")
                if event.id in calls:
                    raise ValueError("Duplicate tool call IDs in model response")
                calls[event.id] = event
            check_cancelled()
            from src.features.task_state import current_task
            binding = current_task()
            recovery = binding[0]._recovery if binding else None
            if recovery:
                recovery.model_response(binding[1], final.assistant_message, list(calls.values()))
            for event in calls.values():
                yield event
            yield final
            return  # success

        except RepetitionDetected as exc:
            check_cancelled()
            recover = repetition_state.recoveries < 1
            if trace:
                trace._emit("repetition_detected", {
                    "pattern": exc.pattern, "period_chars": exc.period,
                    "action": "recover" if recover else "stop",
                    "discarded_tool_calls": len(pending),
                })
            yield StreamReset("检测到重复输出，已中断当前响应。" if recover else "重复输出再次触发保护，本回合已停止。")
            if not recover:
                yield StreamEnd({}, text="模型重复输出，有限恢复后仍未恢复正常；本回合已停止，未执行被中断响应中的工具。")
                return
            repetition_state.recoveries += 1
            # Retry from committed history only. Do not turn partial assistant
            # text or pending tools into instructions, results, or checkpoints.
            request_prompt = system_prompt + (
                "\n[运行时恢复提示] 上一次响应因文本周期重复被中断，响应中的工具均未执行。"
                "请只基于已有已提交历史继续，输出新的结论或必要的下一步，不要重复先前分析。"
                "如无新进展，请直接报告已完成部分与阻塞原因。")
            attempt -= 1  # One recovery independent of the API retry budget.
            continue
        except (_CallAborted, TaskCancelled):
            raise
        except Exception as exc:
            check_cancelled()
            err_msg = str(exc)

            if _is_auth_error(exc):
                if trace:
                    trace.api_retry(attempt=attempt, error=err_msg[:200])
                yield StreamEnd(
                    assistant_message={},
                    text=f"认证失败: {err_msg}",
                )
                return

            if _CONTEXT_OVERFLOW_RE.search(err_msg):
                reduced = current_max_tokens // 2
                if reduced >= 1024:
                    current_max_tokens = reduced
                    if trace:
                        trace.api_retry(attempt=attempt, error="context_overflow", new_max_tokens=reduced)
                    if attempt >= _HIDE_RETRY_UNTIL_ATTEMPT:
                        yield TextDelta(f"\n[上下文溢出 → max_tokens={reduced}, 重试中...]\n")
                    continue
                if trace:
                    trace.api_retry(attempt=attempt, error=f"context_overflow_terminal: {err_msg[:100]}")
                yield StreamEnd(
                    assistant_message={},
                    text=f"上下文溢出，无法再降低: {err_msg}",
                )
                return

            if _is_retryable(err_msg, exc):
                wait = _compute_retry_delay(attempt, _parse_retry_after(exc))
                # Publish even on the final attempt so siblings respect the limit.
                if api_cooldown and (getattr(exc, "status_code", None) == 429
                                     or "rate limit" in err_msg.lower()):
                    api_cooldown.defer(wait)
                if attempt < MAX_RETRIES - 1:
                    if trace:
                        trace.api_retry(attempt=attempt, error=err_msg[:150], delay_ms=wait * 1000)
                    if attempt >= _HIDE_RETRY_UNTIL_ATTEMPT:
                        yield TextDelta(f"\n[API 第 {attempt + 1}/{MAX_RETRIES} 次尝试失败: {err_msg[:150]}；{wait:.1f}s 后重试]\n")
                    token = current_token()
                    if token:
                        token.wait(wait)
                    else:
                        time.sleep(wait)
                    continue
                if trace:
                    trace.api_retry(attempt=attempt, error=f"exhausted: {err_msg[:150]}")
                yield StreamEnd(
                    assistant_message={},
                    text=f"重试 {MAX_RETRIES} 次后 API 仍然错误: {err_msg}",
                )
                return

            # 未知错误——不重试
            if trace:
                trace.api_retry(attempt=attempt, error=err_msg[:150])
            yield StreamEnd(
                assistant_message={},
                text=f"API 错误: {err_msg}",
            )
            return
