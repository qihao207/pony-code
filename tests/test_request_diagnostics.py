import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import httpx

from src.agent.cancellation import CancellationToken, TaskCancelled, cancellation_scope
from src.agent.loop import Engine
from src.features.cost_tracker import CostTracker, usage_scope
from src.features.intent_agent import IntentAgent
from src.llm.cancellable_client import CancellableOpenAI
from src.llm.observation import observe_requests
from src.llm.openai_provider import OpenAIProvider
from src.llm.provider import ToolUseBlock, StreamEnd
from src.security.permission import PermissionChecker
from src.session.logger import SessionLogger
from src.session.trace import TraceLogger
from src.tools.base import Tool, ToolResult
from src.tools.validation import validate_call


@contextmanager
def server(mode):
    entered, release = threading.Event(), threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            entered.set()
            if mode == "bad_request":
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("x-request-id", "bad-request-id")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"invalid request"}}')
                return
            if mode == "headers":
                release.wait(3)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("x-request-id", "local-test-request")
            self.end_headers()
            def chunk(value):
                self.wfile.write(("data: "+json.dumps(value)+"\n\n").encode())
                self.wfile.flush()
            try:
                chunk({"id":"x", "object":"chat.completion.chunk", "created":0, "model":"test", "choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":None}]})
                if mode == "body":
                    release.wait(3)
                    return
                chunk({"id":"x", "object":"chat.completion.chunk", "created":0, "model":"test", "choices":[{"index":0,"delta":{},"finish_reason":"stop"}]})
                chunk({"id":"x", "object":"chat.completion.chunk", "created":0, "model":"test", "choices":[], "usage":{"prompt_tokens":12,"completion_tokens":3,"total_tokens":15}})
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError): pass
    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http.daemon_threads = True
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try: yield f"http://127.0.0.1:{http.server_port}/v1", entered
    finally:
        release.set()
        http.shutdown()
        http.server_close()
        thread.join(1)


def local_provider(url, timeout=30):
    provider = OpenAIProvider("test", "local-key", url)
    # Loopback tests must not use machine-wide outbound proxies or TLS setup.
    provider._client = provider._client.with_options(timeout=timeout,
        http_client=httpx.AsyncClient(verify=False, trust_env=False))
    return provider


@pytest.mark.parametrize("mode", ["headers", "body"])
def test_cancel_real_http_before_headers_or_during_body(mode):
    with server(mode) as (url, entered):
        token = CancellationToken()
        provider = local_provider(url)
        first_text = threading.Event()
        def cancel_after_connection():
            (entered if mode == "headers" else first_text).wait(1)
            token.cancel()
        timer = threading.Thread(target=cancel_after_connection)
        started = time.monotonic()
        with cancellation_scope(token):
            timer.start()
            try:
                with pytest.raises(TaskCancelled):
                    for event in provider.send_message_stream("", [{"role":"user","content":"test"}], []):
                        from src.llm.provider import TextDelta
                        if isinstance(event, TextDelta): first_text.set()
            finally: timer.join(1)
        assert entered.is_set()
        if mode == "body": assert first_text.is_set()
        assert time.monotonic()-started < 1.5
        assert not any(t.name == "llm-http-request" and t.is_alive() for t in threading.enumerate())


def test_intent_deadline_interrupts_headers_instead_of_sdk_timeout():
    with server("headers") as (url, entered):
        provider = local_provider(url)
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="deadline"):
            IntentAgent(timeout_s=.25).plan(provider, "test", {})
        assert entered.is_set()
        assert time.monotonic()-started < 1.5


@pytest.mark.parametrize("mode", ["success", "headers"])
def test_physical_request_trace_has_actual_usage_or_explicit_missing(tmp_path, mode):
    with server(mode) as (url, entered):
        provider = local_provider(url, timeout=.25)
        trace = TraceLogger(tmp_path/"trace.jsonl")
        trace._materialize()
        tracker = CostTracker()
        with observe_requests(trace), usage_scope(tracker):
            try: list(provider.send_message_stream("", [{"role":"user","content":"test"}], []))
            except Exception:
                if mode == "success": raise
        trace.close()
        rows = [json.loads(line) for line in (tmp_path/"trace.jsonl").read_text(encoding="utf-8").splitlines()]
        request = [r for r in rows if r["type"] == "api_request"]
        response = [r for r in rows if r["type"] == "api_response"]
        assert len(request) == len(response) == 1
        assert request[0]["request_id"] == response[0]["request_id"]
        assert response[0]["cost"] is None
        if mode == "success":
            assert response[0]["input_tokens"] == 12 and response[0]["output_tokens"] == 3
            assert response[0]["headers_ms"] >= 0 and response[0]["first_chunk_ms"] >= 0
            assert response[0]["server_request_id"] == "local-test-request"
        else:
            assert response[0]["input_tokens"] is None and response[0]["usage_missing"]
            assert response[0]["stage"] == "awaiting_response_headers"
            assert response[0]["error_type"] == "APITimeoutError"
        assert len(tracker.rows()) == 1
        assert tracker.rows()[0]["missing"] == int(mode != "success")
        tracker.close()


def test_raw_invalid_arguments_survive_in_history_and_feedback():
    from types import SimpleNamespace as NS
    from unittest.mock import patch
    raw = "{'path': '.'}"
    chunk = NS(usage=None, choices=[NS(delta=NS(content=None, tool_calls=[NS(index=0,id="bad",function=NS(name="read_file",arguments=raw))]))])
    with patch("src.llm.openai_provider.OpenAI") as sdk:
        sdk.return_value.chat.completions.create.return_value = iter([chunk])
        events = list(OpenAIProvider("test").send_message_stream("", [], []))
    block = next(e for e in events if isinstance(e, ToolUseBlock))
    assert block.raw_arguments == raw and block.parse_error
    function = events[-1].assistant_message["tool_calls"][0]["function"]
    assert function["_raw_arguments"] == raw
    assert json.loads(function["arguments"]) == {}
    from src.llm.llm_utils import strip_meta
    assert "_raw_arguments" not in strip_meta(events[-1].assistant_message)["tool_calls"][0]["function"]
    result = validate_call(None, block)
    assert result.error_code == "INVALID_JSON" and raw in result.content and '"path"' in result.content


