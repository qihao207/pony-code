# Anthropic 协议实现（Claude 官方 API）
"""Anthropic API provider with streaming support."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Iterator

import anthropic

from src.llm.llm_utils import strip_meta
from contextlib import nullcontext
from src.llm.rate_limit import APIRequest
from src.features.cost_tracker import record_api_usage
from src.agent.cancellation import current_token, check_cancelled
from src.llm.provider import LLMProvider, ToolCall, LLMResponse, TextDelta, ToolUseBlock, StreamEnd


class AnthropicProvider(LLMProvider):
    """LLM backend backed by the Anthropic Messages API."""

    def __init__(self, model: str, rate_limiter=None, base_url: str | None = None) -> None:
        self._rate_limiter = rate_limiter
        self.model = model
        raw_timeout = os.environ.get("PONY_API_TIMEOUT")
        is_local = bool(base_url and ("127.0.0.1" in base_url or "localhost" in base_url))
        timeout_s = float(raw_timeout) if raw_timeout else (300.0 if is_local else 30.0)
        self._client = anthropic.Anthropic(base_url=base_url, timeout=timeout_s, max_retries=0)

    def _request(self, payload):
        limiter = getattr(self, "_rate_limiter", None)
        return limiter.request(payload, self.provider_name) if limiter else nullcontext(APIRequest(None, "", payload))

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @contextmanager
    def _usage_stream(self, **kwargs):
        check_cancelled()
        with self._request(kwargs) as permit:
            with self._client.messages.stream(**permit.payload) as stream:
                token = current_token()
                close = getattr(stream, "close", None)
                remove = token.register(close) if token and callable(close) else lambda: None
                try:
                    yield stream
                    check_cancelled()
                except BaseException:
                    # Do not drain a cancelled stream just to collect billing metadata.
                    record_api_usage(self.model, None, "anthropic")
                    raise
                else:
                    permit.usage = getattr(stream.get_final_message(), "usage", None)
                    record_api_usage(self.model, permit.usage, "anthropic")
                finally:
                    remove()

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
        with self._usage_stream(
            model=self.model,
            system=system_prompt,
            messages=[strip_meta(m) for m in messages],
            tools=tools,
            max_tokens=max_tokens,
        ) as stream:
            text_parts: list[str] = []
            for delta in stream.text_stream:
                text_parts.append(delta)

            final = stream.get_final_message()

        tool_calls: list[ToolCall] = []
        for b in final.content:
            if b.type == "tool_use":
                tool_calls.append(ToolCall(
                    id=b.id,
                    name=b.name,
                    arguments=dict(b.input),
                ))

        return LLMResponse(
            text="".join(text_parts),
            tool_calls=tool_calls,
            assistant_message={"role": "assistant", "content": [b.model_dump() for b in final.content]},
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
        """Stream model response. Yields TextDelta for incremental text,
        ToolUseBlock when each tool-call block completes, and StreamEnd
        when the full message is ready.
        """
        text_parts: list[str] = []
        tool_blocks: dict[int, dict[str, Any]] = {}  # index → {id, name, json_fragments}

        with self._usage_stream(
            model=self.model,
            system=system_prompt,
            messages=[strip_meta(m) for m in messages],
            tools=tools,
            max_tokens=max_tokens,
        ) as stream:
            for event in stream:
                ev_type = getattr(event, "type", "")

                if ev_type == "content_block_start":
                    block = getattr(event, "content_block", None)
                    if block is not None and getattr(block, "type", "") == "tool_use":
                        idx = getattr(event, "index", -1)
                        tool_blocks[idx] = {
                            "id": getattr(block, "id", ""),
                            "name": getattr(block, "name", ""),
                            "json_fragments": [],
                        }

                elif ev_type == "content_block_delta":
                    delta = getattr(event, "delta", None)
                    if delta is None:
                        continue
                    delta_type = getattr(delta, "type", "")
                    if delta_type == "text_delta":
                        chunk = getattr(delta, "text", "")
                        text_parts.append(chunk)
                        yield TextDelta(text=chunk)
                    elif delta_type == "input_json_delta":
                        idx = getattr(event, "index", -1)
                        partial = getattr(delta, "partial_json", "")
                        if idx in tool_blocks:
                            tool_blocks[idx]["json_fragments"].append(partial)

                elif ev_type == "content_block_stop":
                    idx = getattr(event, "index", -1)
                    if idx in tool_blocks:
                        tb = tool_blocks[idx]
                        arg_str = "".join(tb["json_fragments"])
                        parse_error = None
                        try:
                            args = json.loads(arg_str) if arg_str else {}
                        except json.JSONDecodeError as exc:
                            args = {}
                            parse_error = f"Invalid JSON tool arguments: {exc}"
                        yield ToolUseBlock(id=tb["id"], name=tb["name"], arguments=args, parse_error=parse_error)

            final = stream.get_final_message()

        # Store plain blocks: compression and session history consume dictionaries,
        # whereas the SDK returns Pydantic TextBlock/ToolUseBlock objects.
        assistant_message: dict[str, Any] = {
            "role": "assistant", "content": [b.model_dump() for b in final.content],
        }
        yield StreamEnd(assistant_message=assistant_message, text="".join(text_parts))

    # ------------------------------------------------------------------
    # Message builders
    # ------------------------------------------------------------------

    def make_user_message(self, content: str) -> dict[str, Any]:
        return {
            "role": "user",
            "content": [{"type": "text", "text": content}],
        }

    def make_tool_result_messages(
        self,
        items: list[tuple[str, str, str]],
    ) -> list[dict[str, Any]]:
        # NOTE: Anthropic result *must* live on a "user" message, one block
        # per tool call. We attach `_tool_name` on each block so the budget /
        # microcompact layers can identify which tool produced the output.
        blocks: list[dict[str, Any]] = []
        for tool_id, _name, content in items:
            blocks.append({
                "type": "tool_result",
                "tool_use_id": tool_id,
                "content": str(content),
                "is_error": bool(getattr(content, "is_error", False)),
                "_tool_name": _name,
            })
        return [{"role": "user", "content": blocks}]

    def make_compaction_summary_message(self, summary: str) -> dict[str, Any]:
        return self.make_user_message(
            f"<conversation_summary>\n{summary}\n</conversation_summary>"
        )

    # ------------------------------------------------------------------
    # Compaction (non-streaming — no terminal output needed)
    # ------------------------------------------------------------------

    def compact(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
    ) -> str:
        check_cancelled()
        payload = dict(model=self.model, system=system_prompt,
                       messages=[strip_meta(m) for m in messages], max_tokens=2048)
        with self._request(payload) as permit:
            response = self._client.messages.create(**permit.payload)
            permit.usage = getattr(response, "usage", None)
            record_api_usage(self.model, permit.usage, "anthropic", "compact")
        check_cancelled()
        return "".join(b.text for b in response.content if b.type == "text")

    # ------------------------------------------------------------------
    # Tool schema
    # ------------------------------------------------------------------

    def tools_for_provider(self, registry: Any) -> list[dict[str, Any]]:
        return registry.to_anthropic()
