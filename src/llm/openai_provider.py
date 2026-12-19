# OpenAI 兼容协议实现（DeepSeek/第三方 API）
"""OpenAI-compatible provider (DeepSeek, etc.) with streaming support."""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Iterator

from src.llm.cancellable_client import CancellableOpenAI as OpenAI

from src.llm.llm_utils import strip_meta
from contextlib import nullcontext
from src.llm.rate_limit import APIRequest, estimate_input_tokens
from src.features.cost_tracker import record_api_usage, normalize_usage, estimate_cost
from src.llm.observation import current_observer
from src.agent.cancellation import current_token, check_cancelled
from src.llm.provider import LLMProvider, ToolCall, LLMResponse, TextDelta, ToolUseBlock, StreamEnd


class OpenAIProvider(LLMProvider):
    """LLM backend backed by any OpenAI-compatible API."""

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        base_url: str | None = None,
        rate_limiter=None,
        enable_thinking: bool | None = None,
    ) -> None:
        self._rate_limiter = rate_limiter
        self.model = model
        if enable_thinking is None:
            raw_think = os.environ.get("PONY_THINKING", "").strip().lower()
            self._enable_thinking = raw_think in {"1", "true", "yes", "on"}
        else:
            self._enable_thinking = bool(enable_thinking)
        raw_timeout = os.environ.get("PONY_API_TIMEOUT")
        is_local = bool(base_url and ("127.0.0.1" in base_url or "localhost" in base_url))
        timeout_s = float(raw_timeout) if raw_timeout else (300.0 if is_local else 30.0)
        self._client = OpenAI(
            api_key=api_key or "sk-placeholder",
            base_url=base_url, timeout=timeout_s, max_retries=0,
        )

    def _request(self, payload):
        limiter = getattr(self, "_rate_limiter", None)
        return limiter.request(payload, self.provider_name) if limiter else nullcontext(APIRequest(None, "", payload))

    @property
    def provider_name(self) -> str:
        return "openai"

    def _usage_stream(self, **kwargs):
        """Capture the final usage-only chunk without treating it as a choice."""
        check_cancelled()
        # Some OpenAI-compatible gateways reject an empty tools array.
        # Extraction and final-only requests intentionally have no tools.
        if not kwargs.get("tools"):
            kwargs.pop("tools", None)
        started = time.monotonic()
        trace, purpose, attempt = current_observer()
        request_id = uuid.uuid4().hex
        response, usage, error, complete = None, None, None, False
        finish_reasons, argument_fragments = [], []
        remove = lambda: None
        network_started = None
        try:
            with self._request(kwargs) as permit:
                network_started = time.monotonic()
                if trace:
                    trace.api_request(self.model, permit.payload.get("max_tokens", 4096), len(permit.payload.get("messages", [])),
                                      estimate_input_tokens(permit.payload), attempt=attempt, request_id=request_id, purpose=purpose,
                                      quota_wait_ms=round((network_started-started)*1000, 1))
                req_kwargs = dict(permit.payload)
                if self._enable_thinking and "extra_body" not in req_kwargs:
                    req_kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": True}}
                response = self._client.chat.completions.create(
                    **req_kwargs, stream=True, stream_options={"include_usage": True},
                )
                token = current_token()
                close = getattr(response, "close", None)
                cancel = getattr(response, "cancel", close)
                remove = token.register(cancel) if token and callable(cancel) else lambda: None
                for chunk in response:
                    check_cancelled()
                    if getattr(chunk, "usage", None) is not None:
                        usage = chunk.usage
                        permit.usage = usage
                    for choice in chunk.choices:
                        if getattr(choice, "finish_reason", None): finish_reasons.append(choice.finish_reason)
                        for delta in getattr(getattr(choice, "delta", None), "tool_calls", None) or []:
                            value = getattr(getattr(delta, "function", None), "arguments", None)
                            if value and len(argument_fragments) < 200:
                                argument_fragments.append({"index":delta.index, "chars":len(value), "preview":value[:200]})
                    yield chunk
                permit.usage = usage
                complete = True
        except BaseException as exc:
            error = exc
            # Keep quota reconciliation in the permit's existing error path.
            raise
        finally:
            remove()
            if response is not None:
                close = getattr(response, "close", None)
                if callable(close): close()
            if network_started is not None:
                record_api_usage(self.model, usage, "openai")
                if trace:
                    normalized = normalize_usage(usage, "openai")
                    price = estimate_cost(self.model, normalized)
                    metrics = getattr(response, "metrics", {})
                    trace.api_response(
                        input_tokens=normalized["input_tokens"] if normalized else None,
                        output_tokens=normalized["output_tokens"] if normalized else None,
                        latency_ms=round((time.monotonic()-started)*1000),
                        cost=price[1] if price and price[1] == price[2] else None,
                        status="ok" if complete else "cancelled" if isinstance(error, (GeneratorExit,)) or (current_token() and current_token().event.is_set()) else "error",
                        request_id=request_id, purpose=purpose, attempt=attempt,
                        usage_missing=normalized is None, currency=price[0] if price else None,
                        cost_low=price[1] if price else None, cost_high=price[2] if price else None,
                        error_type=type(error).__name__ if error else None,
                        cause_type=type(error.__cause__).__name__ if error and error.__cause__ else None,
                        status_code=getattr(error, "status_code", None),
                        finish_reasons=finish_reasons, tool_argument_fragments=argument_fragments, **metrics)

    # ------------------------------------------------------------------
    # Send (legacy — returns complete response)
    # ------------------------------------------------------------------

    def send_message(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4096,
    ) -> LLMResponse:
        cleaned_messages = [strip_meta(m) for m in messages]
        full_messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *cleaned_messages,
        ]

        response = self._usage_stream(
            model=self.model,
            messages=full_messages,
            tools=tools,
            max_tokens=max_tokens,
        )

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_acc: dict[int, dict[str, Any]] = {}

        for chunk in response:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            rc = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
            if rc:
                reasoning_parts.append(rc)
            if delta.content:
                text_parts.append(delta.content)
            if delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in tool_calls_acc:
                        tool_calls_acc[idx] = {
                            "id": tc_delta.id or "",
                            "name": tc_delta.function.name if tc_delta.function else "",
                            "arguments": "",
                        }
                    entry = tool_calls_acc[idx]
                    if tc_delta.id:
                        entry["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            entry["name"] = tc_delta.function.name
                        if tc_delta.function.arguments:
                            entry["arguments"] += tc_delta.function.arguments

        text = "".join(text_parts)

        tool_calls: list[ToolCall] = []
        for tc in sorted(tool_calls_acc.values(), key=lambda x: list(tool_calls_acc.keys())[list(tool_calls_acc.values()).index(x)]):
            parse_error = None
            try:
                args = json.loads(tc["arguments"])
            except json.JSONDecodeError as exc:
                args = {}
                parse_error = f"Invalid JSON tool arguments: {exc}"
            tool_calls.append(ToolCall(id=tc["id"], name=tc["name"], arguments=args, parse_error=parse_error, raw_arguments=tc["arguments"]))

        # Build assistant_message for history
        assistant_msg: dict[str, Any] = {"role": "assistant"}
        reasoning = "".join(reasoning_parts)
        if self._enable_thinking and reasoning:
            assistant_msg["reasoning_content"] = reasoning
        if tool_calls:
            # Text and tool calls may coexist; keep findings for the next turn.
            assistant_msg["content"] = text or None
            assistant_msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                                 "_raw_arguments": tc.raw_arguments if tc.parse_error else None},
                }
                for tc in tool_calls
            ]
        else:
            assistant_msg["content"] = text or None

        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            assistant_message=assistant_msg,
        )

    # ------------------------------------------------------------------
    # Send (streaming — yields events as they arrive)
    # ------------------------------------------------------------------

    def send_message_stream(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4096,
    ) -> Iterator[TextDelta | ToolUseBlock | StreamEnd]:
        """Stream model response.

        Yields TextDelta for incremental text. OpenAI streaming does not
        provide per-block completion signals, so ToolUseBlocks are yielded
        after the full response is received, followed by StreamEnd.
        """
        cleaned_messages = [strip_meta(m) for m in messages]
        full_messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *cleaned_messages,
        ]

        response = self._usage_stream(
            model=self.model,
            messages=full_messages,
            tools=tools,
            max_tokens=max_tokens,
        )

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_acc: dict[int, dict[str, Any]] = {}

        for chunk in response:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            rc = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
            if rc:
                reasoning_parts.append(rc)
            if delta.content:
                text_parts.append(delta.content)
                yield TextDelta(text=delta.content)
            if delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in tool_calls_acc:
                        tool_calls_acc[idx] = {
                            "id": tc_delta.id or "",
                            "name": tc_delta.function.name if tc_delta.function else "",
                            "arguments": "",
                        }
                    entry = tool_calls_acc[idx]
                    if tc_delta.id:
                        entry["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            entry["name"] = tc_delta.function.name
                        if tc_delta.function.arguments:
                            entry["arguments"] += tc_delta.function.arguments

        text = "".join(text_parts)

        # Parse completed tool calls
        tool_calls: list[ToolCall] = []
        for tc in sorted(tool_calls_acc.values(), key=lambda x: list(tool_calls_acc.keys())[list(tool_calls_acc.values()).index(x)]):
            parse_error = None
            try:
                args = json.loads(tc["arguments"])
            except json.JSONDecodeError as exc:
                args = {}
                parse_error = f"Invalid JSON tool arguments: {exc}"
            tool_calls.append(ToolCall(id=tc["id"], name=tc["name"], arguments=args, parse_error=parse_error, raw_arguments=tc["arguments"]))

        # Yield completed tool calls (all at once for OpenAI)
        for tc in tool_calls:
            yield ToolUseBlock(id=tc.id, name=tc.name, arguments=tc.arguments, parse_error=tc.parse_error, raw_arguments=tc.raw_arguments)

        # Build assistant_message for history
        assistant_msg: dict[str, Any] = {"role": "assistant"}
        reasoning = "".join(reasoning_parts)
        if self._enable_thinking and reasoning:
            assistant_msg["reasoning_content"] = reasoning
        if tool_calls:
            # Streaming output must also survive in the message history.
            assistant_msg["content"] = text or None
            assistant_msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                                 "_raw_arguments": tc.raw_arguments if tc.parse_error else None},
                }
                for tc in tool_calls
            ]
        else:
            assistant_msg["content"] = text or None

        yield StreamEnd(assistant_message=assistant_msg, text=text)

    # ------------------------------------------------------------------
    # Message builders
    # ------------------------------------------------------------------

    def make_user_message(self, content: str) -> dict[str, Any]:
        return {"role": "user", "content": content}

    def make_tool_result_messages(
        self,
        items: list[tuple[str, str, str]],
    ) -> list[dict[str, Any]]:
        msgs: list[dict[str, Any]] = []
        for tid, name, content in items:
            msg: dict[str, Any] = {
                "role": "tool",
                "tool_call_id": tid,
                "content": content,
            }
            if name:
                msg["_tool_name"] = name
            msgs.append(msg)
        return msgs

    def make_compaction_summary_message(self, summary: str) -> dict[str, Any]:
        return self.make_user_message(
            f"<conversation_summary>\n{summary}\n</conversation_summary>"
        )

    # ------------------------------------------------------------------
    # Compaction (non-streaming)
    # ------------------------------------------------------------------

    def compact(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
    ) -> str:
        cleaned_messages = [strip_meta(m) for m in messages]
        check_cancelled()
        payload = dict(model=self.model, messages=[
            {"role": "system", "content": system_prompt}, *cleaned_messages], max_tokens=2048)
        with self._request(payload) as permit:
            response = self._client.chat.completions.create(**permit.payload)
            permit.usage = getattr(response, "usage", None)
            record_api_usage(self.model, permit.usage, "openai", "compact")
        check_cancelled()
        return response.choices[0].message.content or ""

    # ------------------------------------------------------------------
    # Tool schema
    # ------------------------------------------------------------------

    def tools_for_provider(self, registry: Any) -> list[dict[str, Any]]:
        return registry.to_openai()


# ------------------------------------------------------------------
# Message validation (shared)
# ------------------------------------------------------------------

def _validate_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip orphaned tool messages that lack a preceding assistant with tool_calls."""
    last_tool_call_ids: set[str] = set()
    clean: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role", "")
        if role == "assistant" and m.get("tool_calls"):
            ids = {tc["id"] for tc in m["tool_calls"]}
            last_tool_call_ids = ids
            clean.append(m)
        elif role == "tool":
            if m.get("tool_call_id") in last_tool_call_ids:
                clean.append(m)
        else:
            last_tool_call_ids = set()
            clean.append(m)
    return clean
