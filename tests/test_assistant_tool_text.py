"""Preserve ordinary assistant text alongside OpenAI-compatible tool calls."""
import copy
from types import SimpleNamespace as NS

import pytest

from src.llm.provider import StreamEnd, TextDelta
from src.agent.loop import Engine
from src.security.permission import PermissionChecker
from src.tools.file_tools import ReadFile
from src.tools.registry import ToolRegistry
from test_fix_verify import CapturedSDK


class MixedResponseSDK(CapturedSDK):
    def __init__(self, text):
        super().__init__("openai")
        self.text = text

    def create(self, **kwargs):
        self.calls.append((True, copy.deepcopy(kwargs)))
        if len(self.calls) > 1:
            return iter([NS(choices=[NS(delta=NS(content="done", tool_calls=None))])])
        # Include a separate text chunk and text in the tool-call chunk.
        split = len(self.text) // 2
        return iter([
            NS(choices=[NS(delta=NS(content=self.text[:split] or None, tool_calls=None))]),
            NS(choices=[NS(delta=NS(content=self.text[split:] or None, tool_calls=[
                NS(index=0, id="call1", function=NS(name="read_file", arguments='{"path":'))
            ]))]),
            NS(choices=[NS(delta=NS(content=None, tool_calls=[
                NS(index=0, id=None, function=NS(name=None, arguments='"large.txt"}'))
            ]))]),
        ])


@pytest.mark.parametrize("method", ["send_message", "send_message_stream"])
@pytest.mark.parametrize("text", ["已确认一个问题，继续检查调用位置。", ""])
def test_provider_preserves_text_and_tool_call(method, text):
    sdk = MixedResponseSDK(text)
    provider = sdk.provider()
    response = getattr(provider, method)("system", [], [])
    if method == "send_message_stream":
        events = list(response)
        assert "".join(e.text for e in events if isinstance(e, TextDelta)) == text
        response = events[-1]
        assert isinstance(response, StreamEnd)
    assert response.text == text
    message = response.assistant_message
    assert message["content"] == (text or None)
    assert message["tool_calls"][0]["id"] == "call1"
    assert message["tool_calls"][0]["function"]["name"] == "read_file"


def test_engine_sends_analysis_with_tool_result_in_next_request(tmp_path):
    (tmp_path / "large.txt").write_text("file evidence", encoding="utf-8")
    text = "已确认一个问题，继续检查调用位置。"
    sdk = MixedResponseSDK(text)
    registry = ToolRegistry()
    registry.register(ReadFile(tmp_path))
    engine = Engine(tools=list(registry.values()), system_prompt="test", provider=sdk.provider(),
                    model="test-model", permission_checker=PermissionChecker(auto_approve=True),
                    tool_registry=registry, workspace_dir=tmp_path)
    events = list(engine.submit("review"))
    assert not any(e[0] == "error" for e in events)
    assert len(sdk.calls) == 2
    outgoing = sdk.calls[1][1]["messages"]
    index = next(i for i, m in enumerate(outgoing) if m.get("tool_calls"))
    assert outgoing[index]["content"] == text
    assert outgoing[index + 1]["role"] == "tool"
    assert outgoing[index + 1]["tool_call_id"] == "call1"
    assert outgoing[index + 1]["content"] == "file evidence"
    assert next(m for m in engine.get_messages() if m.get("tool_calls"))["content"] == text
