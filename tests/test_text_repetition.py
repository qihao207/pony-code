"""Degenerate text, bounded recovery, and side-effect-safe stream interruption."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from src.agent.repetition import TextRepetitionGuard, RepetitionDetected, RepetitionRecovery
from src.agent.retry import call_model_with_retry
from src.llm.provider import TextDelta, StreamEnd, StreamReset, ToolUseBlock


A = "我会继续检查当前文件中的边界条件，并结合现有证据判断是否存在需要修复的问题，而不是直接假设代码已经正确。"
B = "接下来需要分析测试结果与实际代码是否一致，确认当前方案能够处理边界输入之后，再给出具体的处理结论。"


def chunks(text, size):
    return [text[i:i+size] for i in range(0, len(text), size)]


@pytest.mark.parametrize("size", [1, 7, 63, 10000])
@pytest.mark.parametrize("text", [A*12, (A+"\n"+B+"\n")*4,
                                  "unpunctuated repeated analysis segment with no new evidence "*36])
def test_single_alternating_and_unpunctuated_text_across_chunks(size, text):
    guard = TextRepetitionGuard()
    with pytest.raises(RepetitionDetected):
        for part in chunks(text, size):
            guard.feed(part)
    assert len(guard.buffer) <= guard.WINDOW


@pytest.mark.parametrize("size", [1, 11, 10000])
def test_normal_explanation_fenced_code_and_short_labels_are_allowed(size):
    normal = "\n".join(f"第{i}项：" + A + f" 此项证据编号为 {i}。" for i in range(50))
    normal += "\n```python\n" + (A+"\n")*20 + "```\n后续分析结束。"
    normal += "\nOK\n"*100
    guard = TextRepetitionGuard()
    for part in chunks(normal, size): guard.feed(part)
    assert len(guard.buffer) <= guard.WINDOW
    assert len(guard.unit) <= guard.MAX_PERIOD
    assert len(guard.units) <= 12


def test_repeated_text_after_fenced_code_is_still_detected():
    guard = TextRepetitionGuard()
    with pytest.raises(RepetitionDetected):
        guard.feed("```\n"+A*10+"\n```\n"+(A+"\n"+B+"\n")*4)


@pytest.mark.parametrize("size", [1, 19, 10000])
@pytest.mark.parametrize("text", ["让我再仔细检查这个问题。"*50,
                                  "需要继续检查。然后重新分析。"*40])
def test_short_prose_and_short_alternating_text_require_larger_repeat_count(size, text):
    guard = TextRepetitionGuard()
    # A few short repeated phrases alone should not interrupt a response.
    guard.feed(text[:120])
    with pytest.raises(RepetitionDetected):
        for part in chunks(text[120:], size): guard.feed(part)


def test_detector_work_and_memory_are_bounded_for_long_distinct_text():
    guard = TextRepetitionGuard()
    for i in range(10000):
        guard.feed(f"analysis-{i:08d} unique observation; ")
    assert len(guard.buffer) <= 8192
    assert len(guard.unit) <= 2048


def invoke(provider, **kwargs):
    return list(call_model_with_retry(provider, "original safety rules", [{"role":"user", "content":"task"}], [], 4096, **kwargs))


def test_recovery_closes_stream_discards_pending_tools_and_keeps_input_unchanged():
    calls, closed = [], []
    messages = [{"role":"user", "content":"original task"}]
    def stream(**kwargs):
        calls.append(kwargs)
        try:
            if len(calls) == 1:
                yield ToolUseBlock("never-execute", "write_file", {"path":"x"})
                for part in chunks(A*20, 17): yield TextDelta(part)
                pytest.fail("guard must close before reaching the end")
            yield TextDelta("Recovered answer")
            yield StreamEnd({"role":"assistant", "content":"Recovered answer"}, "Recovered answer")
        finally:
            closed.append(len(calls))
    with patch("src.agent.retry.MAX_RETRIES", 1):
        events = list(call_model_with_retry(SimpleNamespace(send_message_stream=stream),
            "original safety rules", messages, [], 4096))
    assert len(calls) == 2 and len(closed) == 2
    assert not any(isinstance(e, ToolUseBlock) for e in events)
    assert sum(isinstance(e, StreamReset) for e in events) == 1
    assert events[-1].text == "Recovered answer"
    assert calls[1]["system_prompt"].startswith("original safety rules")
    assert "运行时恢复提示" in calls[1]["system_prompt"]
    assert calls[1]["messages"] == messages == [{"role":"user", "content":"original task"}]


def test_two_repetitions_stop_without_api_retry_backoff_and_trace_reason():
    calls, trace = [], []
    def stream(**kwargs):
        calls.append(1)
        yield TextDelta((A+"\n"+B+"\n")*4)
    with patch("src.agent.retry._compute_retry_delay", side_effect=AssertionError("no network backoff")):
        events = invoke(SimpleNamespace(send_message_stream=stream),
            trace=SimpleNamespace(_emit=lambda name, data: trace.append((name, data))))
    assert len(calls) == 2
    assert events[-1].assistant_message == {}
    assert "已停止" in events[-1].text
    assert [x[1]["action"] for x in trace] == ["recover", "stop"]


def test_final_only_response_checked_before_committing_tools():
    def stream(**kwargs):
        yield ToolUseBlock("bad", "write_file", {})
        yield StreamEnd({"role":"assistant", "content":A*12}, A*12)
    events = invoke(SimpleNamespace(send_message_stream=stream))
    assert not any(isinstance(e, ToolUseBlock) for e in events)
    assert events[-1].assistant_message == {}


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_successful_tools_survive_recovery_once_and_turn_budget_is_shared(tmp_path, kind):
    from src.agent.loop import Engine
    from src.security.permission import PermissionChecker
    from src.tools.base import ToolResult
    from src.tools.file_tools import WriteFile
    from test_fix_verify import CapturedSDK, tool_pair
    provider = CapturedSDK(kind).provider()
    calls, writes = [], []
    class Probe(WriteFile):
        @property
        def name(self): return "probe"
        @property
        def input_schema(self): return {"type":"object", "properties":{}}
        def execute(self, **kwargs):
            writes.append(1)
            (tmp_path/"effect.txt").write_text("once")
            return ToolResult("written")
    def stream(**kwargs):
        calls.append(1)
        if len(calls) in (1, 3):
            yield ToolUseBlock("discarded", "probe", {})
            yield TextDelta(A*12)
        else:
            yield TextDelta("New evidence")
            yield ToolUseBlock("committed", "probe", {})
            yield StreamEnd(tool_pair(provider, "committed", "probe", "")[0])
    provider.send_message_stream = stream
    engine = Engine(tools=[Probe(tmp_path)], system_prompt="test", provider=provider,
        model="test", permission_checker=PermissionChecker(auto_approve=True), workspace_dir=tmp_path)
    events = list(engine.submit("write"))
    assert len(calls) == 3 and writes == [1]
    assert (tmp_path/"effect.txt").read_text() == "once"
    assert any(e[0] == "error" and "重复" in e[1] for e in events)
    assert engine._task_store.get(engine._last_task_id).status == "failed"
    history = json.dumps(engine._messages, ensure_ascii=False)
    assert "discarded" not in history and A not in history
    if kind == "openai":
        assert sum(m.get("role") == "tool" for m in engine._messages) == 1
    else:
        assert sum(b.get("type") == "tool_result" for m in engine._messages
                   for b in m.get("content", []) if isinstance(b, dict)) == 1
    # A new user turn receives its own recovery budget.
    before = len(calls)
    def recovered(**kwargs):
        calls.append(1)
        if len(calls) == before+1: yield TextDelta(A*12)
        else: yield StreamEnd({"role":"assistant", "content":"done"}, "done")
    provider.send_message_stream = recovered
    assert not any(e[0] == "error" for e in engine.submit("another task"))
    assert len(calls) == before+2


def test_api_error_retry_does_not_reset_repetition_budget():
    calls = []
    def stream(**kwargs):
        calls.append(1)
        if len(calls) == 2: raise TimeoutError("network timeout")
        yield TextDelta(A*12)
    with patch("src.agent.retry._compute_retry_delay", return_value=0):
        events = invoke(SimpleNamespace(send_message_stream=stream))
    assert len(calls) == 3
    assert events[-1].assistant_message == {}


def test_user_cancellation_is_not_recovered():
    from src.agent.cancellation import CancellationToken, TaskCancelled, cancellation_scope
    token = CancellationToken()
    calls = []
    def stream(**kwargs):
        calls.append(1)
        token.cancel()
        yield TextDelta(A*12)
    with cancellation_scope(token), pytest.raises(TaskCancelled):
        invoke(SimpleNamespace(send_message_stream=stream))
    assert len(calls) == 1


def test_repetition_closes_real_sse_request_thread():
    from src.llm.openai_provider import OpenAIProvider
    release = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for text in [A]*20:
                    payload = {"id":"x", "created":0, "model":"test", "object":"chat.completion.chunk",
                        "choices":[{"index":0, "delta":{"content":text}, "finish_reason":None}]}
                    self.wfile.write(("data: "+json.dumps(payload)+"\n\n").encode())
                    self.wfile.flush()
                release.wait(3)
            except (BrokenPipeError, ConnectionResetError): pass
    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http.daemon_threads = True
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        provider = OpenAIProvider("test", "local-key", f"http://127.0.0.1:{http.server_port}/v1")
        provider._client = provider._client.with_options(timeout=10,
            http_client=httpx.AsyncClient(verify=False, trust_env=False))
        started = time.monotonic()
        events = invoke(provider, repetition_state=RepetitionRecovery(recoveries=1))
        assert events[-1].assistant_message == {}
        assert time.monotonic()-started < 2
        assert not any(t.name == "llm-http-request" and t.is_alive() for t in threading.enumerate())
    finally:
        release.set()
        http.shutdown()
        http.server_close()
        thread.join(1)
