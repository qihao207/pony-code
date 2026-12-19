"""Host joining, parallel launch, cancellation and shared API cooldown."""
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from test_fix_verify import CapturedSDK
from src.agent.loop import Engine
from src.agent.retry import APICooldown, call_model_with_retry
from src.agent.cancellation import CancellationToken, TaskCancelled, cancellation_scope
from src.llm.provider import ToolUseBlock, StreamEnd
from src.security.permission import PermissionChecker
from src.tools.agent_tool import AgentTool, _get_background_task
from src.tools.registry import ToolRegistry
from src.tools.base import ExecutionContent


def setup_engine(tmp_path):
    provider = CapturedSDK("openai").provider()
    registry = ToolRegistry()
    agent = AgentTool(None, registry, tmp_path)
    registry.register(agent)
    engine = Engine([agent], "", PermissionChecker(auto_approve=True), provider,
                    workspace_dir=tmp_path, tool_registry=registry)
    agent.set_engine(engine)
    return engine, agent, provider


@pytest.mark.parametrize("crash", [False, True])
def test_engine_joins_parallel_children_before_next_api(tmp_path, crash):
    engine, agent, provider = setup_engine(tmp_path)
    barrier = threading.Barrier(2)
    requests = []
    def work(**kwargs):
        barrier.wait(2)  # Both must be launched before either is joined.
        if crash and kwargs["description"] == "A":
            raise RuntimeError("child crashed")
        return "evidence " + kwargs["description"]
    def stream(**kwargs):
        requests.append(kwargs)
        if len(requests) == 1:
            calls = [ToolUseBlock(name="agent", id=name, arguments={
                "description": name, "prompt": "inspect", "run_in_background": True,
            }) for name in ["A", "B"]]
            for call in calls:
                yield call
            yield StreamEnd({"role": "assistant", "content": None, "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": "agent", "arguments": json.dumps(c.arguments)}}
                for c in calls]})
        else:
            results = [m for m in kwargs["messages"] if m["role"] == "tool"]
            assert [m["tool_call_id"] for m in results] == ["A", "B"]
            a, b = [json.loads(m["content"]) for m in results]
            if crash:
                assert a["error"]["code"] == "AGENT_FAILED"
            else:
                assert a["status"] == "completed" and a["result"] == "evidence A"
            assert b["status"] == "completed" and b["result"] == "evidence B"
            yield StreamEnd({"role": "assistant", "content": "summary"}, "summary")
    provider.send_message_stream = stream
    with patch("src.tools.agent_tool._run_agent", side_effect=work):
        list(engine.submit("review two modules"))
    assert len(requests) == 2
    assert engine._task_store.get(engine._last_task_id).status == "completed"
    assert not agent._pending_tasks
    children = [s for s in engine._task_store.list_tasks(100) if s.parent_id == engine._last_task_id]
    assert sorted(s.status for s in children) == (["completed", "failed"] if crash else ["completed", "completed"])


def test_join_timeout_preserves_structured_error(tmp_path):
    _, agent, _ = setup_engine(tmp_path)
    release = threading.Event()
    with patch("src.tools.agent_tool._run_agent", side_effect=lambda **kw: release.wait(2)):
        try:
            args = {"description": "slow", "prompt": "work", "run_in_background": True, "timeout_s": .05}
            result = agent.execute(**args)
            _, settled = list(agent.collect_background_results([("call", "agent", args, ExecutionContent(result), 0)]))[0]
            assert settled[0] == "call" and settled[3].error_code == "AGENT_TIMEOUT"
            tid = json.loads(result.content)["task_id"]
            assert _get_background_task(tid).status == "timed_out"
        finally:
            release.set()


def test_cancel_while_joining_cancels_child(tmp_path):
    _, agent, _ = setup_engine(tmp_path)
    token = CancellationToken()
    release = threading.Event()
    with patch("src.tools.agent_tool._run_agent", side_effect=lambda **kw: release.wait(2)):
        try:
            with cancellation_scope(token):
                args = {"description": "slow", "prompt": "work", "run_in_background": True}
                result = agent.execute(**args)
                timer = threading.Timer(.05, token.cancel)
                timer.start()
                with pytest.raises(TaskCancelled):
                    list(agent.collect_background_results([("call", "agent", args, ExecutionContent(result), 0)]))
                timer.join(1)
            assert _get_background_task(json.loads(result.content)["task_id"]).status == "cancelled"
        finally:
            release.set()
            token.cancel()


def test_rate_limit_final_attempt_delays_sibling_request():
    class Limited(Exception):
        status_code = 429
        response = SimpleNamespace(headers={"Retry-After": "0.08"})
    cooldown = APICooldown()
    def limited(**kwargs):
        raise Limited("opaque")
        yield
    with patch("src.agent.retry.MAX_RETRIES", 1):
        list(call_model_with_retry(SimpleNamespace(send_message_stream=limited), "s", [], [], 20,
                                   api_cooldown=cooldown))
    called = []
    def sibling(**kwargs):
        called.append(time.monotonic())
        yield StreamEnd({"role": "assistant", "content": "ok"})
    start = time.monotonic()
    list(call_model_with_retry(SimpleNamespace(send_message_stream=sibling), "s", [], [], 20,
                               api_cooldown=cooldown))
    assert called[0] - start >= .06


def test_shared_cooldown_wait_is_cancellable_and_does_not_shorten():
    cooldown = APICooldown()
    cooldown.defer(30)
    cooldown.defer(.01)
    token = CancellationToken()
    timer = threading.Timer(.05, token.cancel)
    try:
        timer.start()
        with cancellation_scope(token), pytest.raises(TaskCancelled):
            cooldown.wait()
    finally:
        token.cancel()
        timer.join(1)