def test_engine_and_legacy_logger_do_not_double_log_tool_events(tmp_path):
    class Read(Tool):
        name, description = "read_file", "read"
        input_schema = {"type":"object","properties":{}}
        def is_read_only(self): return True
        def execute(self, **kwargs): return ToolResult("denied", True, error_code="TEST_ERROR")
    from test_fix_verify import CapturedSDK
    from src.llm.provider import TextDelta
    provider = CapturedSDK("openai").provider()
    calls = [0]
    def stream(**kwargs):
        calls[0] += 1
        if calls[0] == 1:
            yield ToolUseBlock("one","read_file",{})
            yield StreamEnd({"role":"assistant","content":None,"tool_calls":[{"id":"one","type":"function","function":{"name":"read_file","arguments":"{}"}}]})
        else:
            yield TextDelta("done")
            yield StreamEnd({"role":"assistant","content":"done"}, "done")
    provider.send_message_stream = stream
    trace = TraceLogger(tmp_path/"trace.jsonl")
    engine = Engine([Read()], "", PermissionChecker(auto_approve=True), provider, workspace_dir=tmp_path,
                    trace=trace, logger=SessionLogger(trace.path, trace=trace))
    list(engine.submit("read"))
    trace.close()
    rows = [json.loads(line) for line in (tmp_path/"trace.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len([r for r in rows if r["type"] == "tool_start"]) == 1
    done = [r for r in rows if r["type"] == "tool_done"]
    assert len(done) == 1 and done[0]["is_error"]
    assert done[0]["tool_call_id"] == done[0]["run_id"] == "one"
    assert done[0]["error_code"] == "TEST_ERROR"


def test_caught_traceback_is_a_verification_warning_not_fabricated_process_failure(tmp_path):
    from src.tools.shell_tool import RunShell
    shell = RunShell(tmp_path)
    output = shell._format(0, "", "Traceback (most recent call last):\nIndexError: out of range")
    assert "exit_code: 0" in output and "verification warning" in output
    assert "verification warning" not in shell._format(0, "all assertions passed", "")


def test_initial_todo_status_is_owned_by_program_not_required_from_model():
    from test_intent_agent import Provider, plan, REQUEST
    candidate = plan()
    for step in candidate["todos"]: step.pop("status")
    provider = Provider([candidate])
    result = IntentAgent().plan(provider, REQUEST, {})
    assert len(provider.calls) == 1
    assert all(step["status"] == "pending" for step in result["todos"])


def test_request_observer_does_not_leak_when_retry_generator_yields():
    from types import SimpleNamespace
    from src.llm.provider import TextDelta
    from src.llm.observation import current_observer
    from src.agent.retry import call_model_with_retry
    def response(**kwargs):
        assert current_observer()[1:] == ("main", 1)
        yield TextDelta("text")
        yield StreamEnd({"role":"assistant","content":"text"}, "text")
    original = current_observer()
    stream = call_model_with_retry(SimpleNamespace(send_message_stream=response), "", [], [], 100)
    assert next(stream).text == "text"
    assert current_observer() == original
    stream.close()
    assert current_observer() == original


def test_cancelling_one_http_request_does_not_cancel_another():
    with server("headers") as (slow_url, entered), server("success") as (fast_url, _):
        token = CancellationToken()
        slow, fast = local_provider(slow_url), local_provider(fast_url)
        errors = []
        def blocked():
            with cancellation_scope(token):
                try: list(slow.send_message_stream("", [], []))
                except BaseException as exc: errors.append(exc)
        thread = threading.Thread(target=blocked)
        thread.start()
        try:
            assert entered.wait(1)
            token.cancel()
            result = list(fast.send_message_stream("", [], []))
            assert result[-1].text == "hello"
        finally:
            token.cancel()
            thread.join(1)
        assert not thread.is_alive() and len(errors) == 1 and isinstance(errors[0], TaskCancelled)


def test_http_error_response_is_not_labelled_as_missing_headers():
    with server("bad_request") as (url, _):
        provider = local_provider(url)
        stream = provider._client.chat.completions.create(model="test",messages=[],stream=True)
        try:
            with pytest.raises(Exception) as caught: list(stream)
            assert caught.value.status_code == 400
            assert stream.metrics["stage"] == "http_error_response"
            assert stream.metrics["server_request_id"] == "bad-request-id"
        finally: stream.close()


def test_received_usage_is_settled_even_if_stream_then_fails():
    from types import SimpleNamespace
    from unittest.mock import patch
    from src.llm.rate_limit import APIRequest
    raw = {"prompt_tokens":12,"completion_tokens":3}
    settled = []
    @contextmanager
    def permit(payload):
        request = APIRequest(None, "", payload)
        try: yield request
        finally: settled.append(request.usage)
    def failing():
        yield SimpleNamespace(choices=[],usage=raw)
        raise RuntimeError("stream disconnected after usage")
    with patch("src.llm.openai_provider.OpenAI") as sdk:
        sdk.return_value.chat.completions.create.return_value = failing()
        provider = OpenAIProvider("test")
        with patch.object(provider,"_request",side_effect=permit):
            with pytest.raises(RuntimeError): list(provider.send_message_stream("",[],[]))
    assert settled == [raw]
